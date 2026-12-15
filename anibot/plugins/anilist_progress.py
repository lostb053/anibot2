"""AniList /progress command and interactive in-card / standalone progress picker callbacks."""

import contextlib
import re
import secrets

from pyrogram import Client
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..utils import rich
from ..utils.buttons import get_auth_btns, get_progress_buttons
from ..utils.data_parser import (
    get_anilist,
    get_anime,
    get_manga,
    get_media_progress,
    progress_limit,
    update_media_progress,
)
from ..utils.helper import (
    callback_text,
    is_int_text,
    is_sfw_chat,
    on_button,
    on_command,
    resolve_users,
)
from ..utils.tg import edit_markup_safe, edit_text_safe, no_pic
from .anilist_common import (
    _NSFW_MEDIA,
    _PROGRESS_LOAD_FAILED,
    _card_picker_state,
    _edit_media_safe,
    _is_media_ref,
    _is_user_authorized,
    _iter_buttons,
    _open_card_picker,
    _picker_key,
    _picker_lock,
    _resolve_auth_user,
    _restore_card_picker,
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
