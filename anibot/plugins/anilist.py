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
    settogl         group /settings toggles (18+ filter, airing, Crunchyroll)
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
    cui             group card style (bullet and label case)
    arch            /archive season pages
    stf             /staff tabs and pages
    progmenu, prog/progapply/progclose  progress keypad: open, adjust, save, close

Search results that paginate store the query text in a cache (in RAM, backed by
MongoDB for 24 hours) and put only its short key in the callback. That is why many
handlers start with `_ensure_cached_query` and answer "Query Expired" once it is gone.
"""

import asyncio
import html
import inspect
import re
import secrets
import time
from datetime import UTC, datetime
from itertools import islice
from typing import Any

import aiohttp
from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import (
    MediaEmpty,
    MessageNotModified,
    QueryIdInvalid,
    RPCError,
    UserNotParticipant,
    WebpageCurlFailed,
    WebpageMediaEmpty,
)
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputMediaPhoto,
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
    has_user,
)
from ..utils.data_parser import (
    AIRING_DB,
    ANIME_DB,
    ARCHIVE_DB,
    CHAR_DB,
    GROUP_UI_COLL,
    MANGA_DB,
    STAFF_DB,
    STUDIO_DB,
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
    get_top_animes,
    get_user,
    get_user_activity,
    get_user_favourites,
    progress_limit,
    set_media_score,
    toggle_favourites,
    update_anilist,
    update_media_progress,
)
from ..utils.db import get_collection
from ..utils.helper import (
    AUTH_USERS,
    PIC_LS,
    SFW_GROUPS,
    cache_get,
    cache_set,
    check_user,
    clog,
    control_user,
    country_to_flag,
    create_oauth_state,
    extract_user_id,
    format_countdown,
    get_btns,
    get_current_season,
    get_progress_buttons,
    get_user_from_channel,
    is_cmd_disabled,
    is_inline_throttled,
    is_sfw_chat,
    is_user_ignored,
    ordinal_suffix,
    query_anilist_graphql,
    rand_key,
    remember_sfw_state,
    resolve_users,
)

GROUPS = get_collection("GROUPS")
DISABLED_CMDS = get_collection("DISABLED_CMDS")
AIRING_GROUPS = get_collection("AIRING_GROUPS")
CRUNCHY_GROUPS = get_collection("CRUNCHY_GROUPS")
HEADLINES_GROUPS = get_collection("HEADLINES_GROUPS")
MAL_HEADLINES_GROUPS = get_collection("MAL_HEADLINES_GROUPS")
# Tokens waiting for the user to confirm which AniList account to link (10-minute TTL).
OAUTH_PENDING_LINKS = get_collection("OAUTH_PENDING_LINKS")

CHAT_OWNER = ChatMemberStatus.OWNER
MEMBER = ChatMemberStatus.MEMBER
ADMINISTRATOR = ChatMemberStatus.ADMINISTRATOR
_ADMIN_STATUSES = (ADMINISTRATOR, CHAT_OWNER)

failed_pic = "https://telegra.ph/file/09733b49f3a9d5b147d21.png"
no_pic = [
    "https://telegra.ph/file/0d2097f442e816ba3f946.jpg",
    "https://telegra.ph/file/5a152016056308ef63226.jpg",
    "https://telegra.ph/file/d2bf913b18688c59828e9.jpg",
    "https://telegra.ph/file/d53083ea69e84e3b54735.jpg",
    "https://telegra.ph/file/b5eb1e3606b7d2f1b491f.jpg",
]

setting_text = """
<b>This allows you to change group settings</b>

NSFW toggle switches on filtering of 18+ marked content

Airing notifications notifies about airing of anime in recent

Crunchyroll updates will toggle notifications about release of animes on crunchyroll site

Click Headlines button to enable headlines. You can choose from given sources"""

headlines_text = """
Turn LiveChart option on to get news feeds from livechart.me
Turn MyAnimeList option on to get news feeds from myanimelist.net
"""

BULLETS = ["➤", "•", "⚬", "▲", "▸", "△", "⋟", "»", "None"]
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

_PHOTO_ERRORS = (WebpageMediaEmpty, WebpageCurlFailed, MediaEmpty)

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


def _command_filter(*names: str):
    """Build command filter supporting both `/cmd` and `/cmd@BotName`."""
    bot_handle = _bot_username()
    variants: list[str] = []
    for name in names:
        variants.append(name)
        if bot_handle:
            variants.append(f"{name}@{bot_handle}")
    return filters.command(variants, prefixes=TRIGGERS)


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


async def _is_command_disabled(chat_id: int, command_name: str) -> bool:
    """Check whether `command_name` is disabled in the given group chat (60s TTL cached)."""
    return await is_cmd_disabled(chat_id, command_name)


async def _reply_ephemeral(message: Message, text: str, delay: float = 5.0) -> None:
    """Reply with a temporary message and delete it after `delay` seconds."""
    sent_message = await message.reply_text(text)
    await asyncio.sleep(delay)
    try:
        await sent_message.delete()
    except RPCError:
        pass


def _build_start_link_markup(param: str, label: str) -> InlineKeyboardMarkup:
    """Build a single-button deep-link keyboard to bot PM."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, url=f"https://t.me/{_bot_username()}/?start={param}")]]
    )


async def _is_user_authorized(auth_user_id: int) -> bool:
    """Return True if `auth_user_id` has linked an AniList OAuth token."""
    return bool(await AUTH_USERS.find_one({"id": int(auth_user_id)}))


async def _reply_auth_required(message: Message) -> Message:
    """Prompt an unauthenticated user or anonymous channel to link AniList."""
    return await message.reply_text(
        "Please connect your account first to use this cmd\n"
        "Or connect your channel with /connect cmd if you are anonymous",
        reply_markup=_build_start_link_markup("auth", "Auth"),
    )


async def _resolve_auth_user(user_id: int | str) -> int:
    """Resolve an anonymous channel ID (`-100...`) to its connected user ID."""
    user_str = str(user_id)
    if user_str.startswith("-100"):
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


def _normalize_markup(
    markup: InlineKeyboardMarkup | list | str | None,
) -> InlineKeyboardMarkup | None:
    """Coerce list/empty-string button structures into `InlineKeyboardMarkup | None`."""
    if not markup:
        return None
    if isinstance(markup, InlineKeyboardMarkup):
        return markup
    if isinstance(markup, list):
        return InlineKeyboardMarkup(markup)
    return None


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
    if (
        has_user
        and photo_url
        and photo_url not in (failed_pic, "None")
        and photo_url not in no_pic
        and photo_url not in PIC_LS
    ):
        PIC_LS.append(photo_url)


async def _reply_photo_safe(
    message: Message,
    photo_url: str | None,
    caption: str,
    reply_markup: InlineKeyboardMarkup | list | str | None = None,
    track_cache: bool = False,
) -> Message:
    """Reply with a photo (preserving topic thread), falling back to `failed_pic` on bad URL."""
    markup = _normalize_markup(reply_markup)
    resolved_photo = _sanitize_photo_url(photo_url)
    try:
        sent = await message.reply_photo(
            resolved_photo, caption=caption, reply_markup=markup
        )
        if track_cache:
            _track_pic_url(resolved_photo)
        return sent
    except _PHOTO_ERRORS:
        await clog("ANIBOT", str(photo_url), "LINK", msg=message)
        return await message.reply_photo(
            failed_pic, caption=caption, reply_markup=markup
        )


async def _edit_media_safe(
    callback_query: CallbackQuery,
    photo_url: str | None,
    caption: str,
    reply_markup: InlineKeyboardMarkup | list | str | None = None,
    track_cache: bool = False,
    parse_mode: ParseMode | None = None,
) -> None:
    """Edit callback message photo/caption, ignoring `MessageNotModified` and bad image URLs."""
    markup = _normalize_markup(reply_markup)
    resolved_photo = _sanitize_photo_url(photo_url)
    media_kwargs: dict[str, Any] = {"caption": caption}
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
    except _PHOTO_ERRORS:
        await clog("ANIBOT", str(photo_url), "LINK", cq=callback_query)
        try:
            await callback_query.edit_message_media(
                InputMediaPhoto(failed_pic, **media_kwargs),
                reply_markup=markup,
            )
        except MessageNotModified:
            pass


async def _edit_text_safe(
    callback_query: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | list | str | None = None,
    disable_web_page_preview: bool | None = None,
    parse_mode: ParseMode | None = None,
) -> None:
    """Edit callback message text, gracefully ignoring `MessageNotModified`."""
    markup = _normalize_markup(reply_markup)
    extra_kwargs: dict[str, Any] = {}
    if disable_web_page_preview is not None:
        extra_kwargs["link_preview_options"] = LinkPreviewOptions(
            is_disabled=disable_web_page_preview
        )
    if parse_mode is not None:
        extra_kwargs["parse_mode"] = parse_mode
    try:
        await callback_query.edit_message_text(
            text, reply_markup=markup, **extra_kwargs
        )
    except MessageNotModified:
        pass


