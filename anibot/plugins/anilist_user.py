"""AniList user profile, activity, favourites, score, progress, and media-list status handlers."""

import asyncio
import contextlib
import functools
import re
import secrets
import time
from collections.abc import Awaitable, Callable

from pyrogram import Client
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..utils import rich
from ..utils.buttons import get_auth_btns, get_progress_buttons
from ..utils.data_parser import (
    get_anilist,
    get_anime,
    get_manga,
    get_media_progress,
    get_user,
    get_user_activity,
    get_user_favourites,
    progress_limit,
    set_media_score,
    toggle_favourites,
    update_anilist,
    update_media_progress,
)
from ..utils.helper import (
    callback_text,
    is_int_text,
    is_sfw_chat,
    matched_command,
    on_button,
    on_command,
    resolve_users,
)
from ..utils.tg import edit_markup_safe, edit_text_safe, no_pic, reply_temp
from .anilist_common import (
    _LIST_STATUS_BY_CODE,
    _LIST_STATUSES,
    _NSFW_MEDIA,
    _PROGRESS_LOAD_FAILED,
    _QUERY_EXPIRED,
    _card_picker_state,
    _close_card_picker,
    _edit_media_safe,
    _ensure_cached_query,
    _extract_anilist_uid_from_card_url,
    _extract_command_name,
    _fetch_media_result,
    _is_media_ref,
    _is_user_authorized,
    _iter_buttons,
    _open_card_picker,
    _picker_key,
    _picker_lock,
    _refresh_media_message,
    _reply_auth_required,
    _reply_photo_safe,
    _resolve_auth_user,
    _restore_card_picker,
    _with_header,
)
from .anilist_extras import _show_staff_view

# ---------------------------------------------------------------------------
# User profile, activity, and favourites browsing
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Scores (/score and in-card keypad)
# ---------------------------------------------------------------------------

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
        # Alerts are capped at 200 characters; the score is already saved, so never fail here.
        alert = _format_score_result(info).replace("**", "").replace("`", "")
        await cq.answer(alert if len(alert) <= 200 else alert[:197] + "...", show_alert=True)
        return
    await edit_text_safe(cq, _format_score_result(info))
    await cq.answer()


# ---------------------------------------------------------------------------
# Favourite toggling and media-list status add/update/delete
# ---------------------------------------------------------------------------


async def _fav_query_expired(media_type: str, parts: list[str]) -> bool:
    """True when a favourite button from a paginated search lost its cached query."""
    has_list_query = (media_type == "ANIME" and len(parts) > 4) or media_type != "ANIME"
    return bool(
        has_list_query
        and len(parts) >= 6
        and await _ensure_cached_query(media_type, parts[3]) is None
    )


async def _redraw_favourited(
    cq: CallbackQuery,
    media_type: str,
    media_id: int,
    query_key: str | None,
    page_num: int | None,
    auth_user_id: int,
    display_user_id: int,
) -> None:
    """Redraw the card whose favourite button was pressed (a staff card only from a search)."""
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


async def _retry_once_after_flood(redraw: Callable[[], Awaitable[None]]) -> None:
    """Run `redraw`, waiting out one FloodWait and trying again (a second one is dropped)."""
    try:
        await redraw()
    except FloodWait as exc:
        await asyncio.sleep(int(getattr(exc, "value", 5)) + 1)
        with contextlib.suppress(FloodWait):
            await redraw()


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
    if await _fav_query_expired(media_type, parts):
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

    query_key, page_num = (parts[3], int(parts[4])) if len(parts) >= 5 else (None, None)
    # The toggle is already saved. A FloodWait escaping here would make the handler
    # wrapper rerun the whole callback and toggle the favourite back, so retry
    # only the redraw.
    await _retry_once_after_flood(
        functools.partial(
            _redraw_favourited, cq, media_type, media_id, query_key, page_num, auth_user_id, display_user_id
        )
    )


def _status_rows(prefix: str, tail: str) -> list[list[InlineKeyboardButton]]:
    """The list status buttons, three per row."""
    buttons = [
        InlineKeyboardButton(text=status_label, callback_data=f"{prefix}_{status_code}_{tail}")
        for status_code, status_label in _LIST_STATUSES
    ]
    return [buttons[i : i + 3] for i in range(0, len(buttons), 3)]


@on_button(r"^(lsadd|lsupdt)_(.*)")
async def list_update_anilist_btn(
    _client: Client, cq: CallbackQuery
):
    """Expand Add-to-List / Update-in-List button into a status selection keyboard."""
    action, tail = callback_text(cq).split("_", 1)
    prefix = "lsas" if action == "lsadd" else "lsus"

    rows = _status_rows(prefix, tail)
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


# ---------------------------------------------------------------------------
# Progress command (/progress) and interactive progress picker
# ---------------------------------------------------------------------------

_PROGRESS_LINE_RE = re.compile(
    r"^(?:Episodes|Chapters):\s*\d+\s*/\s*(\d+|\?)(?:\s*\((\d+) aired\))?", re.MULTILINE
)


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
    if len(tokens) != 4 or not _is_media_ref(tokens) or not is_int_text(tokens[3], signed=True):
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


async def _apply_progress(cq: CallbackQuery, data: str) -> None:
    """`progapply_...`: save the pending progress to AniList and show it on the card."""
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


async def _fresh_progress_view(
    cq: CallbackQuery, media_type: str, media_id: int, pending_prog: int, display_user_id: int
) -> tuple[str, int | None, int] | None:
    """(picker text, progress limit, pending progress capped at it) from AniList; None if it failed."""
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    progress_info = await get_media_progress(media_id, media_type, auth_user_id)
    if not progress_info:
        return None
    limit = progress_limit(progress_info)
    if limit is not None:
        pending_prog = min(pending_prog, limit)
    return _format_progress_text({**progress_info, "progress": pending_prog}), limit, pending_prog


async def _step_progress(cq: CallbackQuery, data: str) -> None:
    """`prog_...`: change the pending progress shown in the picker (nothing is saved yet)."""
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
        fresh = await _fresh_progress_view(cq, media_type, media_id, pending_prog, display_user_id)
        if fresh is None:
            await cq.answer(_PROGRESS_LOAD_FAILED, show_alert=True)
            return
        updated_text, limit, pending_prog = fresh
    else:
        updated_text, limit = view
    buttons = get_progress_buttons(
        media_type, media_id, pending_prog, limit, display_user_id
    )
    await edit_text_safe(cq, updated_text, reply_markup=buttons)
    await cq.answer(f"Pending: {pending_prog}")


@on_button(r"^prog(apply|close)?_(.*)")
async def progress_btn_cb(_client: Client, cq: CallbackQuery):
    """Adjust pending progress locally, apply a single AniList mutation, or close."""
    data = callback_text(cq)
    if data.startswith("progclose_"):
        await _close_progress_picker(cq, "Closed.")
        await cq.answer()
    elif data.startswith("progapply_"):
        await _apply_progress(cq, data)
    else:
        await _step_progress(cq, data)
