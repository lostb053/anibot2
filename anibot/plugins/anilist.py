# Base code taken from @DeletedUser420's Userge-Plugins repo
# Originally authored by Phyco-Ninja (https://github.com/Phyco-Ninja) (@PhycoNinja13b)

"""AniList search, OAuth, user profile, favourites, list status, archive, staff, and progress handlers.

Callback data is limited to 64 bytes, so buttons use short prefixes. Fields are
joined with "_", and the last field is always the ID of the user (or channel)
who may press the button (see `helper.check_user`). Prefixes handled here:

    authok/authno   confirm or cancel linking an AniList account
    scoremenu/scoreset  open the score keypad / apply a score
    page            next/previous page of /anilist, /manga, /character, /airing
    pgstudio        page of /studio results
    stuani          page of one studio's anime
    btn             open an anime card by ID (Prequel / Sequel / Back)
    topanimu        page of /top results
    settogl         group /settings toggles (18+ filter, 18+ spoiler, airing)
    myacc           /flex: switch to recent activity
    myfavs/myfavqry favourites: category menu / one category's page
    getusrbc        back to the /flex card
    fav             add or remove a favourite
    lsadd/lsupdt    open the list status picker (new entry / existing entry)
    lsas/lsus/dlt   save a list status (add / update) or delete the entry
    browse          /browse tab switch
    desc/ls/char    card extras: description, related series, characters
    lsc, lsca/lscm  a character's appearances, then anime/manga pages of them
    headlines       group news feed toggles
    arch            /archive season pages
    stf             /staff tabs and pages
    progmenu, prog/progapply/progclose  progress keypad: open, adjust, save, close

Search results that paginate store the query text in a cache (in RAM, backed by
MongoDB for 24 hours) and put only its short key in the callback. That is why many
handlers start with `_ensure_cached_query` and answer "Query Expired" once it is gone.
"""

import asyncio
import contextlib
import html
import inspect
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from itertools import islice
from typing import Any, TypeGuard, cast

import aiohttp
from pyrogram import Client, filters
from pyrogram.enums import ButtonStyle, ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import (
    FloodWait,
    MessageNotModified,
    QueryIdInvalid,
    RPCError,
    UserNotParticipant,
)
from pyrogram.types import (
    CallbackQuery,
    DisabledButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputMediaPhoto,
    InputRichMessage,
    InputRichMessageContent,
    InputTextMessageContent,
    LinkPreviewOptions,
    Message,
)

from .. import (
    ANILIST_CLIENT,
    ANILIST_PIN_REDIRECT_URL,
    ANILIST_REDIRECT_URL,
    ANILIST_SECRET,
    BOT_NAME,
    OWNER,
    TRIGGERS,
    anibot,
    get_session,
)
from ..utils import rich
from ..utils.data_parser import (
    AIRING_DB,
    ANIME_DB,
    ARCHIVE_DB,
    CHAR_DB,
    MANGA_DB,
    STAFF_DB,
    STUDIO_DB,
    card_extras_for,
    get_additional_info,
    get_airing,
    get_all_genres,
    get_all_tags,
    get_anilist,
    get_anime,
    get_archive,
    get_birthday_characters,
    get_browse,
    get_character,
    get_featured_in_lists,
    get_manga,
    get_media_progress,
    get_staff,
    get_studio_animes,
    get_studios,
    get_taxonomy_rich,
    get_top_animes,
    get_user,
    get_user_activity,
    get_user_favourites,
    is_adult_card_image,
    progress_limit,
    set_media_score,
    toggle_favourites,
    update_anilist,
    update_media_progress,
)
from ..utils.data_parser.catalog import MAX_LIST_PAGE
from ..utils.db import get_collection
from ..utils.helper import (
    AUTH_USERS,
    NOT_PRIVATE,
    NSFW_UNSPOILED_GROUPS,
    PIC_LS,
    SFW_GROUPS,
    BoundedDict,
    cache_get,
    cache_set,
    callback_chat_id,
    callback_text,
    chat_id_of,
    clog,
    control_user,
    country_to_flag,
    create_oauth_state,
    extract_user_id,
    format_countdown,
    get_auth_btns,
    get_btns,
    get_current_season,
    get_progress_buttons,
    get_user_from_channel,
    is_inline_throttled,
    is_sfw_chat,
    is_user_ignored,
    matched_command,
    nsfw_spoiler,
    on_button,
    on_command,
    ordinal_suffix,
    query_anilist_graphql,
    rand_key,
    remember_sfw_state,
    remember_spoiler_state,
    resolve_users,
    spoiler_nsfw_chat,
)
from ..utils.tg import (
    URL_MEDIA_ERRORS,
    edit_caption_safe,
    edit_markup_safe,
    edit_text_safe,
    failed_pic,
    last_page_cb,
    last_page_of,
    no_pic,
    normalize_markup,
    page_nav_row,
    reply_chunks,
    reply_temp,
    tab_button,
)
from .livechartme import AIRING_GROUPS, CRUNCHY_GROUPS, HEADLINES_GROUPS, MAL_HEADLINES_GROUPS

# Tokens waiting for the user to confirm which AniList account to link (10-minute TTL).
OAUTH_PENDING_LINKS = get_collection("OAUTH_PENDING_LINKS")

CHAT_OWNER = ChatMemberStatus.OWNER
MEMBER = ChatMemberStatus.MEMBER
ADMINISTRATOR = ChatMemberStatus.ADMINISTRATOR
_ADMIN_STATUSES = (ADMINISTRATOR, CHAT_OWNER)

_MORE_INFO = "More Info"
_QUERY_EXPIRED = "Query Expired!!!\nCreate new one"
_PROGRESS_LOAD_FAILED = "Could not load progress info."
_NSFW_MEDIA = "This media is marked 18+ and not allowed in this group"
_JSON_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}

setting_text = """
<b>This allows you to change group settings</b>

Filter NSFW hides results marked 18+

Spoiler NSFW blurs 18+ pictures and clips until tapped

Airing notifications notifies about airing of anime in recent

Click Headlines button to enable news feeds. You can choose from given sources"""

headlines_text = """
Turn LiveChart option on to get news feeds from livechart.me
Turn MyAnimeList option on to get news feeds from myanimelist.net
Turn Crunchyroll option on to get news from crunchyroll.com
"""

# /settings and its Headlines page as rich messages (buttons inside, on = blue).
_SETTINGS_RICH = rich.join(
    rich.heading("⚙️ Group settings", 3),
    rich.kv_table(
        [
            ("🚫 Filter NSFW", "Hide results marked 18+"),
            ("🫣 Spoiler NSFW", "Blur 18+ pictures and clips until tapped (shown while Filter NSFW is off)"),
            ("📺 Airing", "Notify when followed anime air"),
            ("📰 Headlines", "News feeds from LiveChart, MyAnimeList and Crunchyroll"),
        ]
    ),
    rich.footer("Blue means on. Only group admins can change these."),
)
_HEADLINES_RICH = rich.join(
    rich.heading("📰 Headlines", 3),
    rich.kv_table(
        [
            ("LiveChart", rich.link("https://www.livechart.me", "livechart.me")),
            ("MyAnimeList", rich.link("https://myanimelist.net", "myanimelist.net")),
            ("Crunchyroll", rich.link("https://www.crunchyroll.com", "crunchyroll.com")),
        ]
    ),
    rich.footer("Blue means the feed is on."),
)
_SEASONS = ("WINTER", "SPRING", "SUMMER", "FALL")
_BROWSE_TABS = ("trending", "popular", "upcoming")

# Compact 1-character codes keep `lsas_*`/`lsus_*` callback_data well under Telegram's 64-byte cap.
_LIST_STATUSES = (
    ("0", "COMPLETED"),
    ("1", "CURRENT"),
    ("2", "PLANNING"),
    ("3", "DROPPED"),
    ("4", "PAUSED"),
    ("5", "REPEATING"),
)
_LIST_STATUS_BY_CODE = dict(_LIST_STATUSES)

_MEDIA_CACHE_MAP: dict[str, Any] = {
    "ANIME": ANIME_DB,
    "MANGA": MANGA_DB,
    "CHARACTER": CHAR_DB,
    "AIRING": AIRING_DB,
    "STUDIO": STUDIO_DB,
    "STAFF": STAFF_DB,
    "ARCHIVE": ARCHIVE_DB,
}

_SETTINGS_TOGGLE_COLLECTIONS = {
    "sfw": (SFW_GROUPS, "_id"),
    "notif": (AIRING_GROUPS, "_id"),
    "cr": (CRUNCHY_GROUPS, "_id"),
}


# ---------------------------------------------------------------------------
# Private Helpers (Deduplicated Guards, Cache Persistence, Safe Media Sends)
# ---------------------------------------------------------------------------


def _bot_username() -> str:
    """Return bot username stripped of leading '@'."""
    return BOT_NAME.replace("@", "")


def _extract_command_name(raw_text: str) -> str:
    """Extract lowercase command name without trigger prefix or @bot suffix."""
    if not raw_text:
        return ""
    first_token = raw_text.split(maxsplit=1)[0]
    for prefix in TRIGGERS:
        if first_token.startswith(prefix):
            first_token = first_token[len(prefix):]
            break
    return first_token.split("@", 1)[0].lower()



def _build_start_link_markup(param: str, label: str) -> InlineKeyboardMarkup:
    """Build a single-button deep-link keyboard to bot PM."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, url=f"https://t.me/{_bot_username()}/?start={param}")]]
    )


async def _is_user_authorized(auth_user_id: int) -> bool:
    """Return True if `auth_user_id` has linked an AniList OAuth token."""
    return bool(await AUTH_USERS.find_one({"id": int(auth_user_id)}))


async def _reply_auth_required(message: Message) -> Message | None:
    """Prompt an unauthenticated user or anonymous channel to link AniList."""
    return await message.reply_text(
        "Please connect your account first to use this cmd\n"
        "Or connect your channel with /connect cmd if you are anonymous",
        reply_markup=_build_start_link_markup("auth", "Auth"),
    )


async def _resolve_auth_user(user_id: int | str, clicker: int | None = None) -> int:
    """Resolve an anonymous chat ID (any negative ID) to the account to act as.

    In a callback, pass the clicker: `check_user` already confirmed they hold
    the chat's link (or own the bot), so acting as them avoids a second link
    lookup that a concurrent re-link could change.
    """
    user_str = str(user_id)
    if user_str.startswith("-") and clicker is not None:
        return int(clicker)
    if user_str.startswith("-"):
        connected_user = await get_user_from_channel(user_str)
        if connected_user is not None:
            return int(connected_user)
    return int(user_id)


async def _store_query(media_type: str, search_query: str) -> str:
    """Store a search query in both bounded RAM cache and MongoDB 24h cache."""
    query_key = rand_key()
    cache = _MEDIA_CACHE_MAP[media_type]
    cache[query_key] = search_query
    await cache_set(f"{media_type.lower()}:{query_key}", search_query)
    return query_key


async def _ensure_cached_query(media_type: str, query_key: str) -> str | None:
    """Ensure `query_key` is present in RAM cache, restoring from MongoDB if needed."""
    cache = _MEDIA_CACHE_MAP.get(media_type)
    if cache is None:
        return None
    if query_key in cache:
        return cache[query_key]
    persisted = await cache_get(f"{media_type.lower()}:{query_key}")
    if persisted is not None:
        cache[query_key] = persisted
    return persisted



def _sanitize_photo_url(photo_url: str | None) -> str:
    """Return `failed_pic` when an image URL is missing or literal `'None'`."""
    if not photo_url or str(photo_url).strip() in ("", "None"):
        return failed_pic
    return str(photo_url)


def _track_pic_url(photo_url: str | None) -> None:
    """Queue a cover image URL for @webpagebot cache refresh if not already queued.

    The queue is only drained by the USER_SESSION preview-cache job, so skip it
    entirely when no user session is configured to avoid unbounded growth.
    """
    if anibot.user_client is not None and _is_trackable_pic(photo_url):
        PIC_LS.append(photo_url)


def _is_trackable_pic(photo_url: str | None) -> TypeGuard[str]:
    """A real cover URL (not a placeholder) that isn't queued yet."""
    if not photo_url or photo_url in (failed_pic, "None"):
        return False
    return photo_url not in no_pic and photo_url not in PIC_LS


async def _card_spoiler(update: Message | CallbackQuery, photo_url: str | None) -> bool:
    """Spoiler the picture of an 18+ title, unless the chat turned "Spoiler NSFW" off."""
    return await nsfw_spoiler(update, is_adult_card_image(photo_url))


async def _card_extras_kwargs(
    update: Message | CallbackQuery, photo_url: str | None, *, with_extras: bool = True
) -> dict[str, Any]:
    """An anime/manga card's External links section (replacing its Where to watch link),
    and a spoiler over the picture of an 18+ title."""
    kwargs: dict[str, Any] = {"spoiler": await _card_spoiler(update, photo_url)}
    extras = card_extras_for(photo_url) if with_extras else None
    if extras:
        kwargs.update(extra_html=extras, drop_links_to="start=watchlinks_")
    return kwargs


def _has_photo(photo_url: str | None) -> bool:
    return bool(photo_url) and str(photo_url).strip() not in ("", "None")


async def _reply_photo_safe(
    message: Message,
    photo_url: str | None,
    caption: str,
    reply_markup: InlineKeyboardMarkup | list | str | None = None,
    track_cache: bool = False,
) -> Message | None:
    """Reply with the card as a rich message (cover on top), else as a photo with caption.

    The photo falls back to `failed_pic` on a bad URL; its caption is cut to 1024 characters.
    """
    markup = normalize_markup(reply_markup)
    resolved_photo = _sanitize_photo_url(photo_url)
    layouts = await rich.card_layouts(
        resolved_photo if _has_photo(photo_url) else None,
        caption,
        fallback_photo=failed_pic if _has_photo(photo_url) else None,
        **await _card_extras_kwargs(message, photo_url),
    )
    if layouts:
        sent = await rich.try_reply_rich(message, layouts, reply_markup=markup)
        if sent is not None:
            if track_cache:
                _track_pic_url(resolved_photo)
            return sent
    caption = caption[:1024]
    spoiler = await _card_spoiler(message, photo_url)
    try:
        sent = await message.reply_photo(
            resolved_photo, caption=caption, reply_markup=markup, has_spoiler=spoiler
        )
        if track_cache:
            _track_pic_url(resolved_photo)
        return sent
    except URL_MEDIA_ERRORS:
        await clog("ANIBOT", str(photo_url), "LINK", msg=message)
        return await message.reply_photo(
            failed_pic, caption=caption, reply_markup=markup, has_spoiler=spoiler
        )


async def _edit_media_safe(
    callback_query: CallbackQuery,
    photo_url: str | None,
    caption: str,
    reply_markup: InlineKeyboardMarkup | list | str | None = None,
    track_cache: bool = False,
    parse_mode: ParseMode | None = None,
    with_extras: bool = True,
) -> None:
    """Edit a card: rich cards are redrawn as rich, photo cards get new media and caption.

    `with_extras=False` leaves out the External links section (for a card's sub-pages).

    Ignores `MessageNotModified` and falls back to `failed_pic` on a bad image URL.
    """
    markup = normalize_markup(reply_markup)
    resolved_photo = _sanitize_photo_url(photo_url)
    if rich.is_rich(callback_query.message):
        key = _picker_key(callback_query)
        layouts = await rich.card_layouts(
            resolved_photo if _has_photo(photo_url) else None,
            caption,
            parse_mode=parse_mode,
            fallback_photo=failed_pic if _has_photo(photo_url) else None,
            **await _card_extras_kwargs(callback_query, photo_url, with_extras=with_extras),
        )
        # Under the card's picker lock, so a picker swap that read the old card can't
        # write it back over this redraw (e.g. over the 18+ notice).
        async with _picker_lock(key) if key is not None else contextlib.nullcontext():
            await rich.edit_rich(
                callback_query,
                layouts,
                caption[:4096],
                reply_markup=markup,
                fallback_parse_mode=parse_mode,
                disable_preview=True,
            )
            if key is not None:
                # The redraw brought the card's own buttons back: forget any picker,
                # in memory and in the cache (it may be there only, after a restart).
                await _forget_card_picker(key)
        if track_cache:
            _track_pic_url(resolved_photo)
        return
    caption = caption[:1024]
    media_kwargs: dict[str, Any] = {
        "caption": caption,
        "has_spoiler": await _card_spoiler(callback_query, photo_url),
    }
    if parse_mode is not None:
        media_kwargs["parse_mode"] = parse_mode
    try:
        await callback_query.edit_message_media(
            InputMediaPhoto(resolved_photo, **media_kwargs),
            reply_markup=markup,
        )
        if track_cache:
            _track_pic_url(resolved_photo)
    except MessageNotModified:
        pass
    except URL_MEDIA_ERRORS:
        await clog("ANIBOT", str(photo_url), "LINK", cq=callback_query)
        try:
            await callback_query.edit_message_media(
                InputMediaPhoto(failed_pic, **media_kwargs),
                reply_markup=markup,
            )
        except MessageNotModified:
            pass