async def _edit_caption_safe(
    callback_query: CallbackQuery,
    caption: str,
    reply_markup: InlineKeyboardMarkup | list | str | None = None,
) -> None:
    """Edit callback message caption, gracefully ignoring `MessageNotModified`."""
    markup = _normalize_markup(reply_markup)
    try:
        await callback_query.edit_message_caption(caption, reply_markup=markup)
    except MessageNotModified:
        pass


async def _edit_markup_safe(
    callback_query: CallbackQuery,
    reply_markup: InlineKeyboardMarkup | list | None,
) -> None:
    """Edit callback reply keyboard, gracefully ignoring `MessageNotModified`."""
    markup = _normalize_markup(reply_markup)
    try:
        await callback_query.edit_message_reply_markup(reply_markup=markup)
    except MessageNotModified:
        pass


def _is_result_adult(result: tuple | list) -> bool:
    """Check adult flag on a parsed media result tuple without mutating `result[2]`."""
    return len(result) > 2 and bool(result[2]) and str(result[2][-1]) == "True"


async def _is_sfw_group(chat_id: int) -> bool:
    """Return True if 18+ content filtering is enabled for `chat_id`."""
    return await is_sfw_chat(chat_id)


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


async def _build_settings_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """Build the 5-row group `/settings` inline keyboard reflecting live DB state."""
    sfw_label = (
        "NSFW: Not Allowed"
        if await is_sfw_chat(chat_id)
        else "NSFW: Allowed"
    )
    notif_label = (
        "Airing notifications: ON"
        if await AIRING_GROUPS.find_one({"_id": chat_id})
        else "Airing notifications: OFF"
    )
    crunchy_label = (
        "Crunchyroll Updates: ON"
        if await CRUNCHY_GROUPS.find_one({"_id": chat_id})
        else "Crunchyroll Updates: OFF"
    )
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text=sfw_label, callback_data=f"settogl_sfw_{chat_id}")],
            [InlineKeyboardButton(text=notif_label, callback_data=f"settogl_notif_{chat_id}")],
            [InlineKeyboardButton(text=crunchy_label, callback_data=f"settogl_cr_{chat_id}")],
            [InlineKeyboardButton(text="Headlines", callback_data=f"headlines_call_{chat_id}")],
            [InlineKeyboardButton(text="Change UI", callback_data=f"cui_call_{chat_id}")],
        ]
    )


def _extract_media_photo_and_caption(media_type: str, result: tuple | list) -> tuple[str, str]:
    """Unpack `(photo_url, caption)` from parser result shapes across media types."""
    if media_type == "AIRING":
        return result[0][0], result[0][1]
    return result[0], result[1][0]


async def _handle_paginated_media_search(
    message: Message,
    *,
    command_name: str,
    media_type: str,
    usage_text: str,
    sfw_caption: str | None = None,
) -> None:
    """Shared execution pipeline for `/anilist`, `/manga`, `/character`, and `/airing`."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, command_name):
        return
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await _reply_ephemeral(message, usage_text)
        return

    search_query = parts[1].strip()
    display_user_id, auth_user_id = await resolve_users(message)
    is_authorized = await _is_user_authorized(auth_user_id)
    query_key = await _store_query(media_type, search_query)
    group_context_id = chat_id if chat_id != display_user_id else None

    if media_type == "ANIME":
        result = await get_anilist(
            query_key, 1, auth=is_authorized, user=auth_user_id, cid=group_context_id
        )
    elif media_type == "MANGA":
        result = await get_manga(
            query_key, 1, auth=is_authorized, user=auth_user_id, cid=group_context_id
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
        await _reply_ephemeral(message, result[0])
        return

    if (
        sfw_caption is not None
        and await _is_sfw_group(chat_id)
        and _is_result_adult(result)
    ):
        sfw_buttons = get_btns(
            media_type,
            list_query=query_key,
            list_page=1,
            user=display_user_id,
            result=result,
            auth=is_authorized,
            sfw="True",
        )
        await message.reply_photo(
            secrets.choice(no_pic),
            caption=sfw_caption,
            reply_markup=sfw_buttons,
        )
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
    chat_id: int,
):
    """Re-fetch an AniList card after toggling favourites or updating list status."""
    group_context_id = chat_id if chat_id != display_user_id else None
    if media_type == "ANIME":
        if query_key is None:
            return await get_anime(
                {"id": media_id}, auth=True, user=auth_user_id, cid=group_context_id
            )
        return await get_anilist(
            query_key, page=page, auth=True, user=auth_user_id, cid=group_context_id
        )
    if media_type == "MANGA":
        return await get_manga(
            query_key, page=page, auth=True, user=auth_user_id, cid=group_context_id
        )
    if media_type == "AIRING":
        return await get_airing(query_key, auth=True, user=auth_user_id, page=page)
    if media_type == "CHARACTER":
        return await get_character(query_key, page, auth=True, user=auth_user_id)
    return await get_studios(
        query_key, page, user=auth_user_id, auth=True, display_user=display_user_id
    )


async def _refresh_media_message(
    callback_query: CallbackQuery,
    media_type: str,
    result: tuple | list,
    query_key: str | None,
    page: int | None,
    display_user_id: int,
) -> None:
    """Refresh a message card after an authenticated list/favourite mutation."""
    if len(result) == 1:
        return
    if media_type == "STUDIO":
        await _edit_text_safe(callback_query, result[0], reply_markup=result[1])
        return
    if media_type in ("ANIME", "MANGA", "AIRING") and _is_result_adult(result):
        # Without the message, there is no destination chat policy to check.
        if not callback_query.message:
            return
        if await _is_sfw_group(callback_query.message.chat.id):
            buttons = None
            if query_key is not None and page is not None:
                buttons = get_btns(
                    media_type,
                    result=result,
                    user=display_user_id,
                    auth=True,
                    list_query=query_key,
                    list_page=page,
                    sfw="True",
                )
            await _edit_media_safe(
                callback_query,
                secrets.choice(no_pic),
                "This material is marked 18+ and not allowed in this group",
                reply_markup=buttons,
            )
            return
    if media_type == "ANIME" and query_key is None:
        photo_url, caption = result[0], result[1]
    else:
        photo_url, caption = _extract_media_photo_and_caption(media_type, result)
    buttons = get_btns(
        media_type,
        result=result,
        user=display_user_id,
        auth=True,
        list_query=query_key,
        list_page=page,
    )
    await _edit_media_safe(callback_query, photo_url, caption, reply_markup=buttons)


def _build_browse_buttons(active_tab: str, user_id: int | str) -> InlineKeyboardMarkup:
    """Build Trending / Popular / Upcoming browse switcher buttons."""
    button_row = [
        InlineKeyboardButton(
            f"• {tab.capitalize()} •" if tab == active_tab else tab.capitalize(),
            callback_data=f"browse_{tab}_{user_id}",
        )
        for tab in _BROWSE_TABS
    ]
    return InlineKeyboardMarkup([button_row])


async def _call_browse(tab: str, chat_id: int) -> str:
    """Call `get_browse` with this chat's 18+ filter applied."""
    return await get_browse(tab, sfw=await _is_sfw_group(chat_id))


def _extract_anilist_uid_from_card_url(card_url: str) -> int | None:
    """Extract numeric AniList user ID from `https://img.anili.st/user/<id>?a=...`."""
    raw_segment = card_url.rstrip("/").split("/")[-1].split("?")[0]
    return int(raw_segment) if raw_segment.isdigit() else None


# ---------------------------------------------------------------------------
# Search & Media Info Commands
# ---------------------------------------------------------------------------


_ANIME_FLT = _command_filter("anime")


