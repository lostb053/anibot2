"""Shared state and helpers of the AniList plugins: guards, query cache, safe media sends and card pickers."""

import asyncio
import contextlib
import secrets
from collections.abc import Awaitable, Callable
from typing import Any, TypeGuard, cast

from pymongo.errors import DuplicateKeyError
from pyrogram import Client
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import (
    CallbackQuery,
    DisabledButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)

from .. import BOT_NAME, OWNER, TRIGGERS, anibot
from ..utils import rich
from ..utils.buttons import get_btns
from ..utils.data_parser import (
    AIRING_DB,
    ANIME_DB,
    ARCHIVE_DB,
    CHAR_DB,
    MANGA_DB,
    STAFF_DB,
    STUDIO_DB,
    card_extras_for,
    get_airing,
    get_anilist,
    get_anime,
    get_browse,
    get_character,
    get_manga,
    get_studios,
    is_adult_card_image,
)
from ..utils.db import get_collection
from ..utils.helper import (
    AUTH_USERS,
    SFW_GROUPS,
    BoundedDict,
    cache_delete,
    cache_get,
    cache_set,
    chat_id_of,
    clog,
    get_user_from_channel,
    is_int_text,
    is_sfw_chat,
    is_user_ignored,
    nsfw_spoiler,
    rand_key,
    resolve_users,
    spoiler_nsfw_chat,
)
from ..utils.pic_cache import PIC_LS
from ..utils.tg import (
    URL_MEDIA_ERRORS,
    failed_pic,
    no_pic,
    normalize_markup,
    reply_temp,
    tab_button,
)
from .livechartme import AIRING_GROUPS, CRUNCHY_GROUPS

# Tokens waiting for the user to confirm which AniList account to link (10-minute TTL).
OAUTH_PENDING_LINKS = get_collection("OAUTH_PENDING_LINKS")

CHAT_OWNER = ChatMemberStatus.OWNER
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


async def _edit_rich_card(
    callback_query: CallbackQuery,
    photo_url: str | None,
    resolved_photo: str,
    caption: str,
    markup,
    parse_mode: ParseMode | None,
    with_extras: bool,
) -> None:
    """Redraw a rich card (see `_edit_media_safe`)."""
    key = _picker_key(callback_query)
    has_photo = _has_photo(photo_url)
    layouts = await rich.card_layouts(
        resolved_photo if has_photo else None,
        caption,
        parse_mode=parse_mode,
        fallback_photo=failed_pic if has_photo else None,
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


async def _edit_photo_card(
    callback_query: CallbackQuery,
    photo_url: str | None,
    resolved_photo: str,
    caption: str,
    markup,
    parse_mode: ParseMode | None,
) -> bool:
    """Swap a photo card's picture and caption; True when the requested photo was shown."""
    media_kwargs: dict[str, Any] = {
        "caption": caption[:1024],
        "has_spoiler": await _card_spoiler(callback_query, photo_url),
    }
    if parse_mode is not None:
        media_kwargs["parse_mode"] = parse_mode
    try:
        await callback_query.edit_message_media(
            InputMediaPhoto(resolved_photo, **media_kwargs),
            reply_markup=markup,
        )
        return True
    except MessageNotModified:
        return False
    except URL_MEDIA_ERRORS:
        await clog("ANIBOT", str(photo_url), "LINK", cq=callback_query)
    with contextlib.suppress(MessageNotModified):
        await callback_query.edit_message_media(
            InputMediaPhoto(failed_pic, **media_kwargs),
            reply_markup=markup,
        )
    return False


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
        await _edit_rich_card(
            callback_query, photo_url, resolved_photo, caption, markup, parse_mode, with_extras
        )
        shown = True
    else:
        shown = await _edit_photo_card(callback_query, photo_url, resolved_photo, caption, markup, parse_mode)
    if track_cache and shown:
        _track_pic_url(resolved_photo)


async def _mark_group_on(collection, chat_id: int) -> None:
    """Add the group's `{_id: chat_id}` marker; a double tap that already added it is fine."""
    with contextlib.suppress(DuplicateKeyError):
        await collection.insert_one({"_id": chat_id})


def _is_result_adult(result: tuple | list) -> bool:
    """Check adult flag on a parsed media result tuple without mutating `result[2]`."""
    return len(result) > 2 and bool(result[2]) and str(result[2][-1]) == "True"


async def _require_callback_admin(
    client: Client, callback_query: CallbackQuery, chat_id: int
) -> bool:
    """Verify the callback clicker is a bot OWNER or group admin/owner. Banned users are ignored."""
    if not callback_query.from_user:
        await callback_query.answer()
        return False
    clicker_id = callback_query.from_user.id
    if await is_user_ignored(clicker_id):
        return False  # same as check_user: no answer at all for a banned user
    if clicker_id in OWNER:
        return True
    try:
        member = await client.get_chat_member(int(chat_id), clicker_id)
    except FloodWait:
        raise
    except RPCError:  # not a member, or the bot can no longer see the group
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


def _search_fetcher(media_type: str) -> Callable[..., Awaitable[Any]]:
    """The search function for `/anilist`, `/manga`, `/character` or `/airing` results."""
    if media_type in ("ANIME", "MANGA"):
        return get_anilist if media_type == "ANIME" else get_manga
    return get_character if media_type == "CHARACTER" else get_airing


async def _hides_adult_result(filterable: bool, chat_id: int, result) -> bool:
    """True when `result` is 18+, this chat filters 18+, and the command filters at all."""
    return filterable and await is_sfw_chat(chat_id) and _is_result_adult(result)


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

    result = await _search_fetcher(media_type)(query_key, 1, auth=is_authorized, user=auth_user_id)
    if len(result) == 1:
        await reply_temp(message, result[0])
        return

    hide_adult = await _hides_adult_result(sfw_caption is not None, chat_id, result)
    buttons = get_btns(
        media_type,
        list_query=query_key,
        list_page=1,
        user=display_user_id,
        result=result,
        auth=is_authorized,
        **({"hide_adult": True} if hide_adult else {}),
    )
    if hide_adult and sfw_caption is not None:  # hide_adult implies a caption was given
        await _reply_photo_safe(message, secrets.choice(no_pic), sfw_caption, reply_markup=buttons)
        return

    photo_url, caption = _extract_media_photo_and_caption(media_type, result)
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


async def _hid_adult_card(
    callback_query: CallbackQuery,
    media_type: str,
    result: tuple | list,
    query_key: str | None,
    page: int | None,
    display_user_id: int,
) -> bool:
    """True when an 18+ card must not be redrawn here: it was swapped for the notice (in a
    filtered chat) or skipped (no message, so no chat policy to check)."""
    if media_type not in ("ANIME", "MANGA", "AIRING") or not _is_result_adult(result):
        return False
    # Without the message, there is no destination chat policy to check.
    if not callback_query.message:
        return True
    if not await is_sfw_chat(callback_query.message.chat.id):
        return False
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
    return True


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
    if await _hid_adult_card(callback_query, media_type, result, query_key, page, display_user_id):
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
    await cache_delete(_picker_cache_key(key))


def _iter_buttons(markup: Any):
    """Every button of an inline keyboard `markup`, row by row."""
    for row in markup.inline_keyboard:
        yield from row


def _is_media_ref(tokens: list[str]) -> bool:
    """`tokens[1:3]` name a media type and a numeric AniList ID (`anime 154587`)."""
    return tokens[1].lower() in ("anime", "manga") and is_int_text(tokens[2])