def _is_result_adult(result: tuple | list) -> bool:
    """Check adult flag on a parsed media result tuple without mutating `result[2]`."""
    return len(result) > 2 and bool(result[2]) and str(result[2][-1]) == "True"


async def _require_callback_admin(
    client: Client, callback_query: CallbackQuery, chat_id: int
) -> bool:
    """Verify the callback clicker is a bot OWNER or group admin/owner."""
    if not callback_query.from_user:
        await callback_query.answer()
        return False
    clicker_id = callback_query.from_user.id
    if clicker_id in OWNER:
        return True
    try:
        member = await client.get_chat_member(int(chat_id), clicker_id)
    except UserNotParticipant:
        await callback_query.answer()
        return False
    if member.status not in _ADMIN_STATUSES:
        await callback_query.answer(
            "You don't have enough permissions to change this!!!",
            show_alert=True,
        )
        return False
    return True


def _switch_button(label: str, enabled: bool, callback_data: str) -> InlineKeyboardButton:
    """An ON/OFF settings switch, drawn blue while on."""
    return tab_button(f"{label}: {'ON' if enabled else 'OFF'}", enabled, callback_data)


async def _build_settings_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """The group `/settings` keyboard reflecting live DB state, two buttons a row.

    Spoiler NSFW is hidden while Filter NSFW is on, since no 18+ media is shown then.
    """
    sfw = await is_sfw_chat(chat_id)
    buttons = [_switch_button("Filter NSFW", sfw, f"settogl_sfw_{chat_id}")]
    if not sfw:
        buttons.append(
            _switch_button("Spoiler NSFW", await spoiler_nsfw_chat(chat_id), f"settogl_spoil_{chat_id}")
        )
    airing = bool(await AIRING_GROUPS.find_one({"_id": chat_id}))
    buttons.append(_switch_button("Airing notifications", airing, f"settogl_notif_{chat_id}"))
    buttons.append(InlineKeyboardButton(text="Headlines", callback_data=f"headlines_call_{chat_id}"))
    return InlineKeyboardMarkup([buttons[i : i + 2] for i in range(0, len(buttons), 2)])


async def _show_settings_page(
    target: Message | CallbackQuery, rich_html: str, text: str, keyboard: InlineKeyboardMarkup
) -> None:
    """Send (for a Message) or redraw (for a CallbackQuery) a settings page, rich when possible."""
    if isinstance(target, CallbackQuery):
        await rich.edit_rich(target, rich_html, text, reply_markup=keyboard)
        return
    if await rich.try_reply_rich(target, rich_html, reply_markup=keyboard) is None:
        await target.reply_text(text=text, reply_markup=keyboard)


def _extract_media_photo_and_caption(media_type: str, result: tuple | list) -> tuple[str, str]:
    """Unpack `(photo_url, caption)` from parser result shapes across media types."""
    if media_type == "AIRING":
        return result[0][0], result[0][1]
    return result[0], result[1][0]


async def _handle_paginated_media_search(
    message: Message,
    *,
    media_type: str,
    usage_text: str,
    sfw_caption: str | None = None,
) -> None:
    """Shared execution pipeline for `/anilist`, `/manga`, `/character`, and `/airing`."""
    chat_id = chat_id_of(message)
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await reply_temp(message, usage_text)
        return

    search_query = parts[1].strip()
    display_user_id, auth_user_id = await resolve_users(message)
    is_authorized = await _is_user_authorized(auth_user_id)
    query_key = await _store_query(media_type, search_query)

    if media_type == "ANIME":
        result = await get_anilist(
            query_key, 1, auth=is_authorized, user=auth_user_id
        )
    elif media_type == "MANGA":
        result = await get_manga(
            query_key, 1, auth=is_authorized, user=auth_user_id
        )
    elif media_type == "CHARACTER":
        result = await get_character(
            query_key, 1, auth=is_authorized, user=auth_user_id
        )
    else:
        result = await get_airing(
            query_key, 1, auth=is_authorized, user=auth_user_id
        )

    if len(result) == 1:
        await reply_temp(message, result[0])
        return

    if (
        sfw_caption is not None
        and await is_sfw_chat(chat_id)
        and _is_result_adult(result)
    ):
        sfw_buttons = get_btns(
            media_type,
            list_query=query_key,
            list_page=1,
            user=display_user_id,
            result=result,
            auth=is_authorized,
            hide_adult=True,
        )
        await _reply_photo_safe(message, secrets.choice(no_pic), sfw_caption, reply_markup=sfw_buttons)
        return

    photo_url, caption = _extract_media_photo_and_caption(media_type, result)
    buttons = get_btns(
        media_type,
        list_query=query_key,
        list_page=1,
        user=display_user_id,
        result=result,
        auth=is_authorized,
    )
    await _reply_photo_safe(
        message,
        photo_url,
        caption,
        reply_markup=buttons,
        track_cache=(media_type != "CHARACTER"),
    )


async def _fetch_media_result(
    media_type: str,
    media_id: int,
    query_key: str | None,
    page: int | None,
    auth_user_id: int,
    display_user_id: int,
):
    """Re-fetch an AniList card after toggling favourites or updating list status."""
    if media_type == "ANIME":
        if query_key is None:
            return await get_anime(
                {"id": media_id}, auth=True, user=auth_user_id
            )
        return await get_anilist(
            query_key, page=cast(int, page), auth=True, user=auth_user_id
        )
    # Every card but a single anime opened by id carries its search query and page.
    query, page_num = cast(str, query_key), cast(int, page)
    if media_type == "MANGA":
        return await get_manga(
            query, page=page_num, auth=True, user=auth_user_id
        )
    if media_type == "AIRING":
        return await get_airing(query, auth=True, user=auth_user_id, page=page_num)
    if media_type == "CHARACTER":
        return await get_character(query, page_num, auth=True, user=auth_user_id)
    return await get_studios(
        query, page_num, user=auth_user_id, auth=True, display_user=display_user_id
    )


async def _refresh_media_message(
    callback_query: CallbackQuery,
    media_type: str,
    result: tuple | list,
    query_key: str | None,
    page: int | None,
    display_user_id: int,
    buttons: InlineKeyboardMarkup | None = None,
) -> None:
    """Refresh a message card after an authenticated list/favourite mutation.

    `buttons` replaces the card's usual keyboard (e.g. the list-status picker).
    """
    if len(result) == 1:
        return
    if media_type == "STUDIO":
        await rich.edit_rich(
            callback_query,
            await _studio_rich(result[0]),
            result[0],
            reply_markup=normalize_markup(result[1]),
            disable_preview=True,
        )
        return
    if media_type in ("ANIME", "MANGA", "AIRING") and _is_result_adult(result):
        # Without the message, there is no destination chat policy to check.
        if not callback_query.message:
            return
        if await is_sfw_chat(callback_query.message.chat.id):
            buttons = None
            if query_key is not None and page is not None:
                buttons = get_btns(
                    media_type,
                    result=result,
                    user=display_user_id,
                    auth=True,
                    list_query=query_key,
                    list_page=page,
                    hide_adult=True,
                )
            await _edit_media_safe(
                callback_query,
                secrets.choice(no_pic),
                _NSFW_MEDIA,
                reply_markup=buttons,
            )
            return
    if media_type == "ANIME" and query_key is None:
        photo_url, caption = result[0], result[1]
    else:
        photo_url, caption = _extract_media_photo_and_caption(media_type, result)
    if buttons is None:
        buttons = get_btns(
            media_type,
            result=result,
            user=display_user_id,
            auth=True,
            list_query=query_key,
            list_page=page,
        )
    await _edit_media_safe(callback_query, photo_url, caption, reply_markup=buttons)


async def _studio_rich(text: str) -> list[str]:
    """A studio's info card, or its anime list, as rich layouts."""
    if text.startswith("List of animes by"):
        return [rich.listing_to_rich("🎬 " + text)] if rich.RICH_ENABLED else []
    return await rich.card_layouts(None, "🏢 " + text)


def _build_browse_buttons(active_tab: str, user_id: int | str) -> InlineKeyboardMarkup:
    """Build Trending / Popular / Upcoming browse switcher buttons."""
    button_row = [
        tab_button(tab.capitalize(), tab == active_tab, f"browse_{tab}_{user_id}")
        for tab in _BROWSE_TABS
    ]
    return InlineKeyboardMarkup([button_row])


def _browse_icon(tab: str) -> str:
    """Heading emoji for a /browse tab."""
    return {"trending": "🔥 ", "popular": "⭐ ", "upcoming": "🗓 "}.get(tab, "")


async def _call_browse(tab: str, chat_id: int) -> str:
    """Call `get_browse` with this chat's 18+ filter applied."""
    return await get_browse(tab, sfw=await is_sfw_chat(chat_id))


def _extract_anilist_uid_from_card_url(card_url: str) -> int | None:
    """Extract numeric AniList user ID from `https://img.anili.st/user/<id>?a=...`."""
    raw_segment = card_url.rstrip("/").split("/")[-1].split("?")[0]
    return int(raw_segment) if raw_segment.isdigit() else None


# ---------------------------------------------------------------------------
# Search & Media Info Commands
# ---------------------------------------------------------------------------


@on_command("anime")
async def anime_cmd(_client: Client, message: Message):
    """Search single detailed Anime card by title or AniList ID."""
    chat_id = chat_id_of(message)
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await reply_temp(
            message,
            "Please give a query to search about\nexample: /anime Ao Haru Ride",
        )
        return

    search_query = parts[1].strip()
    display_user_id, auth_user_id = await resolve_users(message)
    is_authorized = await _is_user_authorized(auth_user_id)
    variables: dict[str, Any] = (
        {"id": int(search_query)}
        if search_query.isdigit()
        else {"search": search_query}
    )
    result = await get_anime(
        variables,
        user=auth_user_id,
        auth=is_authorized,
    )
    if len(result) == 1:
        await reply_temp(message, result[0])
        return

    if await is_sfw_chat(chat_id) and _is_result_adult(result):
        await _reply_photo_safe(
            message, secrets.choice(no_pic), _NSFW_MEDIA
        )
        return

    photo_url, caption = result[0], result[1]
    buttons = get_btns("ANIME", result=result, user=display_user_id, auth=is_authorized)
    await _reply_photo_safe(
        message, photo_url, caption, reply_markup=buttons, track_cache=True
    )


@on_command("manga")
async def manga_cmd(_client: Client, message: Message):
    """Search paginated Manga info."""
    await _handle_paginated_media_search(
        message,
        media_type="MANGA",
        usage_text=(
            "Please give a query to search about\n"
            "example: /manga The teasing master Takagi san"
        ),
        sfw_caption=_NSFW_MEDIA,
    )


@on_command("character")
async def character_cmd(_client: Client, message: Message):
    """Search paginated Character info."""
    await _handle_paginated_media_search(
        message,
        media_type="CHARACTER",
        usage_text="Please give a query to search about\nexample: /character Nezuko",
    )


@on_command("anilist")
async def anilist_cmd(_client: Client, message: Message):
    """Search paginated Anime matches."""
    await _handle_paginated_media_search(
        message,
        media_type="ANIME",
        usage_text="Please give a query to search about\nexample: /anilist rezero",
        sfw_caption=_NSFW_MEDIA,
    )


@on_command("flex", "user")
async def flex_cmd(_client: Client, message: Message):
    """Display AniList user stats for a username (`/user`) or linked account (`/flex`)."""
    parts = (message.text or message.caption or "").split(" ", 1)
    # Pick the branch from the command the filter matched, the same name /disable
    # was checked against (the raw text can differ, e.g. `/userHanabiBot`).
    command_name = matched_command(message) or _extract_command_name(parts[0])
    is_user_lookup = command_name == "user"

    if is_user_lookup:
        if len(parts) < 2 or not parts[1].strip():
            await reply_temp(
                message,
                "Please give an anilist username to search about\nexample: /user Lostb053",
            )
            return
        variables: dict[str, str] | None = {"search": parts[1].strip()}
    else:
        variables = None

    display_user_id, auth_user_id = await resolve_users(message)
    if not is_user_lookup and not await _is_user_authorized(auth_user_id):
        await _reply_auth_required(message)
        return

    request_mode = "user" if is_user_lookup else "flex"
    result = await get_user(variables, request_mode, auth_user_id, display_user_id)
    if len(result) == 1:
        await reply_temp(message, result[0])
        return

    photo_url, caption, buttons = result
    await _reply_photo_safe(message, photo_url, caption, reply_markup=buttons)


@on_command("top")
async def top_tags_cmd(_client: Client, message: Message):
    """List top-rated anime overall or filtered by genre/tag."""
    chat_id = chat_id_of(message)
    parts = (message.text or message.caption or "").split(" ", 1)
    genre_or_tag = parts[1].strip() if len(parts) == 2 and parts[1].strip() else "None"
    user_id = extract_user_id(message)

    sfw_group = await is_sfw_chat(chat_id)
    result = await get_top_animes(genre_or_tag, page=1, user=user_id, sfw=sfw_group)
    if len(result) == 1:
        await reply_temp(message, result[0])
        return

    (reply_text, is_nsfw), buttons = result
    # Re-read (a cache hit) in case an admin turned the filter on during the query.
    if str(is_nsfw) == "True" and await is_sfw_chat(chat_id):
        await message.reply_text("No nsfw stuff allowed in this group!!!")
        return

    await rich.reply_rich(
        message,
        rich.listing_to_rich("🏆 " + reply_text),
        reply_text,
        reply_markup=normalize_markup(buttons),
        disable_preview=True,
    )


@on_command("studio")
async def studio_cmd(_client: Client, message: Message):
    """Search anime studios on AniList."""
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await reply_temp(
            message,
            "Please give a query to search about!!!\nExample: /studio ufotable",
        )
        return

    search_query = parts[1].strip()
    display_user_id, auth_user_id = await resolve_users(message)
    is_authorized = await _is_user_authorized(auth_user_id)
    query_key = await _store_query("STUDIO", search_query)

    result = await get_studios(
        query_key, 1, user=auth_user_id, display_user=display_user_id, auth=is_authorized
    )
    if len(result) == 1:
        await reply_temp(message, "No results found!!!")
        return

    reply_text, buttons = result[0], result[1]
    await rich.reply_rich(
        message,
        await _studio_rich(reply_text),
        reply_text,
        reply_markup=normalize_markup(buttons),
        disable_preview=True,
    )


@on_command("airing")
async def airing_cmd(_client: Client, message: Message):
    """Check anime airing status and next episode countdown."""
    await _handle_paginated_media_search(
        message,
        media_type="AIRING",
        usage_text=(
            "Please give a query to search about\n"
            "example: /airing Fumetsu no Anata e"
        ),
        sfw_caption=_NSFW_MEDIA,
    )


# ---------------------------------------------------------------------------
# OAuth, Group Settings & User Account Commands
# ---------------------------------------------------------------------------


_ALREADY_LINKED_TEXT = "Please /logout first to connect a different account with /auth"


@on_command("auth")
async def auth_link_cmd(_client: Client, message: Message):
    """Send AniList OAuth authorization link in PM or redirect from groups."""
    user_id = (message.from_user.id if message.from_user else 0)
    if user_id and await _is_user_authorized(user_id):
        await message.reply_text(_ALREADY_LINKED_TEXT)
        return
    if message.chat.id == user_id and user_id != 0:
        oauth_state = await create_oauth_state(user_id)
        oauth_url = (
            "https://anilist.co/api/v2/oauth/authorize"
            f"?client_id={ANILIST_CLIENT}"
            f"&redirect_uri={ANILIST_REDIRECT_URL}"
            "&response_type=code"
            f"&state={oauth_state}"
        )
        text = "Click the below button to authorize yourself"
        if ANILIST_REDIRECT_URL == ANILIST_PIN_REDIRECT_URL:
            text += (
                "\n\nAniList will then show you a code. Copy it and send it here as "
                f"<code>{html.escape(TRIGGERS[0])}code your-code</code>."
            )
        await message.reply_text(
            text=text,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(text="Authorize", url=oauth_url)]]
            ),
        )
    else:
        await message.reply_text(
            "Go to bot pm to authorize yourself!!!",
            reply_markup=_build_start_link_markup("auth", "Auth"),
        )


@on_command("settings", only=NOT_PRIVATE)
async def settings_cmd(_client: Client, message: Message):
    """Open group settings menu for admins, owners, and connected channels."""
    chat_id = chat_id_of(message)
    user_id = extract_user_id(message)
    chat_type = message.chat.type

    has_permission = (
        user_id in OWNER
        or chat_type == ChatType.CHANNEL
        or user_id == chat_id
    )
    if not has_permission:
        try:
            member_status = (await anibot.get_chat_member(chat_id, user_id)).status
        except UserNotParticipant:
            member_status = None
        has_permission = member_status in _ADMIN_STATUSES

    if not has_permission:
        return

    keyboard = await _build_settings_keyboard(chat_id)
    await _show_settings_page(message, _SETTINGS_RICH, setting_text, keyboard)


