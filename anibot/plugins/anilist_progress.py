"""AniList /progress command and interactive in-card / standalone progress picker callbacks."""

import contextlib

from pyrogram import Client
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, Message

from ..utils import rich
from ..utils.buttons import get_progress_buttons
from ..utils.data_parser import (
    get_media_progress,
    progress_limit,
    update_media_progress,
)
from ..utils.helper import (
    callback_text,
    is_int_text,
    on_button,
    on_command,
    resolve_users,
)
from ..utils.tg import edit_markup_safe, edit_text_safe
from .anilist_common import (
    _PROGRESS_LOAD_FAILED,
    _card_picker_state,
    _is_media_ref,
    _is_user_authorized,
    _open_card_picker,
    _picker_key,
    _picker_lock,
    _resolve_auth_user,
    _restore_card_picker,
)
from .anilist_progress_card import (
    _format_progress_text,
    _pending_progress_view,
    _progress_picker,
    _redraw_saved_card,
)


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