@anibot.on_message(_ANIME_FLT)
@anibot.on_edited_message(_ANIME_FLT)
@control_user
async def anime_cmd(client: Client, message: Message):
    """Search single detailed Anime card by title or AniList ID."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "anime"):
        return
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await _reply_ephemeral(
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
        cid=chat_id if chat_id != display_user_id else None,
    )
    if len(result) == 1:
        await _reply_ephemeral(message, result[0])
        return

    if await _is_sfw_group(chat_id) and _is_result_adult(result):
        await message.reply_photo(
            secrets.choice(no_pic),
            caption="This anime is marked 18+ and not allowed in this group",
        )
        return

    photo_url, caption = result[0], result[1]
    buttons = get_btns("ANIME", result=result, user=display_user_id, auth=is_authorized)
    await _reply_photo_safe(
        message, photo_url, caption, reply_markup=buttons, track_cache=True
    )


_MANGA_FLT = _command_filter("manga")


@anibot.on_message(_MANGA_FLT)
@anibot.on_edited_message(_MANGA_FLT)
@control_user
async def manga_cmd(client: Client, message: Message):
    """Search paginated Manga info."""
    await _handle_paginated_media_search(
        message,
        command_name="manga",
        media_type="MANGA",
        usage_text=(
            "Please give a query to search about\n"
            "example: /manga The teasing master Takagi san"
        ),
        sfw_caption="This manga is marked 18+ and not allowed in this group",
    )


_CHAR_FLT = _command_filter("character")


@anibot.on_message(_CHAR_FLT)
@anibot.on_edited_message(_CHAR_FLT)
@control_user
async def character_cmd(client: Client, message: Message):
    """Search paginated Character info."""
    await _handle_paginated_media_search(
        message,
        command_name="character",
        media_type="CHARACTER",
        usage_text="Please give a query to search about\nexample: /character Nezuko",
    )


_ANILIST_FLT = _command_filter("anilist")


@anibot.on_message(_ANILIST_FLT)
@anibot.on_edited_message(_ANILIST_FLT)
@control_user
async def anilist_cmd(client: Client, message: Message):
    """Search paginated Anime matches."""
    await _handle_paginated_media_search(
        message,
        command_name="anilist",
        media_type="ANIME",
        usage_text="Please give a query to search about\nexample: /anilist rezero",
        sfw_caption="This anime is marked 18+ and not allowed in this group",
    )


_FLEX_FLT = _command_filter("flex", "user")


@anibot.on_message(_FLEX_FLT)
@anibot.on_edited_message(_FLEX_FLT)
@control_user
async def flex_cmd(client: Client, message: Message):
    """Display AniList user stats for a username (`/user`) or linked account (`/flex`)."""
    parts = (message.text or message.caption or "").split(" ", 1)
    chat_id = message.chat.id
    command_name = _extract_command_name(parts[0])
    is_user_lookup = command_name == "user"

    if is_user_lookup:
        if await _is_command_disabled(chat_id, "user"):
            return
        if len(parts) < 2 or not parts[1].strip():
            await _reply_ephemeral(
                message,
                "Please give an anilist username to search about\nexample: /user Lostb053",
            )
            return
        variables: dict[str, str] | None = {"search": parts[1].strip()}
    else:
        if await _is_command_disabled(chat_id, "flex"):
            return
        variables = None

    display_user_id, auth_user_id = await resolve_users(message)
    if not is_user_lookup and not await _is_user_authorized(auth_user_id):
        await _reply_auth_required(message)
        return

    request_mode = "user" if is_user_lookup else "flex"
    result = await get_user(variables, request_mode, auth_user_id, display_user_id)
    if len(result) == 1:
        await _reply_ephemeral(message, result[0])
        return

    photo_url, caption, buttons = result
    await _reply_photo_safe(message, photo_url, caption, reply_markup=buttons)


_TOP_FLT = _command_filter("top")


@anibot.on_message(_TOP_FLT)
@anibot.on_edited_message(_TOP_FLT)
@control_user
async def top_tags_cmd(client: Client, message: Message):
    """List top-rated anime overall or filtered by genre/tag."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "top"):
        return
    parts = (message.text or message.caption or "").split(" ", 1)
    genre_or_tag = parts[1].strip() if len(parts) == 2 and parts[1].strip() else "None"
    user_id = extract_user_id(message)

    sfw_group = await _is_sfw_group(chat_id)
    result = await get_top_animes(genre_or_tag, page=1, user=user_id, sfw=sfw_group)
    if len(result) == 1:
        await _reply_ephemeral(message, result[0])
        return

    (reply_text, is_nsfw), buttons = result
    # Re-read (a cache hit) in case an admin turned the filter on during the query.
    if str(is_nsfw) == "True" and await _is_sfw_group(chat_id):
        await message.reply_text("No nsfw stuff allowed in this group!!!")
        return

    await message.reply_text(reply_text, reply_markup=_normalize_markup(buttons))


_STUDIO_FLT = _command_filter("studio")


@anibot.on_message(_STUDIO_FLT)
@anibot.on_edited_message(_STUDIO_FLT)
@control_user
async def studio_cmd(client: Client, message: Message):
    """Search anime studios on AniList."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "studio"):
        return
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await _reply_ephemeral(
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
        await _reply_ephemeral(message, "No results found!!!")
        return

    reply_text, buttons = result[0], result[1]
    await message.reply_text(reply_text, reply_markup=_normalize_markup(buttons))


_AIRING_FLT = _command_filter("airing")


@anibot.on_message(_AIRING_FLT)
@anibot.on_edited_message(_AIRING_FLT)
@control_user
async def airing_cmd(client: Client, message: Message):
    """Check anime airing status and next episode countdown."""
    await _handle_paginated_media_search(
        message,
        command_name="airing",
        media_type="AIRING",
        usage_text=(
            "Please give a query to search about\n"
            "example: /airing Fumetsu no Anata e"
        ),
        sfw_caption="This anime is marked 18+ and not allowed in this group",
    )


# ---------------------------------------------------------------------------
# OAuth, Group Settings & User Account Commands
# ---------------------------------------------------------------------------


_AUTH_FLT = _command_filter("auth")
_ALREADY_LINKED_TEXT = "Please /logout first to connect a different account with /auth"


@anibot.on_message(_AUTH_FLT)
@anibot.on_edited_message(_AUTH_FLT)
@control_user
async def auth_link_cmd(client: Client, message: Message):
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


_SETTINGS_FLT = ~filters.private & _command_filter("settings")


@anibot.on_message(_SETTINGS_FLT)
@anibot.on_edited_message(_SETTINGS_FLT)
@control_user
async def settings_cmd(client: Client, message: Message):
    """Open group settings menu for admins, owners, and connected channels."""
    chat_id = message.chat.id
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
    await message.reply_text(text=setting_text, reply_markup=keyboard)


_CODE_FLT = filters.private & filters.command("code", prefixes=TRIGGERS)


@anibot.on_message(_CODE_FLT)
@anibot.on_edited_message(_CODE_FLT)
@control_user
async def man_code_cmd(client: Client, message: Message):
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

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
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
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        ) as resp:
            data = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError, TypeError):
        return None
    viewer = ((data or {}).get("data") or {}).get("Viewer") if isinstance(data, dict) else None
    if isinstance(viewer, dict) and viewer.get("name"):
        return viewer
    return None


@anibot.on_callback_query(filters.regex(pattern=r"^auth(ok|no)_(.*)"))
@check_user
async def auth_confirm_btn(client: Client, cq: CallbackQuery):
    """Save (Confirm) or discard (Cancel) a pending AniList account link."""
    parts = (cq.data or "").split("_")
    if len(parts) != 3:
        return await cq.answer("Invalid callback data.", show_alert=True)
    action, link_key = parts[0], parts[1]
    # Bind to the clicker too: bot owners pass check_user for any button.
    pending = await OAUTH_PENDING_LINKS.find_one_and_delete(
        {"_id": link_key, "user": cq.from_user.id}
    )
    if not pending or _is_pending_link_stale(pending):
        await _edit_text_safe(cq, "This link request expired. Send /auth to start again.")
        return await cq.answer()
    if action == "authno":
        await _edit_text_safe(cq, "Cancelled. No AniList account was linked.")
        return await cq.answer()
    if await _is_user_authorized(pending["user"]):
        # An older prompt must not silently replace a link confirmed since.
        await _edit_text_safe(cq, _ALREADY_LINKED_TEXT)
        return await cq.answer()
    # Upsert keeps one token document per user even if two logins race.
    await AUTH_USERS.update_one(
        {"id": pending["user"]}, {"$set": {"token": pending["token"]}}, upsert=True
    )
    await _edit_text_safe(cq, f"Linked AniList account **{pending.get('name', '')}**.")
    await cq.answer("Authorization successful!")


def _is_pending_link_stale(pending: dict) -> bool:
    """Return True if a pending AniList link is older than its 10-minute lifetime."""
    created_at = pending.get("created_at")
    if not isinstance(created_at, datetime):
        return True
    if created_at.tzinfo is None:  # PyMongo returns naive UTC datetimes by default
        created_at = created_at.replace(tzinfo=UTC)
    return (datetime.now(UTC) - created_at).total_seconds() > _PENDING_LINK_TTL_SECONDS


_ACTIVITY_FLT = _command_filter("me", "activity")


@anibot.on_message(_ACTIVITY_FLT)
@anibot.on_edited_message(_ACTIVITY_FLT)
@control_user
async def activity_cmd(client: Client, message: Message):
    """Show recent AniList media list activity for the linked user."""
    chat_id = message.chat.id
    command_name = _extract_command_name(message.text or message.caption or "")
    if command_name in ("me", "activity") and await _is_command_disabled(chat_id, command_name):
        return

    display_user_id, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await _reply_auth_required(message)
        return

    user_result = await get_user(None, "flex", auth_user_id, display_user_id)
    if len(user_result) == 1:
        await _reply_ephemeral(message, user_result[0])
        return

    anilist_uid = _extract_anilist_uid_from_card_url(user_result[0])
    if anilist_uid is None:
        await _reply_ephemeral(message, "Could not resolve AniList user profile.")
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


_FAV_FLT = _command_filter("favourites")


@anibot.on_message(_FAV_FLT)
@anibot.on_edited_message(_FAV_FLT)
@control_user
async def favourites_cmd(client: Client, message: Message):
    """Browse linked user's favourite Anime, Characters, and Manga."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "favourites"):
        return

    display_user_id, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await _reply_auth_required(message)
        return

    user_result = await get_user(None, "flex", auth_user_id, display_user_id)
    if len(user_result) == 1:
        await _reply_ephemeral(message, user_result[0])
        return

    anilist_uid = _extract_anilist_uid_from_card_url(user_result[0])
    if anilist_uid is None:
        await _reply_ephemeral(message, "Could not resolve AniList user profile.")
        return

    buttons = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "ANIME",
                    callback_data=f"myfavqry_ANIME_{anilist_uid}_1_no_{display_user_id}",
                ),
                InlineKeyboardButton(
                    "CHARACTER",
                    callback_data=f"myfavqry_CHAR_{anilist_uid}_1_no_{display_user_id}",
                ),
                InlineKeyboardButton(
                    "MANGA",
                    callback_data=f"myfavqry_MANGA_{anilist_uid}_1_no_{display_user_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    "Profile",
                    url=f"https://anilist.co/user/{anilist_uid}",
                )
            ],
        ]
    )
    await _reply_photo_safe(
        message,
        user_result[0],
        "Choose one of the below options",
        reply_markup=buttons,
    )