# Not `on_command`: /code has never matched the `/code@BotName` form, and the
# pasted AniList code should stay in a private chat anyway.
_CODE_FLT = filters.private & filters.command("code", prefixes=TRIGGERS)


@anibot.on_message(_CODE_FLT)
@anibot.on_edited_message(_CODE_FLT)
@control_user
async def man_code_cmd(_client: Client, message: Message):
    """Exchange manual AniList OAuth authorization code in private chat."""
    raw_text = message.text or message.caption or ""
    parts = raw_text.split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await message.reply_text(
            "Send the code you obtained from website along with the cmd"
        )
        return
    manual_code = parts[1].strip()
    callback_doc = await AUTH_USERS.find_one({"code": manual_code, "id": "pending"})
    if callback_doc and message.from_user and callback_doc.get("owner") != message.from_user.id:
        # A code the callback server received belongs to whoever ran /auth.
        await message.reply_text(
            "This login code was started from a different Telegram account.\n"
            "Send /auth here to link your own AniList account."
        )
        return
    await code_cmd(manual_code, message)


async def code_cmd(code: str, message: Message):
    """Exchange an AniList OAuth authorization `code` for a bearer access token."""
    if not message.from_user:
        return
    clean_code = code.strip()
    try:
        await _exchange_oauth_code(clean_code, message.from_user.id, message)
    finally:
        # OAuth codes are single-use: always drop the pending callback record.
        await AUTH_USERS.find_one_and_delete({"code": clean_code, "id": "pending"})


async def _exchange_oauth_code(clean_code: str, user_id: int, message: Message) -> None:
    """Swap an AniList authorization code for a token and store it for user_id."""
    if await _is_user_authorized(user_id):
        await message.reply_text(_ALREADY_LINKED_TEXT)
        return

    headers = dict(_JSON_HEADERS)
    payload = {
        "grant_type": "authorization_code",
        "client_id": ANILIST_CLIENT,
        "client_secret": ANILIST_SECRET,
        "redirect_uri": ANILIST_REDIRECT_URL,
        "code": clean_code,
    }
    response_data: dict[str, Any] = {}
    try:
        http_session = await get_session()
        async with http_session.post(
            "https://anilist.co/api/v2/oauth/token",
            headers=headers,
            json=payload,
        ) as resp:
            response_data = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError, TypeError):
        response_data = {}

    access_token = response_data.get("access_token") if isinstance(response_data, dict) else None
    profile = await _fetch_viewer_profile(access_token) if access_token else None
    if not profile:
        await message.reply_text(
            "Please retry authorization process!!!\n"
            "Something unexpected happened"
        )
        return

    # Ask before saving: whoever approved on AniList might not be this Telegram user.
    link_key = secrets.token_hex(6)
    await OAUTH_PENDING_LINKS.insert_one(
        {
            "_id": link_key,
            "user": user_id,
            "token": access_token,
            "name": profile["name"],
            "created_at": datetime.now(UTC),
        }
    )
    await message.reply_text(
        f"Link AniList account **{profile['name']}** to this Telegram account?\n"
        f"{profile.get('siteUrl') or ''}\n\n"
        "If this isn't your AniList account, tap Cancel.",
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("Confirm", callback_data=f"authok_{link_key}_{user_id}"),
                InlineKeyboardButton("Cancel", callback_data=f"authno_{link_key}_{user_id}"),
            ]]
        ),
    )


_VIEWER_PROFILE_QUERY = "query { Viewer { name siteUrl } }"
_PENDING_LINK_TTL_SECONDS = 600


async def _fetch_viewer_profile(access_token: str) -> dict | None:
    """Return the AniList Viewer's {name, siteUrl} for access_token, or None on failure."""
    try:
        http_session = await get_session()
        async with http_session.post(
            "https://graphql.anilist.co",
            json={"query": _VIEWER_PROFILE_QUERY},
            headers={
                "Authorization": f"Bearer {access_token}",
                **_JSON_HEADERS,
            },
        ) as resp:
            data = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError, TypeError):
        return None
    viewer = ((data or {}).get("data") or {}).get("Viewer") if isinstance(data, dict) else None
    if isinstance(viewer, dict) and viewer.get("name"):
        return viewer
    return None


@on_button(r"^auth(ok|no)_(.*)")
async def auth_confirm_btn(_client: Client, cq: CallbackQuery):
    """Save (Confirm) or discard (Cancel) a pending AniList account link."""
    parts = callback_text(cq).split("_")
    if len(parts) != 3:
        return await cq.answer("Invalid callback data.", show_alert=True)
    action, link_key = parts[0], parts[1]
    # Bind to the clicker too: bot owners pass check_user for any button.
    pending = await OAUTH_PENDING_LINKS.find_one_and_delete(
        {"_id": link_key, "user": cq.from_user.id}
    )
    if not pending or _is_pending_link_stale(pending):
        await edit_text_safe(cq, "This link request expired. Send /auth to start again.")
        return await cq.answer()
    if action == "authno":
        await edit_text_safe(cq, "Cancelled. No AniList account was linked.")
        return await cq.answer()
    if await _is_user_authorized(pending["user"]):
        # An older prompt must not silently replace a link confirmed since.
        await edit_text_safe(cq, _ALREADY_LINKED_TEXT)
        return await cq.answer()
    # Upsert keeps one token document per user even if two logins race.
    await AUTH_USERS.update_one(
        {"id": pending["user"]}, {"$set": {"token": pending["token"]}}, upsert=True
    )
    await edit_text_safe(cq, f"Linked AniList account **{pending.get('name', '')}**.")
    await cq.answer("Authorization successful!")


def _is_pending_link_stale(pending: dict) -> bool:
    """Return True if a pending AniList link is older than its 10-minute lifetime."""
    created_at = pending.get("created_at")
    if not isinstance(created_at, datetime):
        return True
    if created_at.tzinfo is None:  # PyMongo returns naive UTC datetimes by default
        created_at = created_at.replace(tzinfo=UTC)
    return (datetime.now(UTC) - created_at).total_seconds() > _PENDING_LINK_TTL_SECONDS


@on_command("me", "activity")
async def activity_cmd(_client: Client, message: Message):
    """Show recent AniList media list activity for the linked user."""
    display_user_id, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await _reply_auth_required(message)
        return

    user_result = await get_user(None, "flex", auth_user_id, display_user_id)
    if len(user_result) == 1:
        await reply_temp(message, user_result[0])
        return

    anilist_uid = _extract_anilist_uid_from_card_url(user_result[0])
    if anilist_uid is None:
        await reply_temp(message, "Could not resolve AniList user profile.")
        return

    photo_url, activity_text, _ = await get_user_activity(
        anilist_uid, user=int(auth_user_id), display_user=int(display_user_id)
    )
    buttons = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Profile", url=f"https://anilist.co/user/{anilist_uid}")]]
    )
    await _reply_photo_safe(
        message,
        photo_url,
        activity_text or "No recent activity found.",
        reply_markup=buttons,
    )


_FAV_CATEGORY_ROWS = (
    (("ANIME", "Anime"), ("MANGA", "Manga"), ("CHAR", "Characters")),
    (("STAFF", "Staff"), ("STUDIO", "Studios")),
)


def _fav_category_rows(
    anilist_uid: int | str, has_back: str, display_user: int | str
) -> list[list[InlineKeyboardButton]]:
    """Category buttons for /favourites: each opens page 1 of that favourites list."""
    return [
        [
            InlineKeyboardButton(
                label,
                callback_data=f"myfavqry_{key}_{anilist_uid}_1_{has_back}_{display_user}",
            )
            for key, label in row
        ]
        for row in _FAV_CATEGORY_ROWS
    ]


@on_command("favourites")
async def favourites_cmd(_client: Client, message: Message):
    """Browse the linked user's favourite anime, manga, characters, staff and studios."""
    display_user_id, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await _reply_auth_required(message)
        return

    user_result = await get_user(None, "flex", auth_user_id, display_user_id)
    if len(user_result) == 1:
        await reply_temp(message, user_result[0])
        return

    anilist_uid = _extract_anilist_uid_from_card_url(user_result[0])
    if anilist_uid is None:
        await reply_temp(message, "Could not resolve AniList user profile.")
        return

    rows = _fav_category_rows(anilist_uid, "no", display_user_id)
    rows.append([InlineKeyboardButton("Profile", url=f"https://anilist.co/user/{anilist_uid}")])
    buttons = InlineKeyboardMarkup(rows)
    await _reply_photo_safe(
        message,
        user_result[0],
        "Choose one of the below options",
        reply_markup=buttons,
    )


@on_command("logout")
async def logout_cmd(_client: Client, message: Message):
    """Unlink the user's AniList OAuth token in PM."""
    user_id = (message.from_user.id if message.from_user else 0)
    chat_id = chat_id_of(message)
    if chat_id == user_id and user_id != 0:
        if await _is_user_authorized(user_id):
            await AUTH_USERS.find_one_and_delete({"id": user_id})
            await message.reply_text("Logged out!!!")
        else:
            await message.reply_text("You are not authorized to begin with!!!")
    else:
        await message.reply_text(
            "Send this cmd in pm!!!",
            reply_markup=_build_start_link_markup("logout", "Logout"),
        )


@on_command("browse")
async def browse_cmd(_client: Client, message: Message):
    """Browse Trending, Popular, and Upcoming seasonal anime."""
    chat_id = chat_id_of(message)
    user_id = extract_user_id(message)
    reply_text = await _call_browse("trending", chat_id)
    await rich.reply_rich(
        message,
        rich.listing_to_rich(_browse_icon("trending") + reply_text),
        reply_text,
        reply_markup=_build_browse_buttons("trending", user_id),
        disable_preview=True,
    )


@on_command("birthdays")
async def birthdays_cmd(_client: Client, message: Message):
    """List the most-favourited characters whose birthday is today."""
    chat_id = chat_id_of(message)
    sfw = message.chat.type != ChatType.PRIVATE and await is_sfw_chat(chat_id)
    birthdays_text = await get_birthday_characters(sfw=sfw)
    await rich.reply_rich(
        message,
        rich.listing_to_rich(birthdays_text, is_html=True),
        birthdays_text,
        disable_preview=True,
    )


_SCORE_USAGE = (
    "Usage: `/score <anime|manga> <AniList ID> <0-10>`\n"
    "Example: `/score anime 154587 8.5` (0 clears the score)"
)


def _is_media_ref(tokens: list[str]) -> bool:
    """`tokens[1:3]` name a media type and a numeric AniList ID (`anime 154587`)."""
    return tokens[1].lower() in ("anime", "manga") and tokens[2].isdigit()


def _parse_score(raw: str) -> float | None:
    """Parse a 0-10 score with at most one decimal; None if invalid."""
    try:
        value = float(raw)
    except ValueError:
        return None
    if not 0 <= value <= 10 or round(value, 1) != value:
        return None
    return value


def _format_score_result(info: dict) -> str:
    if info.get("not_in_list"):
        return f"**{info['title']}** is not in your list yet. Add it with the list button first."
    score = info.get("score") or 0
    if not score:
        return f"Cleared your score for **{info['title']}**."
    return f"Scored **{info['title']}** `{score:g}/10`."


def _score_keypad(media_type: str, media_id: int, user_id: int) -> InlineKeyboardMarkup:
    """1-10 buttons in two rows, plus Clear and Close."""
    def score_btn(label: str, value: int) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            label, callback_data=f"scoreset_{media_type}_{media_id}_{value}_{user_id}"
        )

    return InlineKeyboardMarkup(
        [
            [score_btn(str(n), n) for n in range(1, 6)],
            [score_btn(str(n), n) for n in range(6, 11)],
            [
                score_btn("Clear", 0),
                InlineKeyboardButton("Close", callback_data=f"progclose_{user_id}"),
            ],
        ]
    )


@on_command("score")
async def score_cmd(_client: Client, message: Message):
    """Set your AniList score: `/score <anime|manga> <ID> <0-10>`."""
    _, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await message.reply_text("Authorize your AniList account first with /auth.")
        return
    tokens = (message.text or message.caption or "").split()
    score = _parse_score(tokens[3]) if len(tokens) == 4 else None
    if score is None or not _is_media_ref(tokens):
        await message.reply_text(_SCORE_USAGE)
        return
    info = await set_media_score(int(tokens[2]), tokens[1].upper(), score, auth_user_id)
    if not info:
        await message.reply_text("Failed to update the score. Check the ID and try again.")
        return
    await message.reply_text(_format_score_result(info))


@on_button(r"^score(menu|set)_(.*)")
async def score_btn_cb(_client: Client, cq: CallbackQuery):
    """Open the score keypad from a card (scoremenu_) or apply a picked score (scoreset_)."""
    parts = callback_text(cq).split("_")
    media_type, media_id, user_id = parts[1], int(parts[2]), int(parts[-1])
    if parts[0] == "scoremenu":
        keypad = _score_keypad(media_type, media_id, user_id)
        if await _open_card_picker(cq, _with_header("Pick your score (out of 10)", keypad)):
            await cq.answer()
            return
        if cq.message:
            await cq.message.reply_text("Pick your score (out of 10):", reply_markup=keypad)
        await cq.answer()
        return
    auth_user_id = await _resolve_auth_user(user_id, cq.from_user.id)
    info = await set_media_score(media_id, media_type, int(parts[3]), auth_user_id)
    if not info:
        await cq.answer("Failed to update the score.", show_alert=True)
        return
    if await _redraw_saved_card(cq, media_type, media_id, user_id) or await _close_card_picker(cq):
        await cq.answer(_format_score_result(info).replace("**", "").replace("`", ""), show_alert=True)
        return
    await edit_text_safe(cq, _format_score_result(info))
    await cq.answer()


@on_command("gettags", "getgenres")
async def list_tags_genres_cmd(_client: Client, message: Message):
    """List all AniList tags (`/gettags`) or genres (`/getgenres`)."""
    chat_id = chat_id_of(message)
    raw_text = (message.text or message.caption or "")
    command_name = matched_command(message) or _extract_command_name(raw_text)
    if await is_sfw_chat(chat_id) and "nsfw" in raw_text.lower():
        await message.reply_text("No nsfw allowed here!!!")
        return
    is_tags = command_name == "gettags"
    taxonomy_html = await get_taxonomy_rich(
        "tags" if is_tags else "genres", want_nsfw="nsfw" in raw_text.lower()
    )
    if taxonomy_html and await rich.try_reply_rich(message, taxonomy_html):
        return
    replies = await get_all_tags(raw_text) if is_tags else [await get_all_genres()]
    await reply_chunks(message, replies)


# ---------------------------------------------------------------------------
# Callback Query Handlers
# ---------------------------------------------------------------------------


@on_button(r"^page_(.*)")
async def page_btn(_client: Client, cq: CallbackQuery):
    """Paginate `/anilist`, `/manga`, `/character`, and `/airing` search results."""
    _, media_type, query_key, page_str, auth_str, user_str = callback_text(cq).split("_")
    chat_id = callback_chat_id(cq)
    if await _ensure_cached_query(media_type, query_key) is None:
        await cq.answer(_QUERY_EXPIRED, show_alert=True)
        return

    page_num = int(page_str)
    is_authorized = auth_str == "True"
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)

    fetcher: Callable[..., Awaitable[Any]]
    if media_type in ("ANIME", "MANGA"):
        fetcher = get_anilist if media_type == "ANIME" else get_manga
        result = await fetcher(
            query_key,
            page_num,
            auth=is_authorized,
            user=auth_user_id,
        )
    else:
        fetcher = get_character if media_type == "CHARACTER" else get_airing
        result = await fetcher(
            query_key,
            page_num,
            auth=is_authorized,
            user=auth_user_id,
        )

    if len(result) == 1 or "No results Found" in result:
        await cq.answer("No more results available!!!", show_alert=True)
        return

    if (
        media_type != "CHARACTER"
        and await is_sfw_chat(chat_id)
        and _is_result_adult(result)
    ):
        sfw_buttons = get_btns(
            media_type,
            list_query=query_key,
            list_page=page_num,
            result=result,
            user=display_user_id,
            auth=is_authorized,
            hide_adult=True,
        )
        await _edit_media_safe(
            cq,
            secrets.choice(no_pic),
            _NSFW_MEDIA,
            reply_markup=sfw_buttons,
        )
        await cq.answer()
        return

    photo_url, caption = _extract_media_photo_and_caption(media_type, result)
    buttons = get_btns(
        media_type,
        list_query=query_key,
        list_page=page_num,
        result=result,
        user=display_user_id,
        auth=is_authorized,
    )
    await _edit_media_safe(
        cq,
        photo_url,
        caption,
        reply_markup=buttons,
        track_cache=(media_type != "CHARACTER"),
    )
    await cq.answer()


