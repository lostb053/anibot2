"""AniList user profile, activity, favourites, score, and media-list status handlers."""

import asyncio
import contextlib
import functools
import time
from collections.abc import Awaitable, Callable

from pyrogram import Client
from pyrogram.errors import FloodWait
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..utils import rich
from ..utils.data_parser import (
    get_user,
    get_user_activity,
    get_user_favourites,
    set_media_score,
    toggle_favourites,
    update_anilist,
)
from ..utils.helper import (
    callback_text,
    matched_command,
    on_button,
    on_command,
    resolve_users,
)
from ..utils.tg import edit_markup_safe, edit_text_safe, reply_temp
from .anilist_common import (
    _LIST_STATUS_BY_CODE,
    _LIST_STATUSES,
    _QUERY_EXPIRED,
    _close_card_picker,
    _edit_media_safe,
    _ensure_cached_query,
    _extract_anilist_uid_from_card_url,
    _extract_command_name,
    _fetch_media_result,
    _is_media_ref,
    _is_user_authorized,
    _open_card_picker,
    _refresh_media_message,
    _reply_auth_required,
    _reply_photo_safe,
    _resolve_auth_user,
    _with_header,
)
from .anilist_progress import _redraw_saved_card
from .anilist_staff import _show_staff_view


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