_LOGOUT_FLT = _command_filter("logout")


@anibot.on_message(_LOGOUT_FLT)
@anibot.on_edited_message(_LOGOUT_FLT)
@control_user
async def logout_cmd(client: Client, message: Message):
    """Unlink the user's AniList OAuth token in PM."""
    user_id = (message.from_user.id if message.from_user else 0)
    chat_id = message.chat.id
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


_BROWSE_FLT = _command_filter("browse")


@anibot.on_message(_BROWSE_FLT)
@anibot.on_edited_message(_BROWSE_FLT)
@control_user
async def browse_cmd(client: Client, message: Message):
    """Browse Trending, Popular, and Upcoming seasonal anime."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "browse"):
        return
    user_id = extract_user_id(message)
    reply_text = await _call_browse("trending", chat_id)
    await message.reply_text(
        reply_text, reply_markup=_build_browse_buttons("trending", user_id)
    )


_BIRTHDAYS_FLT = _command_filter("birthdays")


@anibot.on_message(_BIRTHDAYS_FLT)
@anibot.on_edited_message(_BIRTHDAYS_FLT)
@control_user
async def birthdays_cmd(client: Client, message: Message):
    """List the most-favourited characters whose birthday is today."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "birthdays"):
        return
    sfw = message.chat.type != ChatType.PRIVATE and await _is_sfw_group(chat_id)
    await message.reply_text(
        await get_birthday_characters(sfw=sfw),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


_SCORE_FLT = _command_filter("score")
_SCORE_USAGE = (
    "Usage: `/score <anime|manga> <AniList ID> <0-10>`\n"
    "Example: `/score anime 154587 8.5` (0 clears the score)"
)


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


@anibot.on_message(_SCORE_FLT)
@anibot.on_edited_message(_SCORE_FLT)
@control_user
async def score_cmd(client: Client, message: Message):
    """Set your AniList score: `/score <anime|manga> <ID> <0-10>`."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "score"):
        return
    _, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await message.reply_text("Authorize your AniList account first with /auth.")
        return
    tokens = (message.text or message.caption or "").split()
    score = _parse_score(tokens[3]) if len(tokens) == 4 else None
    if (
        score is None
        or tokens[1].lower() not in ("anime", "manga")
        or not tokens[2].isdigit()
    ):
        await message.reply_text(_SCORE_USAGE)
        return
    info = await set_media_score(int(tokens[2]), tokens[1].upper(), score, auth_user_id)
    if not info:
        await message.reply_text("Failed to update the score. Check the ID and try again.")
        return
    await message.reply_text(_format_score_result(info))


@anibot.on_callback_query(filters.regex(pattern=r"^score(menu|set)_(.*)"))
@check_user
async def score_btn_cb(client: Client, cq: CallbackQuery):
    """Open the score keypad from a card (scoremenu_) or apply a picked score (scoreset_)."""
    parts = (cq.data or "").split("_")
    media_type, media_id, user_id = parts[1], int(parts[2]), int(parts[-1])
    if parts[0] == "scoremenu":
        keypad = _score_keypad(media_type, media_id, user_id)
        if cq.message:
            await cq.message.reply_text("Pick your score (out of 10):", reply_markup=keypad)
        await cq.answer()
        return
    auth_user_id = await _resolve_auth_user(user_id)
    info = await set_media_score(media_id, media_type, int(parts[3]), auth_user_id)
    if not info:
        await cq.answer("Failed to update the score.", show_alert=True)
        return
    await _edit_text_safe(cq, _format_score_result(info))
    await cq.answer()


_TAGS_GENRES_FLT = _command_filter("gettags", "getgenres")


@anibot.on_message(_TAGS_GENRES_FLT)
@anibot.on_edited_message(_TAGS_GENRES_FLT)
@control_user
async def list_tags_genres_cmd(client: Client, message: Message):
    """List all AniList tags (`/gettags`) or genres (`/getgenres`)."""
    chat_id = message.chat.id
    raw_text = (message.text or message.caption or "")
    command_name = _extract_command_name(raw_text)
    if command_name in ("gettags", "getgenres") and await _is_command_disabled(
        chat_id, command_name
    ):
        return
    if await _is_sfw_group(chat_id) and "nsfw" in raw_text.lower():
        await message.reply_text("No nsfw allowed here!!!")
        return
    reply_text = (
        await get_all_tags(raw_text)
        if command_name == "gettags"
        else await get_all_genres()
    )
    await message.reply_text(reply_text)


# ---------------------------------------------------------------------------
# Callback Query Handlers
# ---------------------------------------------------------------------------


@anibot.on_callback_query(filters.regex(pattern=r"^page_(.*)"))
@check_user
async def page_btn(client: Client, cq: CallbackQuery):
    """Paginate `/anilist`, `/manga`, `/character`, and `/airing` search results."""
    _, media_type, query_key, page_str, auth_str, user_str = (cq.data or "").split("_")
    chat_id = (cq.message.chat.id if cq.message else cq.from_user.id)
    if await _ensure_cached_query(media_type, query_key) is None:
        await cq.answer("Query Expired!!!\nCreate new one", show_alert=True)
        return

    page_num = int(page_str)
    is_authorized = auth_str == "True"
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id)
    group_context_id = chat_id if chat_id != display_user_id else None

    if media_type in ("ANIME", "MANGA"):
        fetcher = get_anilist if media_type == "ANIME" else get_manga
        result = await fetcher(
            query_key,
            page_num,
            auth=is_authorized,
            user=auth_user_id,
            cid=group_context_id,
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
        and await _is_sfw_group(chat_id)
        and _is_result_adult(result)
    ):
        sfw_buttons = get_btns(
            media_type,
            list_query=query_key,
            list_page=page_num,
            result=result,
            user=display_user_id,
            auth=is_authorized,
            sfw="True",
        )
        await _edit_media_safe(
            cq,
            secrets.choice(no_pic),
            "This material is marked 18+ and not allowed in this group",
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


@anibot.on_callback_query(filters.regex(pattern=r"^pgstudio_(.*)"))
@check_user
async def studio_pg_btn(client: Client, cq: CallbackQuery):
    """Paginate `/studio` search results."""
    _, page_str, query_key, auth_str, user_str = (cq.data or "").split("_")
    if await _ensure_cached_query("STUDIO", query_key) is None:
        await cq.answer("Query Expired!!!\nCreate new one", show_alert=True)
        return

    is_authorized = auth_str == "True"
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id)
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
    await _edit_text_safe(cq, result[0], reply_markup=result[1])
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"^stuani_(.*)"))
@check_user
async def studio_ani_btn(client: Client, cq: CallbackQuery):
    """Paginate anime produced by a selected studio."""
    _, page_str, studio_id_str, studio_page_str, query_key, auth_str, user_str = (
        (cq.data or "").split("_")
    )
    await _ensure_cached_query("STUDIO", query_key)
    is_authorized = auth_str == "True"
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id)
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
    await _edit_text_safe(cq, result[0], reply_markup=result[1])
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"^btn_(.*)"))
@check_user
async def anime_btn(client: Client, cq: CallbackQuery):
    """Navigate directly to an anime card by ID (Prequel / Sequel / Back)."""
    parts = (cq.data or "").split("_")
    media_id = int(parts[1])
    is_authorized = parts[2] == "True"
    display_user_id = int(parts[-1])
    auth_user_id = await _resolve_auth_user(display_user_id)
    chat_id = (cq.message.chat.id if cq.message else cq.from_user.id)

    result = await get_anime(
        {"id": media_id},
        auth=is_authorized,
        user=auth_user_id,
        cid=chat_id if chat_id != display_user_id else None,
    )
    if len(result) == 1:
        await cq.answer(result[0][:200], show_alert=True)
        return
    if await _is_sfw_group(chat_id) and _is_result_adult(result):
        await cq.answer(
            "This anime is marked 18+ and not allowed in this group",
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


@anibot.on_callback_query(filters.regex(pattern=r"^topanimu_(.*)"))
@check_user
async def top_tags_btn(client: Client, cq: CallbackQuery):
    """Paginate `/top` genre/tag rankings."""
    _, payload = (cq.data or "").split("_", 1)
    genre_or_tag, page_str, user_str = payload.rsplit("_", 2)
    chat_id = (cq.message.chat.id if cq.message else cq.from_user.id)

    sfw_group = await _is_sfw_group(chat_id)
    result = await get_top_animes(
        genre_or_tag, page=int(page_str), user=user_str, sfw=sfw_group
    )
    if len(result) == 1:
        await cq.answer(result[0], show_alert=True)
        return
    (reply_text, is_nsfw), buttons = result
    # Re-read (a cache hit) in case an admin turned the filter on during the query.
    if str(is_nsfw) == "True" and await _is_sfw_group(chat_id):
        await cq.answer("No nsfw stuff allowed in this group!!!", show_alert=True)
        return

    await _edit_text_safe(cq, reply_text, reply_markup=buttons)
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"^settogl_(.*)"))
async def nsfw_toggle_btn(client: Client, cq: CallbackQuery):
    """Toggle group NSFW filter, airing alerts, or Crunchyroll feeds."""
    parts = cq.data.split("_")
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

    keyboard = await _build_settings_keyboard(chat_id)
    await cq.answer()
    if action == "call":
        await _edit_text_safe(cq, setting_text, reply_markup=keyboard)
    else:
        await _edit_markup_safe(cq, keyboard)


@anibot.on_callback_query(filters.regex(pattern=r"^myacc_(.*)"))
@check_user
async def flex_btn(client: Client, cq: CallbackQuery):
    """Switch from `/flex` profile stats to recent user activity."""
    await cq.answer()
    parts = (cq.data or "").split("_")
    anilist_uid = int(parts[1])
    display_user_id = int(parts[-1])
    auth_user_id = await _resolve_auth_user(display_user_id)

    photo_url, caption, buttons = await get_user_activity(
        anilist_uid, user=auth_user_id, display_user=display_user_id
    )
    await _edit_media_safe(
        cq, photo_url, caption or "No recent activity found.", reply_markup=buttons
    )


@anibot.on_callback_query(filters.regex(pattern=r"^myfavs_(.*)"))
@check_user
async def list_favourites_btn(client: Client, cq: CallbackQuery):
    """Display Anime / Character / Manga favourites category menu."""
    await cq.answer()
    _, anilist_uid, has_back, display_user_str = (cq.data or "").split("_")
    rows = [
        [
            InlineKeyboardButton(
                "ANIME",
                callback_data=f"myfavqry_ANIME_{anilist_uid}_1_{has_back}_{display_user_str}",
            ),
            InlineKeyboardButton(
                "CHARACTER",
                callback_data=f"myfavqry_CHAR_{anilist_uid}_1_{has_back}_{display_user_str}",
            ),
            InlineKeyboardButton(
                "MANGA",
                callback_data=f"myfavqry_MANGA_{anilist_uid}_1_{has_back}_{display_user_str}",
            ),
        ]
    ]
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


@anibot.on_callback_query(filters.regex(pattern=r"^myfavqry_(.*)"))
@check_user
async def favourites_btn(client: Client, cq: CallbackQuery):
    """Paginate user favourites within a chosen category (ANIME / CHAR / MANGA)."""
    await cq.answer()
    _, category, anilist_uid, page_str, has_back, display_user_str = (
        (cq.data or "").split("_")
    )
    display_user_id = int(display_user_str)
    auth_user_id = await _resolve_auth_user(display_user_id)
    photo_url, caption, buttons = await get_user_favourites(
        anilist_uid,
        auth_user_id,
        category,
        page_str,
        has_back,
        display_user=display_user_id,
    )
    await _edit_media_safe(cq, photo_url, caption, reply_markup=buttons)


@anibot.on_callback_query(filters.regex(pattern=r"^getusrbc_(.*)"))
@check_user
async def get_user_back_btn(client: Client, cq: CallbackQuery):
    """Return to `/flex` user stats card from Favourites or Activity views."""
    await cq.answer()
    display_user_str = (cq.data or "").split("_")[1]
    auth_user_id = await _resolve_auth_user(display_user_str)
    result = await get_user(
        None, "flex", user=auth_user_id, display_user=display_user_str
    )
    if len(result) == 1:
        return
    photo_url, caption, buttons = result
    await _edit_media_safe(cq, photo_url, caption, reply_markup=buttons)


@anibot.on_callback_query(filters.regex(pattern=r"^fav_(.*)"))
@check_user
async def toggle_favourites_btn(
    client: Client, cq: CallbackQuery
):
    """Toggle AniList favourite status for an Anime, Manga, Character, Airing, or Studio."""
    # fav_<TYPE>_<id>_<user> from a single card (e.g. /anime), or
    # fav_<TYPE>_<id>_<query key>_<page>_<user> from a paginated search, whose
    # cached query must still exist to redraw the card afterwards.
    parts = (cq.data or "").split("_")
    media_type = parts[1]
    has_list_query = (media_type == "ANIME" and len(parts) > 4) or media_type != "ANIME"
    if (
        has_list_query
        and len(parts) >= 6
        and await _ensure_cached_query(media_type, parts[3]) is None
    ):
        await cq.answer("Query Expired!!!\nCreate new one", show_alert=True)
        return

    media_id = int(parts[2])
    display_user_id = int(parts.pop())
    auth_user_id = await _resolve_auth_user(display_user_id)
    chat_id = (cq.message.chat.id if cq.message else cq.from_user.id)

    outcome = await toggle_favourites(id_=media_id, media=media_type, user=auth_user_id)
    if outcome != "ok":
        await cq.answer("Failed to update!!!", show_alert=True)
        return
    await cq.answer("Updated", show_alert=True)

    query_key = parts[3] if len(parts) >= 5 else None
    page_num = int(parts[4]) if len(parts) >= 5 else None
    result = await _fetch_media_result(
        media_type, media_id, query_key, page_num, auth_user_id, display_user_id, chat_id
    )
    await _refresh_media_message(
        cq, media_type, result, query_key, page_num, display_user_id
    )


@anibot.on_callback_query(filters.regex(pattern=r"^(lsadd|lsupdt)_(.*)"))
@check_user
async def list_update_anilist_btn(
    client: Client, cq: CallbackQuery
):
    """Expand Add-to-List / Update-in-List button into a status selection keyboard."""
    action, tail = (cq.data or "").split("_", 1)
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
    await _edit_markup_safe(cq, InlineKeyboardMarkup(rows))
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"^browse_(.*)"))
@check_user
async def browse_btn(client: Client, cq: CallbackQuery):
    """Switch `/browse` view between Trending, Popular, and Upcoming."""
    parts = (cq.data or "").split("_")
    selected_tab = parts[1].strip("• ").lower()
    user_str = parts[-1]
    if selected_tab not in _BROWSE_TABS:
        await cq.answer()
        return

    # Skip redundant GraphQL fetch when clicking the already-active tab.
    existing_markup = cq.message.reply_markup if cq.message else None
    if existing_markup and existing_markup.inline_keyboard:
        active_label = f"• {selected_tab.capitalize()} •"
        if any(
            btn.text == active_label
            for row in existing_markup.inline_keyboard
            for btn in row
        ):
            await cq.answer()
            return

    chat_id = (cq.message.chat.id if cq.message else cq.from_user.id)
    reply_text = await _call_browse(selected_tab, chat_id)
    await _edit_text_safe(
        cq, reply_text, reply_markup=_build_browse_buttons(selected_tab, user_str)
    )
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"^(lsas|lsus|dlt)_(.*)"))
@check_user
async def update_anilist_btn(client: Client, cq: CallbackQuery):
    """Persist AniList media list status addition, update, or deletion."""
    parts = (cq.data or "").split("_")
    request_kind = parts[0]
    status_name = _LIST_STATUS_BY_CODE.get(parts[1], parts[1])
    media_type = parts[2]

    if len(parts) in (7, 8):
        key_idx = 4 if len(parts) == 7 else 5
        if await _ensure_cached_query(media_type, parts[key_idx]) is None:
            await cq.answer("Query Expired!!!\nCreate new one", show_alert=True)
            return

    media_id = int(parts[3])
    display_user_id = int(parts.pop())
    auth_user_id = await _resolve_auth_user(display_user_id)
    chat_id = (cq.message.chat.id if cq.message else cq.from_user.id)
    entry_id = None if request_kind == "lsas" else int(parts[4])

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

    if len(parts) == 6:
        query_key, page_num = parts[4], int(parts[5])
    elif len(parts) == 7:
        query_key, page_num = parts[5], int(parts[6])
    else:
        query_key, page_num = None, None

    result = await _fetch_media_result(
        media_type, media_id, query_key, page_num, auth_user_id, display_user_id, chat_id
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
    if category != "ANI" and (category != "CHAR" or action != "desc"):
        return "Invalid detail request."
    if category == "ANI" and (cq.message is None or cq.message.chat is None):
        return "Open these details from the original anime message."
    return None


def _fit_info_text(
    result_text: str, category: str, media_id: str, action: str
) -> tuple[str, list[list[InlineKeyboardButton]]]:
    """Hide spoilers and trim to caption size, adding the matching "open in PM" button."""
    buttons: list[list[InlineKeyboardButton]] = []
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
                        text="More Info",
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
    nav_row: list[InlineKeyboardButton] = []
    if last_page > 1:
        page_cb_prefix = (
            f"{cb['action']}_{cb['media_id']}_{cb['category']}{list_context}_{cb['auth_flag']}"
        )
        if char_page > 1:
            nav_row.append(
                InlineKeyboardButton(text="Prev", callback_data=f"{page_cb_prefix}_{char_page - 1}_{cb['user_id']}")
            )
        if char_page < last_page:
            nav_row.append(
                InlineKeyboardButton(text="Next", callback_data=f"{page_cb_prefix}_{char_page + 1}_{cb['user_id']}")
            )
    return nav_row, f"\n\nTotal Characters: {page_info['total']}"


def _info_back_callback(cb: dict[str, Any], list_context: str) -> str:
    """Back returns to the media card, or to the search list it was opened from."""
    if cb["list_query"] is None:
        return f"btn_{cb['media_id']}_{cb['auth_flag']}_{cb['user_id']}"
    list_media = "ANIME" if cb["category"] == "ANI" else "CHARACTER"
    return f"page_{list_media}{list_context}_{cb['auth_flag']}_{cb['user_id']}"


@anibot.on_callback_query(filters.regex(pattern=r"^(desc|ls|char)_(.*)"))
@check_user
async def additional_info_btn(client: Client, cq: CallbackQuery):
    """Display Description, Related Series list, or paginated Characters list."""
    cb = _parse_info_callback(cq.data or "")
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

    sfw = category == "ANI" and await _is_sfw_group(cq.message.chat.id)
    info_data = await get_additional_info(media_id, category, action, page=cb["char_page"], sfw=sfw)
    if info_data is None:
        await cq.answer("These details are unavailable with the group's 18+ filter on.", show_alert=True)
        return
    photo_url, result_text = info_data[0], info_data[1]
    if not result_text:
        await cq.answer(_INFO_EMPTY_NOTICES.get(action, _INFO_EMPTY_NOTICES["char"]), show_alert=True)
        return

    result_text, buttons = _fit_info_text(result_text, category, media_id, action)
    footer = ""
    if action == "char":
        nav_row, footer = _char_page_nav(info_data[2], cb, list_context)
        if nav_row:
            buttons.append(nav_row)

    caption = f"<b>{_INFO_HEADINGS.get(action, _INFO_HEADINGS['char'])}</b>:\n\n{result_text}{footer}"
    buttons.append([InlineKeyboardButton(text="Back", callback_data=_info_back_callback(cb, list_context))])
    await _edit_media_safe(
        cq, photo_url, caption, reply_markup=InlineKeyboardMarkup(buttons)
    )
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"^lsc_(.*)"))
@check_user
async def featured_in_btn(client: Client, cq: CallbackQuery):
    """Show Anime (or Manga fallback) appearances for a Character."""
    _, media_id, query_key, page_num, auth_str, user_id = (cq.data or "").split("_")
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
        cq, photo_url, caption, reply_markup=InlineKeyboardMarkup(buttons)
    )
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"^lsc(a|m)_(.*)"))
@check_user
async def featured_in_switch_btn(
    client: Client, cq: CallbackQuery
):
    """Paginate or switch between Anime and Manga appearances for a Character."""
    mode, media_id, req_page_str, query_key, page_num, auth_str, user_id = (
        (cq.data or "").split("_")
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
        cq, photo_url, caption, reply_markup=InlineKeyboardMarkup(buttons)
    )
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"^headlines_(.*)"))
async def headlines_btn(client: Client, cq: CallbackQuery):
    """Toggle LiveChart and MyAnimeList news headline feeds for a group."""
    _, action, chat_id_str = cq.data.split("_")
    chat_id = int(chat_id_str)
    if not await _require_callback_admin(client, cq, chat_id):
        return

    if action == "lchd":
        if await HEADLINES_GROUPS.find_one({"_id": chat_id}):
            await HEADLINES_GROUPS.find_one_and_delete({"_id": chat_id})
        else:
            await HEADLINES_GROUPS.insert_one({"_id": chat_id})
    elif action == "malhd":
        if await MAL_HEADLINES_GROUPS.find_one({"_id": chat_id}):
            await MAL_HEADLINES_GROUPS.find_one_and_delete({"_id": chat_id})
        else:
            await MAL_HEADLINES_GROUPS.insert_one({"_id": chat_id})

    livechart_label = (
        "LiveChart: ON" if await HEADLINES_GROUPS.find_one({"_id": chat_id}) else "LiveChart: OFF"
    )
    mal_label = (
        "MyAnimeList: ON"
        if await MAL_HEADLINES_GROUPS.find_one({"_id": chat_id})
        else "MyAnimeList: OFF"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text=livechart_label, callback_data=f"headlines_lchd_{chat_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text=mal_label, callback_data=f"headlines_malhd_{chat_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="Back", callback_data=f"settogl_call_{chat_id}"
                )
            ],
        ]
    )
    await _edit_text_safe(cq, headlines_text, reply_markup=keyboard)
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"^cui_(.*)"))
async def change_ui_btn(client: Client, cq: CallbackQuery):
    """Configure bullet symbol and label text case for group anime/manga cards."""
    _, selected_option, chat_id_str = (cq.data or "").split("_")
    chat_id = int(chat_id_str)
    if not await _require_callback_admin(client, cq, chat_id):
        return
    await cq.answer()

    existing_ui = await GROUP_UI_COLL.find_one({"_id": chat_id})
    if selected_option in ("Caps", "UPPER"):
        if existing_ui:
            await GROUP_UI_COLL.update_one({"_id": chat_id}, {"$set": {"cs": selected_option}})
        else:
            await GROUP_UI_COLL.insert_one({"_id": chat_id, "bl": "➤", "cs": selected_option})
    elif selected_option != "call":
        bullet_value = None if selected_option == "None" else selected_option
        if existing_ui:
            await GROUP_UI_COLL.update_one({"_id": chat_id}, {"$set": {"bl": bullet_value}})
        else:
            await GROUP_UI_COLL.insert_one({"_id": chat_id, "bl": bullet_value, "cs": "UPPER"})

    updated_ui = await GROUP_UI_COLL.find_one({"_id": chat_id})
    current_bullet = updated_ui["bl"] if updated_ui else "➤"
    current_case = updated_ui["cs"] if updated_ui else "UPPER"

    rows: list[list[InlineKeyboardButton]] = []
    current_row: list[InlineKeyboardButton] = []
    for bullet in BULLETS:
        current_row.append(
            InlineKeyboardButton(
                text=bullet, callback_data=f"cui_{bullet}_{chat_id}"
            )
        )
        if len(current_row) == 3:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)

    rows.append(
        [
            InlineKeyboardButton(text="Caps", callback_data=f"cui_Caps_{chat_id}"),
            InlineKeyboardButton(text="UPPER", callback_data=f"cui_UPPER_{chat_id}"),
        ]
    )
    rows.append(
        [InlineKeyboardButton(text="Back", callback_data=f"settogl_call_{chat_id}")]
    )

    status_text = (
        f"Selected bullet in this group: {current_bullet}\n"
        f"Selected text case in this group: {current_case}"
    )
    await _edit_text_safe(cq, status_text, reply_markup=InlineKeyboardMarkup(rows))


# ---------------------------------------------------------------------------
# Archive & Staff Commands
# ---------------------------------------------------------------------------


def _archive_buttons(
    season_name: str, year: int, page: int, has_next: bool, user_id: int
) -> InlineKeyboardMarkup:
    nav_row: list[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(
            InlineKeyboardButton(
                "Prev", callback_data=f"arch_{season_name}_{year}_{page - 1}_{user_id}"
            )
        )
    if has_next and page < 5:
        nav_row.append(
            InlineKeyboardButton(
                "Next", callback_data=f"arch_{season_name}_{year}_{page + 1}_{user_id}"
            )
        )
    seasons_row = [
        InlineKeyboardButton(
            f"• {item.title()} •" if item == season_name else item.title(),
            callback_data=f"arch_{item}_{year}_1_{user_id}",
        )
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
    if nav_row:
        rows.append(nav_row)
    rows.append(seasons_row)
    rows.append(years_row)
    return InlineKeyboardMarkup(rows)


_ARCHIVE_FLT = _command_filter("archive")


@anibot.on_message(_ARCHIVE_FLT)
@anibot.on_edited_message(_ARCHIVE_FLT)
@control_user
async def archive_cmd(client: Client, message: Message):
    """Browse seasonal anime archive by season and year."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "archive"):
        return
    user_id = extract_user_id(message)
    tokens = (message.text or message.caption or "").split()[1:]
    season_arg, year_arg = get_current_season()
    for token in tokens:
        upper_token = token.upper()
        if upper_token in _SEASONS:
            season_arg = upper_token
        elif token.isdigit() and 1940 <= int(token) <= 2100:
            year_arg = int(token)

    is_sfw = await _is_sfw_group(chat_id)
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
        bool((page_info or {}).get("hasNextPage")),
        user_id,
    )
    await message.reply_text(
        archive_text,
        reply_markup=buttons,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@anibot.on_callback_query(filters.regex(pattern=r"^arch_(.*)"))
@check_user
async def archive_cb(client: Client, cq: CallbackQuery):
    """Paginate or switch seasons within `/archive` results."""
    _, season_name, year_str, page_str, user_str = (cq.data or "").split("_")
    chat_id = (cq.message.chat.id if cq.message else cq.from_user.id)
    year_val = int(year_str)
    page_val = int(page_str)
    is_sfw = await _is_sfw_group(chat_id)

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
        bool((page_info or {}).get("hasNextPage")),
        int(user_str),
    )
    await _edit_text_safe(
        cq, archive_text, reply_markup=buttons, disable_web_page_preview=True
    )
    await cq.answer()