@on_button(r"^pgstudio_(.*)")
async def studio_pg_btn(_client: Client, cq: CallbackQuery):
    """Paginate `/studio` search results."""
    _, page_str, query_key, auth_str, user_str = callback_text(cq).split("_")
    if await _ensure_cached_query("STUDIO", query_key) is None:
        await cq.answer(_QUERY_EXPIRED, show_alert=True)
        return

    is_authorized = auth_str == "True"
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    result = await get_studios(
        query_key,
        page=int(page_str),
        user=auth_user_id,
        display_user=display_user_id,
        auth=is_authorized,
    )
    if len(result) == 1:
        await cq.answer("No more results available!!!", show_alert=True)
        return
    await rich.edit_rich(
        cq,
        await _studio_rich(result[0]),
        result[0],
        reply_markup=normalize_markup(result[1]),
        disable_preview=True,
    )
    await cq.answer()


@on_button(r"^stuani_(.*)")
async def studio_ani_btn(_client: Client, cq: CallbackQuery):
    """Paginate anime produced by a selected studio."""
    _, page_str, studio_id_str, studio_page_str, query_key, auth_str, user_str = (
        callback_text(cq).split("_")
    )
    await _ensure_cached_query("STUDIO", query_key)
    is_authorized = auth_str == "True"
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    result = await get_studio_animes(
        int(studio_id_str),
        int(page_str),
        query_key,
        studio_page_str,
        auth_user_id,
        display_user_id,
        is_authorized,
    )
    if len(result) == 1:
        await cq.answer("No results available!!!", show_alert=True)
        return
    await rich.edit_rich(
        cq,
        await _studio_rich(result[0]),
        result[0],
        reply_markup=normalize_markup(result[1]),
        disable_preview=True,
    )
    await cq.answer()


@on_button(r"^btn_(.*)")
async def anime_btn(_client: Client, cq: CallbackQuery):
    """Navigate directly to an anime card by ID (Prequel / Sequel / Back)."""
    parts = callback_text(cq).split("_")
    media_id = int(parts[1])
    is_authorized = parts[2] == "True"
    display_user_id = int(parts[-1])
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    chat_id = callback_chat_id(cq)

    result = await get_anime(
        {"id": media_id},
        auth=is_authorized,
        user=auth_user_id,
    )
    if len(result) == 1:
        await cq.answer(result[0][:200], show_alert=True)
        return
    if await is_sfw_chat(chat_id) and _is_result_adult(result):
        await cq.answer(
            _NSFW_MEDIA,
            show_alert=True,
        )
        return

    photo_url, caption = result[0], result[1]
    buttons = get_btns(
        "ANIME", result=result, user=display_user_id, auth=is_authorized
    )
    await _edit_media_safe(
        cq, photo_url, caption, reply_markup=buttons, track_cache=True
    )
    await cq.answer()


@on_button(r"^topanimu_(.*)")
async def top_tags_btn(_client: Client, cq: CallbackQuery):
    """Paginate `/top` genre/tag rankings."""
    _, payload = callback_text(cq).split("_", 1)
    genre_or_tag, page_str, user_str = payload.rsplit("_", 2)
    chat_id = callback_chat_id(cq)

    sfw_group = await is_sfw_chat(chat_id)
    result = await get_top_animes(
        genre_or_tag, page=int(page_str), user=int(user_str), sfw=sfw_group
    )
    if len(result) == 1:
        await cq.answer(result[0], show_alert=True)
        return
    (reply_text, is_nsfw), buttons = result
    # Re-read (a cache hit) in case an admin turned the filter on during the query.
    if str(is_nsfw) == "True" and await is_sfw_chat(chat_id):
        await cq.answer("No nsfw stuff allowed in this group!!!", show_alert=True)
        return

    await rich.edit_rich(
        cq,
        rich.listing_to_rich("🏆 " + reply_text),
        reply_text,
        reply_markup=normalize_markup(buttons),
        disable_preview=True,
    )
    await cq.answer()


# The group settings buttons (settogl_, headlines_) end in the *group* ID, not
# a user ID, so `check_user` would reject them; each one checks for a group admin via
# `_require_callback_admin` instead. That is why they skip `on_button`.
@anibot.on_callback_query(filters.regex(pattern=r"^settogl_(.*)"))
async def nsfw_toggle_btn(client: Client, cq: CallbackQuery):
    """Toggle group NSFW filter or airing alerts (`cr` kept for old Crunchyroll buttons)."""
    parts = callback_text(cq).split("_")
    action = parts[1]
    chat_id = int(parts[2])
    if not await _require_callback_admin(client, cq, chat_id):
        return

    toggle_target = _SETTINGS_TOGGLE_COLLECTIONS.get(action)
    if toggle_target is not None:
        collection, key_field = toggle_target
        filter_doc = {key_field: chat_id}
        now_enabled = not await collection.find_one(filter_doc)
        if now_enabled:
            await collection.insert_one(filter_doc)
        else:
            await collection.find_one_and_delete(filter_doc)
        if action == "sfw":
            remember_sfw_state(chat_id, now_enabled)
    elif action == "spoil" and not await is_sfw_chat(chat_id):
        # Spoilers are on by default: an NSFW_UNSPOILED_GROUPS entry turns them off.
        now_spoiling = not await spoiler_nsfw_chat(chat_id)
        if now_spoiling:
            await NSFW_UNSPOILED_GROUPS.find_one_and_delete({"_id": chat_id})
        else:
            await NSFW_UNSPOILED_GROUPS.insert_one({"_id": chat_id})
        remember_spoiler_state(chat_id, now_spoiling)

    keyboard = await _build_settings_keyboard(chat_id)
    await cq.answer()
    await _show_settings_page(cq, _SETTINGS_RICH, setting_text, keyboard)


@on_button(r"^myacc_(.*)")
async def flex_btn(_client: Client, cq: CallbackQuery):
    """Switch from `/flex` profile stats to recent user activity."""
    await cq.answer()
    parts = callback_text(cq).split("_")
    anilist_uid = int(parts[1])
    display_user_id = int(parts[-1])
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)

    photo_url, caption, buttons = await get_user_activity(
        anilist_uid, user=auth_user_id, display_user=display_user_id
    )
    await _edit_media_safe(
        cq, photo_url, caption or "No recent activity found.", reply_markup=buttons
    )


@on_button(r"^myfavs_(.*)")
async def list_favourites_btn(_client: Client, cq: CallbackQuery):
    """Display the favourites category menu."""
    await cq.answer()
    _, anilist_uid, has_back, display_user_str = callback_text(cq).split("_")
    rows = _fav_category_rows(anilist_uid, has_back, display_user_str)
    if has_back == "yes":
        rows.append(
            [InlineKeyboardButton("Back", callback_data=f"getusrbc_{display_user_str}")]
        )
    else:
        rows.append(
            [InlineKeyboardButton("Profile", url=f"https://anilist.co/user/{anilist_uid}")]
        )
    card_url = f"https://img.anili.st/user/{anilist_uid}?a={time.time()}"
    await _edit_media_safe(
        cq,
        card_url,
        "Choose one of the below options",
        reply_markup=InlineKeyboardMarkup(rows),
    )


@on_button(r"^myfavqry_(.*)")
async def favourites_btn(_client: Client, cq: CallbackQuery):
    """Paginate user favourites within a chosen category (ANIME / MANGA / CHAR / STAFF / STUDIO)."""
    await cq.answer()
    _, category, anilist_uid, page_str, has_back, display_user_str = (
        callback_text(cq).split("_")
    )
    display_user_id = int(display_user_str)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    photo_url, caption, buttons = await get_user_favourites(
        anilist_uid,
        auth_user_id,
        category,
        page_str,
        has_back,
        display_user=display_user_id,
    )
    await _edit_media_safe(cq, photo_url, caption, reply_markup=buttons)


@on_button(r"^getusrbc_(.*)")
async def get_user_back_btn(_client: Client, cq: CallbackQuery):
    """Return to `/flex` user stats card from Favourites or Activity views."""
    await cq.answer()
    display_user_str = callback_text(cq).split("_")[1]
    auth_user_id = await _resolve_auth_user(display_user_str, cq.from_user.id)
    result = await get_user(
        None, "flex", user=auth_user_id, display_user=display_user_str
    )
    if len(result) == 1:
        return
    photo_url, caption, buttons = result
    await _edit_media_safe(cq, photo_url, caption, reply_markup=buttons)


@on_button(r"^fav_(.*)")
async def toggle_favourites_btn(
    _client: Client, cq: CallbackQuery
):
    """Toggle AniList favourite status for an Anime, Manga, Character, Airing, Staff, or Studio."""
    # fav_<TYPE>_<id>_<user> from a single card (e.g. /anime), or
    # fav_<TYPE>_<id>_<query key>_<page>_<user> from a paginated search, whose
    # cached query must still exist to redraw the card afterwards.
    parts = callback_text(cq).split("_")
    media_type = parts[1]
    has_list_query = (media_type == "ANIME" and len(parts) > 4) or media_type != "ANIME"
    if (
        has_list_query
        and len(parts) >= 6
        and await _ensure_cached_query(media_type, parts[3]) is None
    ):
        await cq.answer(_QUERY_EXPIRED, show_alert=True)
        return

    media_id = int(parts[2])
    display_user_id = int(parts.pop())
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)

    outcome = await toggle_favourites(id_=media_id, media=media_type, user=auth_user_id)
    if outcome != "ok":
        await cq.answer("Failed to update!!!", show_alert=True)
        return
    # Past this point the toggle is saved; a FloodWait must not rerun the handler.
    with contextlib.suppress(FloodWait):
        await cq.answer("Updated", show_alert=True)

    query_key = parts[3] if len(parts) >= 5 else None
    page_num = int(parts[4]) if len(parts) >= 5 else None

    async def redraw() -> None:
        if media_type == "STAFF":
            if query_key is not None and page_num is not None:
                await _show_staff_view(cq, query_key, "info", page_num, display_user_id)
            return
        result = await _fetch_media_result(
            media_type, media_id, query_key, page_num, auth_user_id, display_user_id
        )
        await _refresh_media_message(
            cq, media_type, result, query_key, page_num, display_user_id
        )

    # The toggle is already saved. A FloodWait escaping here would make the handler
    # wrapper rerun the whole callback and toggle the favourite back, so retry
    # only the redraw.
    try:
        await redraw()
    except FloodWait as exc:
        await asyncio.sleep(int(getattr(exc, "value", 5)) + 1)
        with contextlib.suppress(FloodWait):
            await redraw()


@on_button(r"^(lsadd|lsupdt)_(.*)")
async def list_update_anilist_btn(
    _client: Client, cq: CallbackQuery
):
    """Expand Add-to-List / Update-in-List button into a status selection keyboard."""
    action, tail = callback_text(cq).split("_", 1)
    prefix = "lsas" if action == "lsadd" else "lsus"

    rows: list[list[InlineKeyboardButton]] = []
    current_row: list[InlineKeyboardButton] = []
    for status_code, status_label in _LIST_STATUSES:
        current_row.append(
            InlineKeyboardButton(
                text=status_label,
                callback_data=f"{prefix}_{status_code}_{tail}",
            )
        )
        if len(current_row) == 3:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)

    if action == "lsupdt":
        rows.append(
            [InlineKeyboardButton("Delete", callback_data=f"dlt_0_{tail}")]
        )
    if rich.is_rich(cq.message) and rich.RICH_BUTTONS:
        rows.append([InlineKeyboardButton("Close", callback_data=f"progclose_{tail.rsplit('_', 1)[-1]}")])
        picker = _with_header("Pick a list status", InlineKeyboardMarkup(rows))
        if not await _open_card_picker(cq, picker):
            # `<prefix>_<status>_<tail>` parses like the status buttons it leads to.
            await _redraw_card_with_buttons(cq, f"{prefix}_X_{tail}", InlineKeyboardMarkup(rows))
    else:
        await edit_markup_safe(cq, InlineKeyboardMarkup(rows))
    await cq.answer()


@on_button(r"^browse_(.*)")
async def browse_btn(_client: Client, cq: CallbackQuery):
    """Switch `/browse` view between Trending, Popular, and Upcoming."""
    parts = callback_text(cq).split("_")
    selected_tab = parts[1].strip("• ").lower()
    user_str = parts[-1]
    if selected_tab not in _BROWSE_TABS:
        await cq.answer()
        return

    # Skip redundant GraphQL fetch when clicking the already-active tab.
    existing_markup = cq.message.reply_markup if cq.message else None
    if existing_markup and existing_markup.inline_keyboard:
        active_label = selected_tab.capitalize()
        if any(
            btn.text == active_label and btn.style == ButtonStyle.PRIMARY
            for btn in _iter_buttons(existing_markup)
        ):
            await cq.answer()
            return

    chat_id = callback_chat_id(cq)
    reply_text = await _call_browse(selected_tab, chat_id)
    await rich.edit_rich(
        cq,
        rich.listing_to_rich(_browse_icon(selected_tab) + reply_text),
        reply_text,
        reply_markup=_build_browse_buttons(selected_tab, user_str),
        disable_preview=True,
    )
    await cq.answer()


def _list_cb_query_page(parts: list[str]) -> tuple[str | None, int | None]:
    """Search-list key and page in list-status callback parts (user id already popped)."""
    if len(parts) == 6:
        return parts[4], int(parts[5])
    if len(parts) == 7:
        return parts[5], int(parts[6])
    return None, None


async def _redraw_card_with_buttons(cq: CallbackQuery, data: str, buttons: InlineKeyboardMarkup) -> None:
    """Redraw a rich card with other buttons (its buttons live inside the message)."""
    parts = data.split("_")
    media_type, media_id = parts[2], int(parts[3])
    display_user_id = int(parts.pop())
    query_key, page_num = _list_cb_query_page(parts)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    result = await _fetch_media_result(
        media_type, media_id, query_key, page_num, auth_user_id, display_user_id
    )
    await _refresh_media_message(
        cq, media_type, result, query_key, page_num, display_user_id, buttons=buttons
    )


@on_button(r"^(lsas|lsus|dlt)_(.*)")
async def update_anilist_btn(_client: Client, cq: CallbackQuery):
    """Persist AniList media list status addition, update, or deletion."""
    parts = callback_text(cq).split("_")
    request_kind = parts[0]
    status_name = _LIST_STATUS_BY_CODE.get(parts[1], parts[1])
    media_type = parts[2]

    if len(parts) in (7, 8):
        key_idx = 4 if len(parts) == 7 else 5
        if await _ensure_cached_query(media_type, parts[key_idx]) is None:
            await cq.answer(_QUERY_EXPIRED, show_alert=True)
            return

    media_id = int(parts[3])
    display_user_id = int(parts.pop())
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    entry_id = None if request_kind == "lsas" else int(parts[4])
    query_key, page_num = _list_cb_query_page(parts)

    outcome = await update_anilist(
        id_=media_id,
        req=request_kind,
        status=status_name,
        user=auth_user_id,
        eid=entry_id,
    )
    if outcome != "ok":
        await cq.answer(
            "Something unexpected happened and operation failed successfully",
            show_alert=True,
        )
        return
    await cq.answer("Updated", show_alert=True)

    result = await _fetch_media_result(
        media_type, media_id, query_key, page_num, auth_user_id, display_user_id
    )
    await _refresh_media_message(
        cq, media_type, result, query_key, page_num, display_user_id
    )


_INFO_HEADINGS = {"desc": "Description", "ls": "Series List", "char": "Characters List"}
_INFO_EMPTY_NOTICES = {
    "desc": "No description available!!!",
    "ls": "No related series available!!!",
    "char": "No characters available!!!",
}


def _parse_info_callback(data: str) -> dict[str, Any]:
    """Split desc_/ls_/char_ callback data (built by helper.get_btns) into named fields.

    Layouts ("[...]" only when the card was opened from a paginated search list):
        desc_<id>_<ANI|CHAR>[_<query>_<page>]_<auth>_<user>
        ls_<id>_ANI[_<query>_<page>]_<auth>_<user>
        char_<id>_ANI[_<query>_<page>]_<auth>_<charPage>_<user>
    Query keys are hex, so "_" never appears inside a field.
    """
    parts = data.split("_")
    action, media_id, category = parts[0], parts[1], parts[2]
    middle = parts[3:-1]
    char_page = int(middle.pop()) if action == "char" else 0
    list_query: str | None
    list_page: str | None
    if len(middle) == 3:
        list_query, list_page, auth_flag = middle
    else:
        list_query = list_page = None
        auth_flag = middle[0]
    return {
        "action": action,
        "media_id": media_id,
        "category": category,
        "list_query": list_query,
        "list_page": list_page,
        "auth_flag": auth_flag,
        "char_page": char_page,
        "user_id": parts[-1],
    }


