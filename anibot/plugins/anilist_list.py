"""AniList favourite toggling and media-list status add/update/delete callbacks."""

import asyncio
import contextlib
import functools
from collections.abc import Awaitable, Callable

from pyrogram import Client
from pyrogram.errors import FloodWait
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from ..utils import rich
from ..utils.data_parser import toggle_favourites, update_anilist
from ..utils.helper import callback_text, on_button
from ..utils.tg import edit_markup_safe
from .anilist_common import (
    _LIST_STATUS_BY_CODE,
    _LIST_STATUSES,
    _QUERY_EXPIRED,
    _ensure_cached_query,
    _fetch_media_result,
    _open_card_picker,
    _refresh_media_message,
    _resolve_auth_user,
    _with_header,
)
from .anilist_staff import _show_staff_view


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