def _staff_buttons(
    query_key: str,
    active_view: str,
    page: int,
    has_next: bool,
    site_url: str | None,
    user_id: int,
) -> InlineKeyboardMarkup:
    tab_specs = (
        ("info", "Info"),
        ("media", "Media"),
        ("char", "Characters"),
    )
    tabs_row = [
        InlineKeyboardButton(
            f"• {label} •" if view_key == active_view else label,
            callback_data=f"stf_{view_key}_{query_key}_{page}_{user_id}",
        )
        for view_key, label in tab_specs
    ]
    rows = [tabs_row]
    nav_row: list[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(
            InlineKeyboardButton(
                "Prev", callback_data=f"stf_info_{query_key}_{page - 1}_{user_id}"
            )
        )
    if has_next:
        nav_row.append(
            InlineKeyboardButton(
                "Next", callback_data=f"stf_info_{query_key}_{page + 1}_{user_id}"
            )
        )
    if nav_row:
        rows.append(nav_row)
    if site_url:
        rows.append([InlineKeyboardButton("More Info", url=site_url)])
    return InlineKeyboardMarkup(rows)


_STAFF_FLT = _command_filter("staff")


@anibot.on_message(_STAFF_FLT)
@anibot.on_edited_message(_STAFF_FLT)
@control_user
async def staff_cmd(client: Client, message: Message):
    """Lookup anime/manga staff and voice actors via AniList."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "staff"):
        return
    user_id = extract_user_id(message)
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await message.reply_text(
            "Please provide a staff/VA name or AniList ID.\n"
            "Example: `/staff Kenjiro Tsuda`"
        )
        return

    search_query = parts[1].strip()
    staff_data = await get_staff(search_query, page=1)
    if not staff_data:
        await message.reply_text("No staff member found for that query.")
        return

    query_key = await _store_query("STAFF", search_query)
    buttons = _staff_buttons(
        query_key,
        "info",
        1,
        bool((staff_data.get("page_info") or {}).get("hasNextPage")),
        staff_data.get("siteUrl"),
        user_id,
    )
    if staff_data.get("image"):
        await _reply_photo_safe(
            message, staff_data["image"], staff_data["caption"][:1024], reply_markup=buttons
        )
    else:
        await message.reply_text(
            staff_data["caption"][:4096],
            reply_markup=buttons,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


@anibot.on_callback_query(filters.regex(pattern=r"^stf_(.*)"))
@check_user
async def staff_cb(client: Client, cq: CallbackQuery):
    """Switch tabs (Info / Media / Characters) or paginate `/staff` results."""
    _, view_name, query_key, page_str, user_str = (cq.data or "").split("_")
    search_query = await _ensure_cached_query("STAFF", query_key)
    if not search_query:
        await cq.answer("Query expired, please search again.", show_alert=True)
        return

    page_val = int(page_str)
    staff_data = await get_staff(search_query, page=page_val)
    if not staff_data:
        await cq.answer("No data found.", show_alert=True)
        return

    view_text = (
        staff_data["media_text"]
        if view_name == "media"
        else staff_data["char_text"]
        if view_name == "char"
        else staff_data["caption"]
    )
    buttons = _staff_buttons(
        query_key,
        view_name,
        page_val,
        bool((staff_data.get("page_info") or {}).get("hasNextPage")),
        staff_data.get("siteUrl"),
        int(user_str),
    )
    view_parse_mode = ParseMode.HTML if view_name in ("media", "char") else None
    if cq.message and cq.message.photo:
        if staff_data.get("image"):
            await _edit_media_safe(
                cq,
                staff_data["image"],
                view_text[:1024],
                reply_markup=buttons,
                parse_mode=view_parse_mode,
            )
        else:
            await _edit_caption_safe(cq, view_text[:1024], reply_markup=buttons)
    else:
        await _edit_text_safe(
            cq,
            view_text[:4096],
            reply_markup=buttons,
            disable_web_page_preview=True,
            parse_mode=view_parse_mode,
        )
    await cq.answer()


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


_PROGRESS_FLT = _command_filter("progress")


@anibot.on_message(_PROGRESS_FLT)
@anibot.on_edited_message(_PROGRESS_FLT)
@control_user
async def progress_cmd(client: Client, message: Message):
    """Update episodes watched or chapters read: `/progress <anime|manga> <ID> <num>`."""
    chat_id = message.chat.id
    if await _is_command_disabled(chat_id, "progress"):
        return

    display_user_id, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await message.reply_text("Authorize your AniList account first with /auth.")
        return

    tokens = (message.text or message.caption or "").split()
    if (
        len(tokens) != 4
        or tokens[1].lower() not in ("anime", "manga")
        or not tokens[2].isdigit()
        or not tokens[3].lstrip("-").isdigit()
    ):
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


@anibot.on_callback_query(filters.regex(pattern=r"^progmenu_(.*)"))
@check_user
async def progress_menu_cb(client: Client, cq: CallbackQuery):
    """Open interactive +/- progress panel from an Anime or Manga card."""
    _, media_type, media_id_str, user_str = (cq.data or "").split("_")
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id)
    media_id = int(media_id_str)

    progress_info = await get_media_progress(media_id, media_type, auth_user_id)
    if not progress_info:
        await cq.answer("Could not load progress info.", show_alert=True)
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


@anibot.on_callback_query(filters.regex(pattern=r"^prog(apply|close)?_(.*)"))
@check_user
async def progress_btn_cb(client: Client, cq: CallbackQuery):
    """Adjust pending progress locally, apply a single AniList mutation, or close."""
    data = (cq.data or "")
    if data.startswith("progclose_"):
        if cq.message:
            try:
                await cq.message.delete()
            except RPCError:
                pass
        else:
            await _edit_text_safe(cq, "Closed.")
        await cq.answer()
        return

    if data.startswith("progapply_"):
        _, media_type, media_id_str, new_prog_str, user_str = data.split("_")
        auth_user_id = await _resolve_auth_user(int(user_str))
        progress_info = await update_media_progress(
            int(media_id_str), media_type, int(new_prog_str), auth_user_id
        )
        if not progress_info:
            await cq.answer("Failed to update progress.", show_alert=True)
            return
        if cq.message:
            try:
                await cq.message.delete()
            except RPCError:
                pass
        else:
            await _edit_text_safe(cq, f"Saved: {progress_info['progress']}")
        await cq.answer(f"Saved: {progress_info['progress']}")
        return

    _, media_type, media_id_str, new_prog_str, user_str = data.split("_")
    display_user_id = int(user_str)
    media_id = int(media_id_str)
    pending_prog = int(new_prog_str)
    existing_text = (cq.message.text if cq.message else "") or ""
    view = _pending_progress_view(existing_text, pending_prog) if existing_text else None
    if view is None:
        auth_user_id = await _resolve_auth_user(display_user_id)
        progress_info = await get_media_progress(media_id, media_type, auth_user_id)
        if not progress_info:
            await cq.answer("Could not load progress info.", show_alert=True)
            return
        limit = progress_limit(progress_info)
        if limit is not None:
            pending_prog = min(pending_prog, limit)
        view = (_format_progress_text({**progress_info, "progress": pending_prog}), limit)
    updated_text, limit = view
    buttons = get_progress_buttons(
        media_type, media_id, pending_prog, limit, display_user_id
    )
    await _edit_text_safe(cq, updated_text, reply_markup=buttons)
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
        content = InputTextMessageContent()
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
) -> InlineQueryResultArticle:
    """Build `InlineQueryResultArticle` compatible with Kurigram, Pyrogram v2, and offline test stubs."""
    content = _make_inline_text_content(html_text[:4096])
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
        article = InlineQueryResultArticle()
        for key, val in kwargs.items():
            setattr(article, key, val)
        return article
    return InlineQueryResultArticle(**kwargs)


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


def _media_inline_article(item: dict, media_type: str, bot_handle: str) -> InlineQueryResultArticle:
    """Build one inline result card for an anime or manga search hit."""
    media_id = item.get("id")
    titles = item.get("title") or {}
    romaji = titles.get("romaji") or titles.get("english") or "Unknown"
    english = titles.get("english")
    native = titles.get("native")
    flag = country_to_flag(item.get("countryOfOrigin"))
    fmt = item.get("format") or "N/A"
    status = item.get("status") or "N/A"
    score = f"{item['averageScore']}%" if item.get("averageScore") is not None else "N/A"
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

    btn_row = _inline_link_row(
        _media_deep_link(bot_handle, media_id, media_type), "View in Bot", item.get("siteUrl")
    )
    return _make_inline_article(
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

    btn_row = _inline_link_row(
        f"https://t.me/{bot_handle}?start=des_CHAR_{char_id}_desc" if bot_handle and char_id else None,
        "Description",
        char_item.get("siteUrl"),
    )

    return _make_inline_article(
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
    credit_lines: list[str] = []
    for edge in ((person.get("staffMedia") or {}).get("edges")) or []:
        node = (edge or {}).get("node") or {}
        if node.get("isAdult"):
            continue
        romaji = (node.get("title") or {}).get("romaji")
        if romaji:
            credit_lines.append(f"{romaji} ({edge.get('staffRole') or 'Staff'})")
    voiced = [
        char_name
        for edge in ((person.get("characters") or {}).get("edges")) or []
        if (char_name := (((edge or {}).get("node") or {}).get("name") or {}).get("full"))
    ]
    return credit_lines, voiced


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

    lines = [_inline_heading(image_url, full_name)]
    if native_name:
        lines.append(f"<code>{html.escape(native_name)}</code>")
    lines.append(f"<b>ID:</b> <code>{staff_id}</code>")
    if occupations:
        lines.append(f"<b>Occupations:</b> <code>{html.escape(', '.join(occupations[:4]))}</code>")
    if person.get("age"):
        lines.append(f"<b>Age:</b> <code>{person['age']}</code>")
    for label, field in (("Gender", "gender"), ("Hometown", "homeTown")):
        if person.get(field):
            lines.append(f"<b>{label}:</b> <code>{html.escape(str(person[field]))}</code>")
    if credit_lines:
        lines.append(f"<b>Credits:</b> <code>{html.escape(', '.join(credit_lines[:3]))}</code>")
    if voiced:
        lines.append(f"<b>Roles:</b> <code>{html.escape(', '.join(voiced[:4]))}</code>")
    if bio:
        lines.append(f"\n<i>{bio}</i>")

    if occupations:
        popup_desc = ", ".join(occupations)
    elif voiced:
        popup_desc = ", ".join(voiced[:3])
    else:
        popup_desc = f"Staff ID: {staff_id}"
    return _make_inline_article(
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
    profile_url = (
        f"https://anilist.co/user/{anilist_uid}"
        if anilist_uid is not None
        else f"https://anilist.co/user/{username}"
    )
    if isinstance(orig_markup, InlineKeyboardMarkup):
        for row in orig_markup.inline_keyboard:
            for btn in row:
                if getattr(btn, "url", None):
                    profile_url = btn.url

    html_body = (
        f'<a href="{html.escape(card_url, quote=True)}">&#8203;</a>'
        f"<b>{html.escape(heading_label)}</b>\n\n"
        f"{_markdown_stats_to_html(stats_md)}"
    )
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Profile", url=profile_url)]])
    return [
        _make_inline_article(
            article_id=f"{mode}_{anilist_uid or 'card'}",
            title=heading_label,
            description="Share AniList Anime & Manga statistics card",
            html_text=html_body,
            thumb_url=card_url,
            reply_markup=markup,
        )
    ]


@anibot.on_inline_query()
async def inline_cmd(client: Client, inline_query: InlineQuery):
    """Handle Telegram inline search across anime, manga, character, staff, flex, and user."""
    caller_id = inline_query.from_user.id if inline_query.from_user else 0
    if caller_id and (is_inline_throttled(caller_id) or await is_user_ignored(caller_id)):
        try:
            await inline_query.answer(results=[], cache_time=5, is_personal=True)
        except (QueryIdInvalid, RPCError):
            pass
        return

    mode, search_arg = _parse_inline_query(inline_query.query or "")
    is_personal = mode == "flex"
    cache_time = 0 if is_personal else 15

    try:
        if mode == "empty":
            articles = _inline_usage_articles()
            cache_time = 5
        elif mode in ("anime", "manga", "character", "staff", "user") and not search_arg:
            example_map = {
                "anime": "anime Frieren",
                "manga": "manga Berserk",
                "character": "character Nezuko",
                "staff": "staff Kenjiro Tsuda",
                "user": "user Lostb053",
            }
            articles = _inline_notice_article(
                f"usage_{mode}",
                f"Type a query after '{mode}'",
                f"Example: {example_map[mode]}",
                f"Usage: <code>{html.escape(example_map[mode])}</code>",
            )
            cache_time = 5
        elif mode == "anime":
            articles = await _inline_search_media(search_arg, "ANIME")
        elif mode == "manga":
            articles = await _inline_search_media(search_arg, "MANGA")
        elif mode == "character":
            articles = await _inline_search_character(search_arg)
        elif mode == "staff":
            articles = await _inline_search_staff(search_arg)
        else:
            articles = await _inline_user_card(mode, search_arg, caller_id)
    except (TimeoutError, aiohttp.ClientError, ValueError, KeyError, TypeError):
        articles = _inline_notice_article(
            "inline_error",
            "AniList temporarily unavailable",
            "Could not fetch results from AniList. Please try again.",
            "AniList API is temporarily unreachable. Please retry in a moment.",
        )
        cache_time = 2

    try:
        await inline_query.answer(
            results=articles,
            cache_time=cache_time,
            is_personal=is_personal,
        )
    except (QueryIdInvalid, RPCError):
        pass