def _info_request_error(cq: CallbackQuery, action: str, category: str) -> str | None:
    """Return an alert for an extra-info request this handler can't serve, else None."""
    if category == "ANI":
        if cq.message is None or cq.message.chat is None:
            return "Open these details from the original anime message."
        return None
    if category == "CHAR" and action == "desc":
        return None
    return "Invalid detail request."


def _trim_outside_spoiler(text: str, limit: int) -> str:
    """`text[:limit]`, cut before a `||spoiler||` the limit would split open."""
    cut = text[:limit]
    if cut.count("||") % 2:
        cut = cut[: cut.rfind("||")]
    return cut


def _fit_info_text(
    result_text: str, category: str, media_id: str, action: str, *, rich_card: bool = False
) -> tuple[str, list[list[InlineKeyboardButton]]]:
    """Hide spoilers and trim to caption size, adding the matching "open in PM" button.

    A rich card has room for the whole text and tap-to-reveal spoilers, so it only
    trims past 3500 characters.
    """
    buttons: list[list[InlineKeyboardButton]] = []
    if rich_card:
        result_text = re.sub(r"~!(.*?)!~", r"||\1||", result_text, flags=re.DOTALL)
        if len(result_text) > 3500:
            result_text = _trim_outside_spoiler(result_text, 3400) + "..."
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=_MORE_INFO,
                        url=f"https://t.me/{_bot_username()}/?start=des_{category}_{media_id}_{action}",
                    )
                ]
            )
        return result_text, buttons
    has_spoiler = False
    bot_username = _bot_username()
    if "~!" in result_text and "!~" in result_text:
        # AniList marks spoilers as ~!text!~; hide them here and offer the full text in PM.
        result_text = re.sub(r"~!.*?!~", "[Spoiler]", result_text, flags=re.DOTALL)
        has_spoiler = True
        buttons.append(
            [
                InlineKeyboardButton(
                    text="View spoiler",
                    url=f"https://t.me/{bot_username}/?start=des_{category}_{media_id}_desc",
                )
            ]
        )
    # Media captions are capped at 1024 characters; 940 leaves room for heading, footer and hint.
    if len(result_text) > 1000:
        result_text = result_text[:940] + "..."
        if not has_spoiler:
            result_text += "\n\nFor more info click below given button"
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=_MORE_INFO,
                        url=f"https://t.me/{bot_username}/?start=des_{category}_{media_id}_{action}",
                    )
                ]
            )
    return result_text, buttons


def _char_page_nav(
    page_info: dict, cb: dict[str, Any], list_context: str
) -> tuple[list[InlineKeyboardButton], str]:
    """Build Prev/Next buttons for the cast list and its "Total Characters" footer."""
    char_page, last_page = cb["char_page"], int(page_info.get("lastPage") or 1)
    pages_row: list[InlineKeyboardButton] = []
    if last_page > 1:
        page_cb_prefix = (
            f"{cb['action']}_{cb['media_id']}_{cb['category']}{list_context}_{cb['auth_flag']}"
        )
        pages_row = page_nav_row(
            char_page,
            char_page < last_page,
            f"{page_cb_prefix}_{char_page - 1}_{cb['user_id']}",
            f"{page_cb_prefix}_{char_page + 1}_{cb['user_id']}",
            f"{page_cb_prefix}_1_{cb['user_id']}",
            f"{page_cb_prefix}_{last_page}_{cb['user_id']}",
        )
    return pages_row, f"\n\nTotal Characters: {page_info['total']}"


def _info_back_callback(cb: dict[str, Any], list_context: str) -> str:
    """Back returns to the media card, or to the search list it was opened from."""
    if cb["list_query"] is None:
        return f"btn_{cb['media_id']}_{cb['auth_flag']}_{cb['user_id']}"
    list_media = "ANIME" if cb["category"] == "ANI" else "CHARACTER"
    return f"page_{list_media}{list_context}_{cb['auth_flag']}_{cb['user_id']}"


@on_button(r"^(desc|ls|char)_(.*)")
async def additional_info_btn(_client: Client, cq: CallbackQuery):
    """Display Description, Related Series list, or paginated Characters list."""
    cb = _parse_info_callback(callback_text(cq))
    action, media_id, category = cb["action"], cb["media_id"], cb["category"]
    error = _info_request_error(cq, action, category)
    if error:
        await cq.answer(error, show_alert=True)
        return
    # Re-appended to every Prev/Next/Back button so the search list survives the round trip.
    list_context = (
        f"_{cb['list_query']}_{cb['list_page']}" if cb["list_query"] is not None else ""
    )
    if cb["list_query"] is not None:
        await _ensure_cached_query("ANIME" if category == "ANI" else "CHARACTER", cb["list_query"])

    sfw = category == "ANI" and await is_sfw_chat(cq.message.chat.id)
    info_data = await get_additional_info(media_id, category, action, page=cb["char_page"], sfw=sfw)
    if info_data is None:
        await cq.answer("These details are unavailable with the group's 18+ filter on.", show_alert=True)
        return
    photo_url, result_text = info_data[0], info_data[1]
    if not result_text:
        await cq.answer(_INFO_EMPTY_NOTICES.get(action, _INFO_EMPTY_NOTICES["char"]), show_alert=True)
        return

    result_text, buttons = _fit_info_text(
        result_text, category, media_id, action, rich_card=rich.is_rich(cq.message)
    )
    footer = ""
    if action == "char":
        nav_row, footer = _char_page_nav(info_data[2], cb, list_context)
        if nav_row:
            buttons.append(nav_row)

    caption = f"<b>{_INFO_HEADINGS.get(action, _INFO_HEADINGS['char'])}</b>:\n\n{result_text}{footer}"
    buttons.append([InlineKeyboardButton(text="Back", callback_data=_info_back_callback(cb, list_context))])
    await _edit_media_safe(
        cq, photo_url, caption, reply_markup=InlineKeyboardMarkup(buttons), with_extras=False
    )
    await cq.answer()


@on_button(r"^lsc_(.*)")
async def featured_in_btn(_client: Client, cq: CallbackQuery):
    """Show Anime (or Manga fallback) appearances for a Character."""
    _, media_id, query_key, page_num, auth_str, user_id = callback_text(cq).split("_")
    await _ensure_cached_query("CHARACTER", query_key)

    result = await get_featured_in_lists(int(media_id), "ANI")
    can_switch_to_manga = True
    if result[0] is False:
        result = await get_featured_in_lists(int(media_id), "MAN")
        can_switch_to_manga = False
        if result[0] is False:
            await cq.answer("No Data Available!!!", show_alert=True)
            return

    (caption, total), photo_url = result
    active_mode = "lsca" if can_switch_to_manga else "lscm"
    buttons: list[list[InlineKeyboardButton]] = []
    if total > 15:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="Next",
                    callback_data=(
                        f"{active_mode}_{media_id}_1_{query_key}_{page_num}_{auth_str}_{user_id}"
                    ),
                )
            ]
        )
    if can_switch_to_manga:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="Manga",
                    callback_data=(
                        f"lscm_{media_id}_0_{query_key}_{page_num}_{auth_str}_{user_id}"
                    ),
                )
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton(
                text="Back",
                callback_data=f"page_CHARACTER_{query_key}_{page_num}_{auth_str}_{user_id}",
            )
        ]
    )
    await _edit_media_safe(
        cq, photo_url, caption, reply_markup=InlineKeyboardMarkup(buttons), with_extras=False
    )
    await cq.answer()


@on_button(r"^lsc(a|m)_(.*)")
async def featured_in_switch_btn(
    _client: Client, cq: CallbackQuery
):
    """Paginate or switch between Anime and Manga appearances for a Character."""
    mode, media_id, req_page_str, query_key, page_num, auth_str, user_id = (
        callback_text(cq).split("_")
    )
    await _ensure_cached_query("CHARACTER", query_key)
    req_page = int(req_page_str)

    result = await get_featured_in_lists(
        int(media_id), "MAN" if mode == "lscm" else "ANI", page=req_page
    )
    if result[0] is False:
        await cq.answer("No Data Available!!!", show_alert=True)
        return

    (caption, total), photo_url = result
    total_pages, remainder = divmod(total, 15)
    if remainder != 0:
        total_pages += 1

    buttons: list[list[InlineKeyboardButton]] = []
    if total > 15:
        prev_cb = (
            f"{mode}_{media_id}_{req_page - 1}_{query_key}_{page_num}_{auth_str}_{user_id}"
        )
        next_cb = (
            f"{mode}_{media_id}_{req_page + 1}_{query_key}_{page_num}_{auth_str}_{user_id}"
        )
        nav_row: list[InlineKeyboardButton] = []
        if req_page > 0:
            nav_row.append(InlineKeyboardButton(text="Back", callback_data=prev_cb))
        if req_page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text="Next", callback_data=next_cb))
        if nav_row:
            buttons.append(nav_row)

    switch_mode = "lsca" if mode == "lscm" else "lscm"
    switch_label = "Anime" if mode == "lscm" else "Manga"
    buttons.append(
        [
            InlineKeyboardButton(
                text=switch_label,
                callback_data=(
                    f"{switch_mode}_{media_id}_0_{query_key}_{page_num}_{auth_str}_{user_id}"
                ),
            )
        ]
    )
    buttons.append(
        [
            InlineKeyboardButton(
                text="Back",
                callback_data=f"page_CHARACTER_{query_key}_{page_num}_{auth_str}_{user_id}",
            )
        ]
    )
    await _edit_media_safe(
        cq, photo_url, caption, reply_markup=InlineKeyboardMarkup(buttons), with_extras=False
    )
    await cq.answer()


# Headlines menu rows: callback action, button label, and the collection whose
# {_id: chat_id} entry means the feed is on for that group.
_HEADLINE_FEEDS = (
    ("lchd", "LiveChart", HEADLINES_GROUPS),
    ("malhd", "MyAnimeList", MAL_HEADLINES_GROUPS),
    ("cr", "Crunchyroll", CRUNCHY_GROUPS),
)


@anibot.on_callback_query(filters.regex(pattern=r"^headlines_(.*)"))
async def headlines_btn(client: Client, cq: CallbackQuery):
    """Toggle the LiveChart, MyAnimeList and Crunchyroll news feeds for a group."""
    _, action, chat_id_str = callback_text(cq).split("_")
    chat_id = int(chat_id_str)
    if not await _require_callback_admin(client, cq, chat_id):
        return

    rows: list[list[InlineKeyboardButton]] = []
    for feed_action, label, collection in _HEADLINE_FEEDS:
        enabled = bool(await collection.find_one({"_id": chat_id}))
        if action == feed_action:
            if enabled:
                await collection.find_one_and_delete({"_id": chat_id})
            else:
                await collection.insert_one({"_id": chat_id})
            enabled = not enabled
        rows.append([_switch_button(label, enabled, f"headlines_{feed_action}_{chat_id}")])
    rows.append([InlineKeyboardButton(text="Back", callback_data=f"settogl_call_{chat_id}")])
    await _show_settings_page(cq, _HEADLINES_RICH, headlines_text, InlineKeyboardMarkup(rows))
    await cq.answer()


# ---------------------------------------------------------------------------
# Archive & Staff Commands
# ---------------------------------------------------------------------------


_ARCHIVE_MAX_PAGE = 5


def _archive_buttons(
    season_name: str, year: int, page: int, page_info: dict | None, user_id: int
) -> InlineKeyboardMarkup:
    has_next = bool((page_info or {}).get("hasNextPage")) and page < _ARCHIVE_MAX_PAGE
    last_page = min(last_page_of(page_info) or _ARCHIVE_MAX_PAGE, _ARCHIVE_MAX_PAGE)
    pages_row = page_nav_row(
        page,
        has_next,
        f"arch_{season_name}_{year}_{page - 1}_{user_id}",
        f"arch_{season_name}_{year}_{page + 1}_{user_id}",
        f"arch_{season_name}_{year}_1_{user_id}",
        f"arch_{season_name}_{year}_{last_page}_{user_id}",
    )
    seasons_row = [
        tab_button(item.title(), item == season_name, f"arch_{item}_{year}_1_{user_id}")
        for item in _SEASONS
    ]
    years_row = [
        InlineKeyboardButton(
            f"« {year - 1}",
            callback_data=f"arch_{season_name}_{year - 1}_1_{user_id}",
        ),
        InlineKeyboardButton(
            f"{year + 1} »",
            callback_data=f"arch_{season_name}_{year + 1}_1_{user_id}",
        ),
    ]
    rows: list[list[InlineKeyboardButton]] = []
    if pages_row:
        rows.append(pages_row)
    rows.append(seasons_row)
    rows.append(years_row)
    return InlineKeyboardMarkup(rows)


_ARCHIVE_LINE_RE = re.compile(
    r"^(?P<num>\d+)\. \[(?P<title>.+)\]\((?P<url>\S+)\) — `(?P<fmt>.+?)` \| `(?P<eps>.+?) eps` \| ⭐ `(?P<score>.+?)`$"
)


def _archive_rich_html(archive_text: str) -> str | None:
    """The archive page as a table: #, Title, Format, Eps, Score (None if a line won't parse)."""
    lines = [line for line in archive_text.split("\n") if line.strip()]
    header = re.fullmatch(r"\*\*(?P<title>.+?)\*\* \((?P<info>.+)\)", lines[0].strip()) if lines else None
    if not header:
        return None
    rows = []
    for line in lines[1:]:
        match = _ARCHIVE_LINE_RE.match(line.strip())
        if not match:
            return None
        rows.append(
            (
                rich.esc(match["num"]),
                rich.link(match["url"], rich.esc(match["title"])),
                rich.esc(match["fmt"]),
                rich.esc(match["eps"]),
                rich.esc(match["score"]),
            )
        )
    return rich.join(
        rich.heading("🗂 " + rich.esc(header["title"]), 3),
        rich.table(
            rows,
            header=("#", "Title", "Format", "Eps", "Score"),
            align=("right", None, "center", "right", "right"),
        ),
        rich.footer(rich.esc(header["info"])),
    )


async def _send_archive(target: Message | CallbackQuery, archive_text: str, buttons) -> None:
    """Show an archive page as a rich table, or as the plain list if that isn't possible."""
    archive_html = _archive_rich_html(archive_text) or ""
    if isinstance(target, CallbackQuery):
        await rich.edit_rich(target, archive_html, archive_text, reply_markup=buttons, disable_preview=True)
    else:
        await rich.reply_rich(target, archive_html, archive_text, reply_markup=buttons, disable_preview=True)


@on_command("archive")
async def archive_cmd(_client: Client, message: Message):
    """Browse seasonal anime archive by season and year."""
    chat_id = chat_id_of(message)
    user_id = extract_user_id(message)
    tokens = (message.text or message.caption or "").split()[1:]
    season_arg, year_arg = get_current_season()
    for token in tokens:
        upper_token = token.upper()
        if upper_token in _SEASONS:
            season_arg = upper_token
        elif token.isdigit() and 1940 <= int(token) <= 2100:
            year_arg = int(token)

    is_sfw = await is_sfw_chat(chat_id)
    archive_text, page_info = await get_archive(
        season_arg, year_arg, page=1, sfw=is_sfw
    )
    if not archive_text:
        await message.reply_text(
            f"No anime found for {season_arg.title()} {year_arg}."
        )
        return
    buttons = _archive_buttons(
        season_arg,
        year_arg,
        1,
        page_info,
        user_id,
    )
    await _send_archive(message, archive_text, buttons)


@on_button(r"^arch_(.*)")
async def archive_cb(_client: Client, cq: CallbackQuery):
    """Paginate or switch seasons within `/archive` results."""
    _, season_name, year_str, page_str, user_str = callback_text(cq).split("_")
    chat_id = callback_chat_id(cq)
    year_val = int(year_str)
    page_val = int(page_str)
    is_sfw = await is_sfw_chat(chat_id)

    archive_text, page_info = await get_archive(
        season_name, year_val, page=page_val, sfw=is_sfw
    )
    if not archive_text:
        await cq.answer("No results for that season/page.", show_alert=True)
        return
    buttons = _archive_buttons(
        season_name,
        year_val,
        page_val,
        page_info,
        int(user_str),
    )
    await _send_archive(cq, archive_text, buttons)
    await cq.answer()


