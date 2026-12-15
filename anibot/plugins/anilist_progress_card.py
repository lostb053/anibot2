"""Progress panel formatting, picker construction, and saved-card redraw helpers."""

import re
import secrets

from pyrogram.types import CallbackQuery, InlineKeyboardMarkup

from ..utils import rich
from ..utils.buttons import get_auth_btns, get_progress_buttons
from ..utils.data_parser import (
    get_anilist,
    get_anime,
    get_manga,
    progress_limit,
)
from ..utils.helper import is_sfw_chat
from ..utils.tg import no_pic
from .anilist_common import (
    _NSFW_MEDIA,
    _card_picker_state,
    _edit_media_safe,
    _iter_buttons,
    _resolve_auth_user,
    _with_header,
)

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
