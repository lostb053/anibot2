"""AniList `/score` command and interactive score keypad callbacks."""

from pyrogram import Client
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..utils.data_parser import set_media_score
from ..utils.helper import (
    callback_text,
    on_button,
    on_command,
    resolve_users,
)
from ..utils.tg import edit_text_safe
from .anilist_common import (
    _close_card_picker,
    _is_media_ref,
    _is_user_authorized,
    _open_card_picker,
    _resolve_auth_user,
    _with_header,
)
from .anilist_progress_card import _redraw_saved_card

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