def _staff_buttons(
    query_key: str,
    active_view: str,
    page: int,
    page_info: dict | None,
    site_url: str | None,
    user_id: int,
    fav: tuple[int, bool] | None = None,
) -> InlineKeyboardMarkup:
    """Tabs, links, then pages for a /staff card; `fav` is (staff id, is favourite) when linked."""
    tab_specs = (
        ("info", "Info"),
        ("media", "Media"),
        ("char", "Characters"),
    )
    tabs_row = [
        tab_button(label, view_key == active_view, f"stf_{view_key}_{query_key}_{page}_{user_id}")
        for view_key, label in tab_specs
    ]
    rows = [tabs_row]
    links_row: list[InlineKeyboardButton] = []
    if fav is not None:
        staff_id, is_fav = fav
        links_row.append(
            InlineKeyboardButton(
                "Remove from Favs" if is_fav else "Add to Favs",
                callback_data=f"fav_STAFF_{staff_id}_{query_key}_{page}_{user_id}",
            )
        )
    if site_url:
        links_row.append(InlineKeyboardButton(_MORE_INFO, url=site_url))
    if links_row:
        rows.append(links_row)
    pages_row = page_nav_row(
        page,
        bool((page_info or {}).get("hasNextPage")) and page < MAX_LIST_PAGE,
        f"stf_info_{query_key}_{page - 1}_{user_id}",
        f"stf_info_{query_key}_{page + 1}_{user_id}",
        f"stf_info_{query_key}_1_{user_id}",
        last_page_cb(page_info, lambda n: f"stf_info_{query_key}_{n}_{user_id}", MAX_LIST_PAGE),
    )
    if pages_row:
        rows.append(pages_row)
    return InlineKeyboardMarkup(rows)


async def _staff_lookup(search_query: str, page: int, display_user_id: int):
    """Fetch a /staff page as the requester (when linked) and build its buttons."""
    auth_user_id = await _resolve_auth_user(display_user_id)
    is_authorized = await _is_user_authorized(auth_user_id)
    staff_data = await get_staff(
        search_query, page=page, auth=is_authorized, user=auth_user_id
    )
    if staff_data is None and is_authorized:
        # A revoked or expired token fails the whole request; staff info is public.
        return await get_staff(search_query, page=page), False
    return staff_data, is_authorized


@on_command("staff")
async def staff_cmd(_client: Client, message: Message):
    """Lookup anime/manga staff and voice actors via AniList."""
    user_id, _ = await resolve_users(message)
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await message.reply_text(
            "Please provide a staff/VA name or AniList ID.\n"
            "Example: `/staff Kenjiro Tsuda`"
        )
        return

    search_query = parts[1].strip()
    staff_data, is_authorized = await _staff_lookup(search_query, 1, user_id)
    if not staff_data:
        await message.reply_text("No staff member found for that query.")
        return

    query_key = await _store_query("STAFF", search_query)
    buttons = _staff_buttons(
        query_key,
        "info",
        1,
        staff_data.get("page_info"),
        staff_data.get("siteUrl"),
        user_id,
        fav=(staff_data["id"], staff_data["is_fav"]) if is_authorized else None,
    )
    if staff_data.get("image") or rich.RICH_ENABLED:
        await _reply_photo_safe(
            message, staff_data.get("image"), staff_data["caption"][:4096], reply_markup=buttons
        )
    else:
        await message.reply_text(
            staff_data["caption"][:4096],
            reply_markup=buttons,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


@on_button(r"^stf_(.*)")
async def staff_cb(_client: Client, cq: CallbackQuery):
    """Switch tabs (Info / Media / Characters) or paginate `/staff` results."""
    _, view_name, query_key, page_str, user_str = callback_text(cq).split("_")
    if await _show_staff_view(cq, query_key, view_name, int(page_str), int(user_str)):
        await cq.answer()


async def _show_staff_view(
    cq: CallbackQuery, query_key: str, view_name: str, page_val: int, user_id: int
) -> bool:
    """Redraw a /staff message on one tab and page; False after answering an error."""
    search_query = await _ensure_cached_query("STAFF", query_key)
    if not search_query:
        await cq.answer("Query expired, please search again.", show_alert=True)
        return False

    staff_data, is_authorized = await _staff_lookup(search_query, page_val, user_id)
    if not staff_data:
        await cq.answer("No data found.", show_alert=True)
        return False

    if view_name == "media":
        view_text = staff_data["media_text"]
    elif view_name == "char":
        view_text = staff_data["char_text"]
    else:
        view_text = staff_data["caption"]
    buttons = _staff_buttons(
        query_key,
        view_name,
        page_val,
        staff_data.get("page_info"),
        staff_data.get("siteUrl"),
        user_id,
        fav=(staff_data["id"], staff_data["is_fav"]) if is_authorized else None,
    )
    view_parse_mode = ParseMode.HTML if view_name in ("media", "char") else None
    if rich.is_rich(cq.message):
        await _edit_media_safe(
            cq,
            staff_data.get("image"),
            view_text[:4096],
            reply_markup=buttons,
            parse_mode=view_parse_mode,
        )
    elif cq.message and cq.message.photo:
        if staff_data.get("image"):
            await _edit_media_safe(
                cq,
                staff_data["image"],
                view_text[:1024],
                reply_markup=buttons,
                parse_mode=view_parse_mode,
            )
        else:
            await edit_caption_safe(cq, view_text[:1024], reply_markup=buttons)
    else:
        await edit_text_safe(
            cq,
            view_text[:4096],
            reply_markup=buttons,
            disable_web_page_preview=True,
            parse_mode=view_parse_mode,
        )
    return True


# ---------------------------------------------------------------------------
# Progress Update Command & Callbacks
# ---------------------------------------------------------------------------


def _format_progress_text(progress_info: dict) -> str:
    unit = "Episodes" if progress_info["type"] == "ANIME" else "Chapters"
    total_str = (
        str(progress_info["total"]) if progress_info["total"] is not None else "?"
    )
    aired = progress_info.get("aired")
    aired_str = f" ({aired} aired)" if progress_info["total"] is None and aired is not None else ""
    status_str = progress_info.get("status") or "CURRENT"
    return (
        f"**{progress_info['title']}**\n"
        f"**{unit}:** `{progress_info['progress']} / {total_str}`{aired_str}\n"
        f"**Status:** `{status_str}`"
    )


_PROGRESS_LINE_RE = re.compile(
    r"^(?:Episodes|Chapters):\s*\d+\s*/\s*(\d+|\?)(?:\s*\((\d+) aired\))?", re.MULTILINE
)


def _pending_progress_view(existing_text: str, pending: int) -> tuple[str, int | None] | None:
    """Rebuild a progress panel from its own text with a new pending value.

    Returns (markdown text, limit for the +/- buttons), or None if the text isn't a panel.
    """
    lines = existing_text.split("\n")
    match = _PROGRESS_LINE_RE.search(existing_text)
    if len(lines) < 3 or not match:
        return None
    status_match = re.search(r"^Status:\s*(\S+)", existing_text, re.MULTILINE)
    info = {
        "title": lines[0],
        "type": "ANIME" if existing_text[match.start():].startswith("Episodes") else "MANGA",
        "total": int(match.group(1)) if match.group(1).isdigit() else None,
        "aired": int(match.group(2)) if match.group(2) else None,
        "progress": pending,
        "status": status_match.group(1) if status_match else None,
    }
    return _format_progress_text(info), progress_limit(info)


# Pickers (progress, score, list status) opened inside a rich card: the card's own
# buttons are swapped for the picker's and put back on close, with no AniList fetch.
_CARD_PICKERS: BoundedDict = BoundedDict(maxsize=500)


def _picker_key(cq: CallbackQuery) -> tuple[int, int] | None:
    return (chat_id_of(cq.message), cq.message.id) if cq.message else None


def _with_header(label: str, markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """The picker's keyboard under a label row (a disabled button)."""
    header = [InlineKeyboardButton(label, disabled=DisabledButton())]
    return InlineKeyboardMarkup([header, *markup.inline_keyboard])


_PICKER_LOCKS: BoundedDict = BoundedDict(maxsize=500)


def _picker_lock(key: tuple[int, int]) -> asyncio.Lock:
    lock = _PICKER_LOCKS.get(key)
    if lock is None:
        lock = _PICKER_LOCKS[key] = asyncio.Lock()
    return lock


def _picker_cache_key(key: tuple[int, int]) -> str:
    return f"cardpicker:{key[0]}:{key[1]}"


async def _card_picker_state(cq: CallbackQuery) -> dict | None:
    """The open picker on this card (its own buttons, progress info), if any.

    Kept in memory and in the query cache, so a picker survives a bot restart.
    """
    key = _picker_key(cq)
    if key is None:
        return None
    state = _CARD_PICKERS.get(key)
    if state is None:
        stored = await cache_get(_picker_cache_key(key))
        rows = rich.rows_from_bytes(stored.get("rows") or []) if isinstance(stored, dict) else None
        if rows is None:
            return None
        state = _CARD_PICKERS[key] = {"rows": rows, "info": stored.get("info")}
    return state


async def _open_card_picker(
    cq: CallbackQuery, markup: InlineKeyboardMarkup, info: dict | None = None
) -> bool:
    """Show `markup` in place of the card's buttons; False if the card can't do that."""
    key = _picker_key(cq)
    if key is None or not rich.is_rich(cq.message):
        return False
    # One open at a time per card, so a second picker never saves the first one's
    # buttons as the card's own.
    async with _picker_lock(key):
        state = await _card_picker_state(cq)
        old_rows = await rich.swap_buttons(cq, markup)
        if old_rows is None:
            return False
        if state is None:  # keep the card's own buttons from the first open
            state = _CARD_PICKERS[key] = {"rows": old_rows}
        if info is not None:
            state["info"] = info
        await cache_set(
            _picker_cache_key(key),
            {"rows": rich.rows_to_bytes(state["rows"]), "info": state.get("info")},
        )
    return True


async def _restore_card_picker(cq: CallbackQuery) -> bool | None:
    """Put the card's own buttons back: True if done, False if the restore failed (the
    picker stays, so Close can be tapped again), None if no picker is open on it."""
    key = _picker_key(cq)
    if key is None:
        return None
    async with _picker_lock(key):
        state = await _card_picker_state(cq)
        if not state:
            return None
        # Forget the picker only once the card's buttons are back, so a failed
        # restore can be retried.
        if await rich.swap_buttons(cq, raw_rows=state["rows"]) is None:
            return False
        await _forget_card_picker(key)
    return True


async def _close_card_picker(cq: CallbackQuery) -> bool:
    """Put the card's own buttons back; False if no picker is open or the restore failed."""
    return await _restore_card_picker(cq) is True


async def _forget_card_picker(key: tuple[int, int]) -> None:
    _CARD_PICKERS.pop(key, None)
    await cache_set(_picker_cache_key(key), None)


def _progress_label(info: dict, pending: int) -> str:
    unit = "Episodes" if info.get("type") == "ANIME" else "Chapters"
    total = info.get("total")
    label = f"{unit}: {pending} / {total if total is not None else '?'}"
    if total is None and info.get("aired") is not None:
        label += f" ({info['aired']} aired)"
    return label


def _progress_picker(info: dict, pending: int, media_type: str, media_id: int, user: int):
    limit = progress_limit(info)
    if limit is not None:
        pending = min(pending, limit)
    buttons = get_progress_buttons(media_type, media_id, pending, limit, user)
    return _with_header(_progress_label(info, pending), buttons), pending


@on_command("progress")
async def progress_cmd(_client: Client, message: Message):
    """Update episodes watched or chapters read: `/progress <anime|manga> <ID> <num>`."""
    display_user_id, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await message.reply_text("Authorize your AniList account first with /auth.")
        return

    tokens = (message.text or message.caption or "").split()
    if len(tokens) != 4 or not _is_media_ref(tokens) or not tokens[3].lstrip("-").isdigit():
        await message.reply_text(
            "Usage: `/progress <anime|manga> <AniList ID> <number>`\n"
            "Example: `/progress anime 154587 5`"
        )
        return

    media_type = tokens[1].upper()
    media_id = int(tokens[2])
    target_progress = int(tokens[3])
    progress_info = await update_media_progress(
        media_id, media_type, target_progress, auth_user_id
    )
    if not progress_info:
        await message.reply_text(
            "Failed to update progress. Check the ID and try again."
        )
        return

    buttons = get_progress_buttons(
        media_type,
        media_id,
        progress_info["progress"],
        progress_limit(progress_info),
        display_user_id,
    )
    await message.reply_text(
        _format_progress_text(progress_info), reply_markup=buttons
    )


@on_button(r"^progmenu_(.*)")
async def progress_menu_cb(client: Client, cq: CallbackQuery):
    """Open interactive +/- progress panel from an Anime or Manga card."""
    _, media_type, media_id_str, user_str = callback_text(cq).split("_")
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    media_id = int(media_id_str)

    progress_info = await get_media_progress(media_id, media_type, auth_user_id)
    if not progress_info:
        await cq.answer(_PROGRESS_LOAD_FAILED, show_alert=True)
        return

    info = {**progress_info, "type": media_type}
    picker, _ = _progress_picker(info, progress_info["progress"], media_type, media_id, display_user_id)
    if await _open_card_picker(cq, picker, info):
        await cq.answer()
        return
    buttons = get_progress_buttons(
        media_type,
        media_id,
        progress_info["progress"],
        progress_limit(progress_info),
        display_user_id,
    )
    if not cq.message:
        try:
            await client.send_message(
                cq.from_user.id,
                _format_progress_text(progress_info),
                reply_markup=buttons,
            )
            await cq.answer("Sent progress panel to your PM.", show_alert=True)
        except RPCError:
            await cq.answer("Start me in PM to use Progress.", show_alert=True)
        return
    await cq.message.reply_text(
        _format_progress_text(progress_info), reply_markup=buttons
    )
    await cq.answer()


async def _step_card_progress(
    cq: CallbackQuery, media_type: str, media_id: int, pending: int, display_user_id: int
) -> bool:
    """Move the in-card progress picker to `pending` (AniList is read only if the picker's
    info was lost). False if the card can't show the picker."""
    state = await _card_picker_state(cq)
    info = (state or {}).get("info")
    if not info:
        auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
        progress_info = await get_media_progress(media_id, media_type, auth_user_id)
        if not progress_info:
            await cq.answer(_PROGRESS_LOAD_FAILED, show_alert=True)
            return True
        info = {**progress_info, "type": media_type}
    picker, pending = _progress_picker(info, pending, media_type, media_id, display_user_id)
    if not await _open_card_picker(cq, picker, info):
        return False
    await cq.answer(f"Pending: {pending}")
    return True


async def _fetch_card_by_id(
    media_type: str, media_id: int, auth_user_id: int, search_card: bool
) -> tuple[str, str, list] | None:
    """(banner, caption, meta) of one anime/manga card fetched fresh by ID, or None."""
    if media_type == "ANIME" and not search_card:
        result = await get_anime({"id": media_id}, auth=True, user=auth_user_id)
        return (result[0], result[1], result[2]) if len(result) > 2 else None
    fetch = get_anilist if media_type == "ANIME" else get_manga
    result = await fetch("", 1, auth=True, user=auth_user_id, media_id=media_id)
    return (result[0], result[1][0], result[2]) if len(result) > 2 else None


def _iter_buttons(markup: Any):
    """Every button of an inline keyboard `markup`, row by row."""
    for row in markup.inline_keyboard:
        yield from row


def _card_list_key(markup: InlineKeyboardMarkup) -> tuple[str | None, int | None]:
    """The search key and page a card's buttons carry (from its `fav_` button)."""
    for button in _iter_buttons(markup):
        parts = (button.callback_data or "").split("_")
        if parts[0] == "fav" and len(parts) >= 6 and parts[-2].isdigit():
            return "_".join(parts[3:-2]), int(parts[-2])
    return None, None


def _with_fresh_auth_row(
    markup: InlineKeyboardMarkup, media_type: str, user: int, meta: list
) -> InlineKeyboardMarkup:
    """`markup` with its Favs/List/Progress row rebuilt from the card's fresh list entry."""
    list_query, list_page = _card_list_key(markup)
    fresh = get_auth_btns(media_type, user, meta, list_query=list_query, list_page=list_page)
    rows = [
        fresh
        if any(isinstance(b.callback_data, str) and b.callback_data.startswith("fav_") for b in row)
        else row
        for row in markup.inline_keyboard
    ]
    return InlineKeyboardMarkup(rows)


async def _redraw_saved_card(
    cq: CallbackQuery, media_type: str, media_id: int, display_user_id: int
) -> bool:
    """After Save in an in-card picker: refetch the card once, so its User Data line and
    list buttons show the new value, and redraw it with its own buttons back. False if
    it can't."""
    state = await _card_picker_state(cq)
    markup = rich.raw_rows_to_markup(state["rows"]) if state else None
    if markup is None or media_type not in ("ANIME", "MANGA") or not cq.message:
        return False
    # A card opened from search results has a compact title line (and `page_` buttons).
    search_card = any((button.callback_data or "").startswith("page_") for button in _iter_buttons(markup))
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    card = await _fetch_card_by_id(media_type, media_id, auth_user_id, search_card)
    if card is None:
        return False
    banner, caption, meta = card
    if str(meta[-1]) == "True" and await is_sfw_chat(cq.message.chat.id):
        # Filter NSFW was turned on while the picker was open.
        await _edit_media_safe(
            cq, secrets.choice(no_pic), _NSFW_MEDIA
        )
        return True
    markup = _with_fresh_auth_row(markup, media_type, display_user_id, meta)
    # Redrawing clears the picker state too (see `_edit_media_safe`).
    await _edit_media_safe(cq, banner, caption, reply_markup=markup)
    return True


async def _close_progress_picker(cq: CallbackQuery, done_text: str) -> None:
    """Close the picker: swap a card's own buttons back, else delete the picker message
    (or, for an inline message, replace its text with `done_text`).

    A rich message is a card, never a picker of its own, so it is never deleted: if its
    own buttons can't be restored (picker state expired), only the picker is removed.
    """
    restored = await _restore_card_picker(cq)
    if restored is not None:
        # Done, or the restore failed: then the picker (and its Close) stays, so the
        # user can tap Close again rather than losing the card's buttons.
        return
    if rich.is_rich(cq.message):
        key = _picker_key(cq)
        async with _picker_lock(key) if key is not None else contextlib.nullcontext():
            if await rich.swap_buttons(cq) is None:
                await edit_markup_safe(cq, None)
        return
    if cq.message:
        with contextlib.suppress(RPCError):
            await cq.message.delete()
    else:
        await edit_text_safe(cq, done_text)


@on_button(r"^prog(apply|close)?_(.*)")
async def progress_btn_cb(_client: Client, cq: CallbackQuery):
    """Adjust pending progress locally, apply a single AniList mutation, or close."""
    data = callback_text(cq)
    if data.startswith("progclose_"):
        await _close_progress_picker(cq, "Closed.")
        await cq.answer()
        return

    if data.startswith("progapply_"):
        _, media_type, media_id_str, new_prog_str, user_str = data.split("_")
        auth_user_id = await _resolve_auth_user(int(user_str), cq.from_user.id)
        progress_info = await update_media_progress(
            int(media_id_str), media_type, int(new_prog_str), auth_user_id
        )
        if not progress_info:
            await cq.answer("Failed to update progress.", show_alert=True)
            return
        saved = f"Saved: {progress_info['progress']}"
        if not await _redraw_saved_card(cq, media_type, int(media_id_str), int(user_str)):
            await _close_progress_picker(cq, saved)
        await cq.answer(saved)
        return

    _, media_type, media_id_str, new_prog_str, user_str = data.split("_")
    display_user_id = int(user_str)
    media_id = int(media_id_str)
    pending_prog = int(new_prog_str)
    if rich.is_rich(cq.message) and await _step_card_progress(
        cq, media_type, media_id, pending_prog, display_user_id
    ):
        return
    existing_text = (cq.message.text if cq.message else "") or ""
    view = _pending_progress_view(existing_text, pending_prog) if existing_text else None
    if view is None:
        auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
        progress_info = await get_media_progress(media_id, media_type, auth_user_id)
        if not progress_info:
            await cq.answer(_PROGRESS_LOAD_FAILED, show_alert=True)
            return
        limit = progress_limit(progress_info)
        if limit is not None:
            pending_prog = min(pending_prog, limit)
        view = (_format_progress_text({**progress_info, "progress": pending_prog}), limit)
    updated_text, limit = view
    buttons = get_progress_buttons(
        media_type, media_id, pending_prog, limit, display_user_id
    )
    await edit_text_safe(cq, updated_text, reply_markup=buttons)
    await cq.answer(f"Pending: {pending_prog}")


# ---------------------------------------------------------------------------
# Telegram Inline Search Mode (@bot anime|manga|character|staff|flex|user)
# ---------------------------------------------------------------------------

_INLINE_MEDIA_QUERY = """
query ($id: Int, $search: String, $type: MediaType) {
    Page (page: 1, perPage: 10) {
        media (id: $id, search: $search, type: $type, isAdult: false) {
            id
            idMal
            type
            isAdult
            title {
                romaji
                english
                native
            }
            format
            status
            episodes
            chapters
            volumes
            duration
            averageScore
            genres
            countryOfOrigin
            description (asHtml: false)
            coverImage {
                large
            }
            nextAiringEpisode {
                timeUntilAiring
                episode
            }
            siteUrl
        }
    }
}
"""

_INLINE_CHARACTER_QUERY = """
query ($id: Int, $search: String) {
    Page (page: 1, perPage: 10) {
        characters (id: $id, search: $search) {
            id
            name {
                full
                native
            }
            image {
                large
            }
            description (asHtml: false)
            siteUrl
            media (perPage: 5, sort: POPULARITY_DESC) {
                nodes {
                    title {
                        romaji
                        english
                    }
                    isAdult
                }
            }
        }
    }
}
"""

_INLINE_STAFF_QUERY = """
query ($id: Int, $search: String) {
    Page (page: 1, perPage: 10) {
        staff (id: $id, search: $search) {
            id
            age
            gender
            homeTown
            primaryOccupations
            name {
                full
                native
            }
            image {
                large
            }
            description (asHtml: false)
            siteUrl
            staffMedia (perPage: 5, sort: POPULARITY_DESC) {
                edges {
                    node {
                        title {
                            romaji
                        }
                        isAdult
                    }
                    staffRole
                }
            }
            characters (perPage: 5, sort: FAVOURITES_DESC) {
                edges {
                    node {
                        name {
                            full
                        }
                    }
                }
            }
        }
    }
}
"""

_ARTICLE_INIT_PARAMS = (
    set(inspect.signature(InlineQueryResultArticle.__init__).parameters)
    if InlineQueryResultArticle.__init__ is not object.__init__
    else set()
)


def _make_inline_text_content(html_text: str) -> InputTextMessageContent:
    """Build `InputTextMessageContent` with Kurigram `ParseMode.HTML`."""
    if InputTextMessageContent.__init__ is object.__init__:
        content = InputTextMessageContent.__new__(InputTextMessageContent)
        content.message_text = html_text
        content.parse_mode = ParseMode.HTML
        return content
    return InputTextMessageContent(
        message_text=html_text,
        parse_mode=ParseMode.HTML,
    )


def _make_inline_article(
    *,
    article_id: str,
    title: str,
    description: str,
    html_text: str,
    thumb_url: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    rich_html: str | None = None,
) -> InlineQueryResultArticle:
    """Build `InlineQueryResultArticle` compatible with Kurigram, Pyrogram v2, and offline test stubs.

    With `rich_html` (and rich messages on) the shared message is a rich message; the
    plain `html_text` version and its keyboard are kept on the article as `plain_fallback`, so
    `inline_cmd` can answer again without rich content if Telegram refuses it.
    """
    plain_content = _make_inline_text_content(html_text[:4096])
    content: InputTextMessageContent | InputRichMessageContent = plain_content
    plain_markup = reply_markup
    if rich_html and rich.RICH_ENABLED and len(rich_html) <= rich.RICH_TEXT_BUDGET:
        # Buttons go inside the rich message; the plain fallback gets them back as a keyboard.
        (rich_html,), reply_markup = rich.with_buttons([rich_html], reply_markup)
        content = InputRichMessageContent(
            InputRichMessage(html=rich_html, skip_entity_detection=True)
        )
    kwargs: dict[str, Any] = {
        "id": article_id,
        "title": title[:120] or "Result",
        "description": description[:250],
        "input_message_content": content,
    }
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if thumb_url:
        if "thumbnail_url" in _ARTICLE_INIT_PARAMS:
            kwargs["thumbnail_url"] = thumb_url
        elif "thumb_url" in _ARTICLE_INIT_PARAMS or InlineQueryResultArticle.__init__ is object.__init__:
            kwargs["thumb_url"] = thumb_url

    if InlineQueryResultArticle.__init__ is object.__init__:
        article = InlineQueryResultArticle.__new__(InlineQueryResultArticle)
        for key, val in kwargs.items():
            setattr(article, key, val)
    else:
        article = InlineQueryResultArticle(**kwargs)
    if content is not plain_content:
        article.plain_fallback = (plain_content, plain_markup)  # type: ignore[attr-defined]
    return article


def _inline_rich_card(
    image_url: str | None,
    title_html: str,
    subtitle_parts: list[str | None],
    rows: list[tuple[str, str]],
    blurb: str | None,
    blurb_label: str = "Synopsis",
) -> str:
    """Shared inline card layout: picture, title, alt names, details table, collapsible text."""
    subtitle = " · ".join(part for part in subtitle_parts if part)
    return rich.join(
        rich.image(image_url) if image_url else None,
        rich.heading(title_html, 3),
        rich.paragraph(f"<i>{subtitle}</i>") if subtitle else None,
        rich.kv_table(rows) if rows else None,
        rich.details(f"<b>{blurb_label}</b>", rich.paragraph(blurb.replace("\n", "<br>")))
        if blurb
        else None,
    )


def _stats_md_to_rich(stats_md: str) -> str:
    """`get_user` stats ("**Anime Stats**:" then "Label: `value`" lines) as one table per section."""
    blocks: list[str] = []
    rows: list[tuple[str, str]] = []
    section = ""

    def flush() -> None:
        if rows:
            blocks.append(rich.kv_table(list(rows), caption_html=section or None))
            rows.clear()

    for line in (stats_md or "").split("\n"):
        line = line.strip()
        if not line:
            continue
        heading = re.fullmatch(r"\*\*(.+?)\*\*:?", line)
        pair = re.fullmatch(r"(.+?):\s*`(.*)`", line)
        if heading:
            flush()
            section = rich.esc(heading.group(1))
        elif pair:
            rows.append((rich.esc(pair.group(1)), rich.esc(pair.group(2))))
        else:
            flush()
            blocks.append(rich.paragraph(rich.md_to_html(line)))
    flush()
    return rich.join(*blocks)


def _clean_inline_text(raw_text: str | None, max_length: int = 320) -> str:
    """Strip HTML tags, redact AniList spoilers, and escape text for `ParseMode.HTML`."""
    if not raw_text:
        return ""
    text = re.sub(r"<br\s*/?>|</p\s*>", "\n", str(raw_text), flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"~!.*?!~", "[Spoiler]", text, flags=re.DOTALL)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > max_length:
        text = text[: max_length - 3].rstrip() + "..."
    return html.escape(text)


def _markdown_stats_to_html(stats_md: str) -> str:
    """Convert `get_user` Markdown stats card into escaped `ParseMode.HTML`."""
    escaped = html.escape((stats_md or "").strip())
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return escaped


def _parse_inline_query(raw_query: str) -> tuple[str, str]:
    """Parse inline query into `(mode, argument)`; unprefixed queries default to `anime`."""
    stripped = (raw_query or "").strip()
    if not stripped:
        return "empty", ""
    parts = stripped.split(None, 1)
    head = parts[0].lower()
    tail = parts[1].strip() if len(parts) > 1 else ""
    if head in ("anime", "manga", "staff", "flex", "user"):
        return head, tail
    if head in ("character", "char"):
        return "character", tail
    return "anime", stripped


def _inline_usage_articles() -> list[InlineQueryResultArticle]:
    """Build inline usage hint cards when the query is empty."""
    handle = _bot_username()
    prefix = f"@{handle} " if handle else ""
    hints = (
        ("hint_anime", "anime <title or ID>", f"Search SFW anime (e.g. {prefix}anime Frieren)"),
        ("hint_manga", "manga <title or ID>", f"Search SFW manga (e.g. {prefix}manga Berserk)"),
        ("hint_character", "character <name>", f"Search characters (e.g. {prefix}character Nezuko)"),
        ("hint_staff", "staff <name>", f"Search voice actors & staff (e.g. {prefix}staff Kenjiro Tsuda)"),
        ("hint_flex", "flex", f"Share your linked AniList stats ({prefix}flex)"),
        ("hint_user", "user <username>", f"View an AniList user profile (e.g. {prefix}user Lostb053)"),
    )
    summary_html = (
        "<b>AniList Inline Search Guide</b>\n\n"
        f"• <code>{html.escape(prefix)}anime &lt;query&gt;</code> — Search anime\n"
        f"• <code>{html.escape(prefix)}manga &lt;query&gt;</code> — Search manga\n"
        f"• <code>{html.escape(prefix)}character &lt;query&gt;</code> — Search characters\n"
        f"• <code>{html.escape(prefix)}staff &lt;query&gt;</code> — Search staff &amp; VAs\n"
        f"• <code>{html.escape(prefix)}flex</code> — Share your linked AniList stats\n"
        f"• <code>{html.escape(prefix)}user &lt;username&gt;</code> — View an AniList user"
    )
    return [
        _make_inline_article(
            article_id=item_id,
            title=title,
            description=desc,
            html_text=summary_html,
        )
        for item_id, title, desc in hints
    ]


def _inline_notice_article(
    article_id: str,
    title: str,
    description: str,
    html_body: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> list[InlineQueryResultArticle]:
    """Return a single informational inline result card."""
    return [
        _make_inline_article(
            article_id=article_id,
            title=title,
            description=description,
            html_text=html_body,
            reply_markup=reply_markup,
        )
    ]


def _id_or_search_variables(search_arg: str) -> dict[str, Any]:
    """AniList lookup variables: a numeric argument is an exact ID, anything else a search."""
    return {"id": int(search_arg)} if search_arg.isdigit() else {"search": search_arg}


def _page_items(response: dict, key: str) -> list:
    """Return `data.Page.<key>` from an AniList response, or [] when any level is missing."""
    return ((response.get("data") or {}).get("Page") or {}).get(key) or []


def _inline_heading(image_url: str | None, name: str) -> str:
    """Bold name line, prefixed by a zero-width link so Telegram shows image_url as the preview."""
    if image_url:
        return f'<a href="{html.escape(image_url, quote=True)}">&#8203;</a><b>{html.escape(name)}</b>'
    return f"<b>{html.escape(name)}</b>"


def _media_status_lines(item: dict, media_type: str, media_id: Any, fmt: str, status: str, score: str) -> list[str]:
    """ID/type/score/status lines; anime adds MAL ID, duration and next-airing, manga adds chapters/volumes."""
    if media_type != "ANIME":
        return [
            f"<b>ID:</b> <code>{media_id}</code>",
            f"<b>Type:</b> <code>{html.escape(str(fmt))}</code> | <b>Score:</b> <code>{html.escape(score)}</code>",
            f"<b>Status:</b> <code>{html.escape(str(status))}</code>",
            f"<b>Chapters:</b> <code>{item.get('chapters') or '?'}</code> | <b>Volumes:</b> <code>{item.get('volumes') or '?'}</code>",
        ]
    mal_id = item.get("idMal") or "N/A"
    lines = [
        f"<b>ID | MAL ID:</b> <code>{media_id}</code> | <code>{mal_id}</code>",
        f"<b>Type:</b> <code>{html.escape(str(fmt))}</code> | <b>Score:</b> <code>{html.escape(score)}</code>",
    ]
    if item.get("duration"):
        lines.append(f"<b>Duration:</b> <code>{item['duration']} min/ep</code>")
    next_air = item.get("nextAiringEpisode")
    if next_air and next_air.get("timeUntilAiring") is not None:
        countdown = format_countdown(next_air["timeUntilAiring"]) or "Airing now"
        ep_no = next_air.get("episode", "?")
        lines.append(
            f"<b>Status:</b> <code>{html.escape(str(status))}</code>\n"
            f"<b>Next Airing:</b> <code>{html.escape(countdown)} ({ep_no}{ordinal_suffix(ep_no)} ep)</code>"
        )
    else:
        eps = item.get("episodes")
        ep_suffix = f" ({eps} eps)" if eps else ""
        lines.append(f"<b>Status:</b> <code>{html.escape(str(status))}{html.escape(ep_suffix)}</code>")
    return lines


def _inline_link_row(
    deep_link: str | None, deep_label: str, site_url: str | None
) -> list[InlineKeyboardButton]:
    """Buttons for an inline card: an optional bot deep link, then the AniList page."""
    btn_row: list[InlineKeyboardButton] = []
    if deep_link:
        btn_row.append(InlineKeyboardButton(deep_label, url=deep_link))
    if site_url:
        btn_row.append(InlineKeyboardButton("Official Site", url=site_url))
    return btn_row


def _media_deep_link(bot_handle: str, media_id, media_type: str) -> str | None:
    """Anime has its own /start handler; manga opens via the shared description deep link."""
    if not (bot_handle and media_id):
        return None
    if media_type == "ANIME":
        return f"https://t.me/{bot_handle}?start=anime_{media_id}"
    return f"https://t.me/{bot_handle}?start=des_ANI_{media_id}_desc"


def _alt_title_lines(romaji: str, english: str | None, native: str | None) -> list[str]:
    """English (if it differs) and native titles under an inline card heading."""
    lines: list[str] = []
    if english and english != romaji:
        lines.append(f"<i>{html.escape(english)}</i>")
    if native:
        lines.append(f"<code>{html.escape(native)}</code>")
    return lines


def _featured_sfw_titles(char_item: dict) -> list[str]:
    """Up to three non-adult titles a character appears in, English first."""
    titles = []
    for node in ((char_item.get("media") or {}).get("nodes")) or []:
        if node and not node.get("isAdult"):
            title = node.get("title") or {}
            titles.append(title.get("english") or title.get("romaji"))
    return [title for title in titles if title][:3]


def _inline_progress_rows(item: dict, media_type: str) -> list[tuple[str, str]]:
    """Duration and next episode (or episode count) for anime; chapters and volumes for manga."""
    if media_type != "ANIME":
        return [
            ("Chapters", rich.esc(item.get("chapters") or "?")),
            ("Volumes", rich.esc(item.get("volumes") or "?")),
        ]
    rows = []
    if item.get("duration"):
        rows.append(("Duration", rich.esc(f"{item['duration']} min/ep")))
    next_air = item.get("nextAiringEpisode")
    if next_air and next_air.get("timeUntilAiring") is not None:
        countdown = format_countdown(next_air["timeUntilAiring"]) or "Airing now"
        ep_no = next_air.get("episode", "?")
        rows.append(("Next episode", rich.esc(f"{ep_no}{ordinal_suffix(ep_no)} in {countdown}")))
    elif item.get("episodes"):
        rows.append(("Episodes", rich.esc(item["episodes"])))
    return rows


def _media_inline_rows(
    item: dict, media_type: str, summary: tuple[str, str, str], genres: str
) -> list[tuple[str, str]]:
    """Details table of an inline media card; `summary` is (format, score, status)."""
    fmt, score, status = summary
    rows = [("AniList ID", rich.code(item.get("id")))]
    if media_type == "ANIME" and item.get("idMal"):
        rows.append(("MAL ID", rich.code(item["idMal"])))
    rows += [("Type", rich.esc(fmt)), ("Score", rich.esc(score)), ("Status", rich.esc(status))]
    rows += _inline_progress_rows(item, media_type)
    if genres:
        rows.append(("Genres", rich.esc(genres)))
    return rows


def _inline_titles(titles: dict) -> tuple[str, str | None, str | None]:
    """(main title, English title, native title) of an inline search hit."""
    romaji = titles.get("romaji") or titles.get("english") or "Unknown"
    return romaji, titles.get("english"), titles.get("native")


def _inline_format_status_score(item: dict) -> tuple[str, str, str]:
    """Format, status and "NN%" score of an inline search hit, "N/A" when missing."""
    fmt = item.get("format") or "N/A"
    status = item.get("status") or "N/A"
    score = f"{item['averageScore']}%" if item.get("averageScore") is not None else "N/A"
    return fmt, status, score


def _media_inline_article(item: dict, media_type: str, bot_handle: str) -> InlineQueryResultArticle:
    """Build one inline result card for an anime or manga search hit."""
    media_id = item.get("id")
    romaji, english, native = _inline_titles(item.get("title") or {})
    flag = country_to_flag(item.get("countryOfOrigin"))
    fmt, status, score = _inline_format_status_score(item)
    genres = ", ".join(islice(item.get("genres") or (), 5))
    synopsis = _clean_inline_text(item.get("description"), max_length=350)
    banner_url = f"https://img.anili.st/media/{media_id}"
    thumb_url = (item.get("coverImage") or {}).get("large") or banner_url

    lines = [_inline_heading(banner_url, f"{flag} {romaji}")]
    lines.extend(_alt_title_lines(romaji, english, native))
    lines.append("")
    lines.extend(_media_status_lines(item, media_type, media_id, fmt, status, score))
    if genres:
        lines.append(f"<b>Genres:</b> <code>{html.escape(genres)}</code>")
    if synopsis:
        lines.append(f"\n<i>{synopsis}</i>")

    rich_html = _inline_rich_card(
        banner_url,
        rich.esc(f"{flag} {romaji}".strip()),
        [rich.esc(english) if english and english != romaji else None, rich.esc(native) if native else None],
        _media_inline_rows(item, media_type, (fmt, score, status), genres),
        synopsis,
    )

    btn_row = _inline_link_row(
        _media_deep_link(bot_handle, media_id, media_type), "View in Bot", item.get("siteUrl")
    )
    return _make_inline_article(
        rich_html=rich_html,
        article_id=f"{media_type.lower()}_{media_id}",
        title=english or romaji,
        description=f"{fmt} • {status} • Score: {score}" + (f" • {genres}" if genres else ""),
        html_text="\n".join(lines),
        thumb_url=thumb_url,
        reply_markup=InlineKeyboardMarkup([btn_row]) if btn_row else None,
    )


async def _inline_search_media(
    search_arg: str, media_type: str
) -> list[InlineQueryResultArticle]:
    """Search SFW Anime or Manga on AniList and format inline cards."""
    variables: dict[str, Any] = {"type": media_type, **_id_or_search_variables(search_arg)}
    response = await query_anilist_graphql(_INLINE_MEDIA_QUERY, variables, auth=False)
    media_items = [
        item for item in _page_items(response, "media") if item and not item.get("isAdult")
    ]
    if not media_items:
        label = media_type.title()
        return _inline_notice_article(
            f"empty_{media_type.lower()}",
            f"No {label} found",
            f"No SFW {label.lower()} matched '{search_arg}'.",
            f"No SFW {html.escape(label.lower())} results found for <code>{html.escape(search_arg)}</code>.",
        )
    bot_handle = _bot_username()
    return [_media_inline_article(item, media_type, bot_handle) for item in media_items]


def _character_inline_article(char_item: dict, bot_handle: str) -> InlineQueryResultArticle:
    """Build one inline result card for a character search hit (adult media hidden)."""
    char_id = char_item.get("id")
    names = char_item.get("name") or {}
    full_name = names.get("full") or "Unknown"
    native_name = names.get("native")
    image_url = (char_item.get("image") or {}).get("large")
    bio = _clean_inline_text(char_item.get("description"), max_length=400)
    featured = _featured_sfw_titles(char_item)

    lines = [_inline_heading(image_url, full_name)]
    if native_name:
        lines.append(f"<code>{html.escape(native_name)}</code>")
    lines.append(f"<b>ID:</b> <code>{char_id}</code>")
    if featured:
        lines.append(f"<b>Featured in:</b> <code>{html.escape(', '.join(featured))}</code>")
    if bio:
        lines.append(f"\n<i>{bio}</i>")

    char_rows = [("ID", rich.code(char_id))]
    if featured:
        char_rows.append(("Featured in", rich.esc(", ".join(featured))))
    rich_html = _inline_rich_card(
        image_url, rich.esc(full_name), [rich.esc(native_name) if native_name else None],
        char_rows, bio, "About",
    )
    btn_row = _inline_link_row(
        f"https://t.me/{bot_handle}?start=des_CHAR_{char_id}_desc" if bot_handle and char_id else None,
        "Description",
        char_item.get("siteUrl"),
    )

    return _make_inline_article(
        rich_html=rich_html,
        article_id=f"char_{char_id}",
        title=full_name,
        description=", ".join(featured) if featured else (native_name or f"Character ID: {char_id}"),
        html_text="\n".join(lines),
        thumb_url=image_url,
        reply_markup=InlineKeyboardMarkup([btn_row]) if btn_row else None,
    )


async def _inline_search_character(search_arg: str) -> list[InlineQueryResultArticle]:
    """Search AniList characters and format SFW-safe inline cards."""
    response = await query_anilist_graphql(
        _INLINE_CHARACTER_QUERY, _id_or_search_variables(search_arg), auth=False
    )
    characters = _page_items(response, "characters")
    if not characters:
        return _inline_notice_article(
            "empty_character",
            "No Character found",
            f"No character matched '{search_arg}'.",
            f"No character results found for <code>{html.escape(search_arg)}</code>.",
        )
    bot_handle = _bot_username()
    return [_character_inline_article(item, bot_handle) for item in characters if item]


def _staff_credits_and_roles(person: dict) -> tuple[list[str], list[str]]:
    """Return ("Title (role)" credit_lines without adult media, voiced character names)."""
    credit_lines = [
        line for edge in ((person.get("staffMedia") or {}).get("edges")) or []
        if (line := _staff_credit_line(edge))
    ]
    voiced = [
        char_name
        for edge in ((person.get("characters") or {}).get("edges")) or []
        if (char_name := (((edge or {}).get("node") or {}).get("name") or {}).get("full"))
    ]
    return credit_lines, voiced


def _staff_credit_line(edge: Any) -> str | None:
    """The "Title (role)" line for one staffMedia edge; None for adult media or no title."""
    node = (edge or {}).get("node") or {}
    if node.get("isAdult"):
        return None
    romaji = (node.get("title") or {}).get("romaji")
    if not romaji:
        return None
    return f"{romaji} ({edge.get('staffRole') or 'Staff'})"


def _staff_inline_fields(
    person: dict, occupations: list[str], credit_lines: list[str], voiced: list[str]
) -> list[tuple[str, str]]:
    """The (label, plain value) rows an inline staff card shows, in order."""
    candidates = (
        ("Occupations", ", ".join(occupations[:4])),
        ("Age", person.get("age")),
        ("Gender", person.get("gender")),
        ("Hometown", person.get("homeTown")),
        ("Credits", ", ".join(credit_lines[:3])),
        ("Roles", ", ".join(voiced[:4])),
    )
    return [(label, str(value)) for label, value in candidates if value]


def _staff_inline_article(person: dict) -> InlineQueryResultArticle:
    """Build one inline result card for a staff / voice actor search hit."""
    staff_id = person.get("id")
    names = person.get("name") or {}
    full_name = names.get("full") or "Unknown"
    native_name = names.get("native")
    image_url = (person.get("image") or {}).get("large")
    occupations = [occ for occ in (person.get("primaryOccupations") or []) if occ]
    bio = _clean_inline_text(person.get("description"), max_length=320)
    credit_lines, voiced = _staff_credits_and_roles(person)

    fields = _staff_inline_fields(person, occupations, credit_lines, voiced)
    lines = [_inline_heading(image_url, full_name)]
    if native_name:
        lines.append(f"<code>{html.escape(native_name)}</code>")
    lines.append(f"<b>ID:</b> <code>{staff_id}</code>")
    lines += [f"<b>{label}:</b> <code>{html.escape(value)}</code>" for label, value in fields]
    if bio:
        lines.append(f"\n<i>{bio}</i>")

    staff_rows = [("ID", rich.code(staff_id))]
    staff_rows += [(label, rich.esc(value)) for label, value in fields]
    rich_html = _inline_rich_card(
        image_url, rich.esc(full_name), [rich.esc(native_name) if native_name else None],
        staff_rows, bio, "About",
    )

    if occupations:
        popup_desc = ", ".join(occupations)
    elif voiced:
        popup_desc = ", ".join(voiced[:3])
    else:
        popup_desc = f"Staff ID: {staff_id}"
    return _make_inline_article(
        rich_html=rich_html,
        article_id=f"staff_{staff_id}",
        title=full_name,
        description=popup_desc,
        html_text="\n".join(lines),
        thumb_url=image_url,
        reply_markup=(
            InlineKeyboardMarkup([[InlineKeyboardButton("Official Site", url=person["siteUrl"])]])
            if person.get("siteUrl")
            else None
        ),
    )


async def _inline_search_staff(search_arg: str) -> list[InlineQueryResultArticle]:
    """Search AniList staff/voice actors and format SFW-safe inline cards."""
    response = await query_anilist_graphql(
        _INLINE_STAFF_QUERY, _id_or_search_variables(search_arg), auth=False
    )
    staff_items = _page_items(response, "staff")
    if not staff_items:
        return _inline_notice_article(
            "empty_staff",
            "No Staff/VA found",
            f"No staff member matched '{search_arg}'.",
            f"No staff/VA results found for <code>{html.escape(search_arg)}</code>.",
        )
    return [_staff_inline_article(person) for person in staff_items if person]


def _user_profile_url(markup, anilist_uid: int | None, username: str) -> str:
    """The card's last URL button, else a profile link built from the ID or name."""
    if isinstance(markup, InlineKeyboardMarkup):
        urls = [btn.url for btn in _iter_buttons(markup) if getattr(btn, "url", None)]
        if urls:
            return urls[-1]
    return f"https://anilist.co/user/{anilist_uid if anilist_uid is not None else username}"


async def _inline_user_card(
    mode: str, username: str, caller_id: int
) -> list[InlineQueryResultArticle]:
    """Build inline user stats card for `flex` (linked account) or `user <username>`."""
    if mode == "flex":
        if not await _is_user_authorized(caller_id):
            return _inline_notice_article(
                "flex_unauth",
                "Connect your AniList account first",
                "Tap to authorize your AniList account in bot PM.",
                "Please link your AniList account with /auth in bot PM before using inline <code>flex</code>.",
                reply_markup=_build_start_link_markup("auth", "Auth"),
            )
        result = await get_user(None, "flex", caller_id, caller_id)
        heading_label = "My AniList Stats"
    else:
        result = await get_user({"search": username}, "user", caller_id, caller_id)
        heading_label = f"AniList Stats: {username}"

    if len(result) == 1:
        return _inline_notice_article(
            f"{mode}_err",
            "AniList user not found",
            str(result[0]),
            f"<code>{html.escape(str(result[0]))}</code>",
        )

    card_url, stats_md, orig_markup = result
    anilist_uid = _extract_anilist_uid_from_card_url(card_url)
    profile_url = _user_profile_url(orig_markup, anilist_uid, username)

    html_body = (
        f'<a href="{html.escape(card_url, quote=True)}">&#8203;</a>'
        f"<b>{html.escape(heading_label)}</b>\n\n"
        f"{_markdown_stats_to_html(stats_md)}"
    )
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Profile", url=profile_url)]])
    rich_html = rich.join(
        rich.image(card_url),
        rich.heading(rich.esc(heading_label), 3),
        _stats_md_to_rich(stats_md),
    )
    return [
        _make_inline_article(
            rich_html=rich_html,
            article_id=f"{mode}_{anilist_uid or 'card'}",
            title=heading_label,
            description="Share AniList Anime & Manga statistics card",
            html_text=html_body,
            thumb_url=card_url,
            reply_markup=markup,
        )
    ]


@anibot.on_inline_query()
async def inline_cmd(_client: Client, inline_query: InlineQuery):
    """Handle Telegram inline search across anime, manga, character, staff, flex, and user."""
    caller_id = inline_query.from_user.id if inline_query.from_user else 0
    if caller_id and (is_inline_throttled(caller_id) or await is_user_ignored(caller_id)):
        try:
            await inline_query.answer(results=[], cache_time=5, is_personal=True)
        except RPCError:  # QueryIdInvalid included
            pass
        return

    mode, search_arg = _parse_inline_query(inline_query.query or "")
    is_personal = mode == "flex"
    try:
        articles, cache_time = await _inline_articles(mode, search_arg, caller_id)
    except (TimeoutError, aiohttp.ClientError, ValueError, KeyError, TypeError):
        articles = _inline_notice_article(
            "inline_error",
            "AniList temporarily unavailable",
            "Could not fetch results from AniList. Please try again.",
            "AniList API is temporarily unreachable. Please retry in a moment.",
        )
        cache_time = 2
    await _answer_inline(inline_query, articles, cache_time, is_personal)


_INLINE_EXAMPLES = {
    "anime": "anime Frieren",
    "manga": "manga Berserk",
    "character": "character Nezuko",
    "staff": "staff Kenjiro Tsuda",
    "user": "user Lostb053",
}


async def _inline_articles(mode: str, search_arg: str, caller_id: int) -> tuple[list, int]:
    """Inline results for a parsed query, and how long Telegram may cache them."""
    if mode == "empty":
        return _inline_usage_articles(), 5
    if mode in _INLINE_EXAMPLES and not search_arg:
        example = _INLINE_EXAMPLES[mode]
        return _inline_notice_article(
            f"usage_{mode}",
            f"Type a query after '{mode}'",
            f"Example: {example}",
            f"Usage: <code>{html.escape(example)}</code>",
        ), 5
    if mode in ("anime", "manga"):
        articles = await _inline_search_media(search_arg, mode.upper())
    elif mode == "character":
        articles = await _inline_search_character(search_arg)
    elif mode == "staff":
        articles = await _inline_search_staff(search_arg)
    else:
        articles = await _inline_user_card(mode, search_arg, caller_id)
    return articles, 0 if mode == "flex" else 15


async def _answer_inline(
    inline_query: InlineQuery, articles: list, cache_time: int, is_personal: bool
) -> None:
    """Answer with the rich results, or with their plain versions if Telegram refuses them."""
    try:
        await inline_query.answer(
            results=articles,
            cache_time=cache_time,
            is_personal=is_personal,
        )
    except QueryIdInvalid:
        pass
    except RPCError:
        # Telegram may refuse rich results (older server, bad block): answer with the plain cards.
        if not any(getattr(article, "plain_fallback", None) for article in articles):
            return
        for article in articles:
            fallback = getattr(article, "plain_fallback", None)
            if fallback is not None:
                plain, plain_markup = fallback
                article.input_message_content = plain
                if plain_markup is not None:
                    article.reply_markup = plain_markup
        try:
            await inline_query.answer(
                results=articles,
                cache_time=cache_time,
                is_personal=is_personal,
            )
        except RPCError:  # QueryIdInvalid included
            pass
