"""Random anime quote plugin powered by Animechan API."""


import aiohttp
from pyrogram import Client
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .. import get_session
from ..utils import rich
from ..utils.helper import (
    callback_text,
    extract_user_id,
    on_button,
    on_command,
    truncate_text,
)

ANIMECHAN_URL = "https://api.animechan.io/v1/quotes/random"


async def _fetch_quote_payload():
    """Animechan's JSON reply, or None on a network error, a bad status or a body that isn't JSON."""
    try:
        session = await get_session()
        async with session.get(ANIMECHAN_URL) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return None


def _name_of(info) -> str:
    """The `name` of a character/anime object, or "Unknown"."""
    return (info.get("name") or "Unknown") if isinstance(info, dict) else "Unknown"


async def _fetch_quote() -> dict | None:
    """Fetch a random anime quote from Animechan v1, returning None on error or rate-limit."""
    payload = await _fetch_quote_payload()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    quote_content = (data.get("content") or "").strip()
    if not quote_content:
        return None
    return {
        "quote": quote_content,
        "character": _name_of(data.get("character")),
        "anime": _name_of(data.get("anime")),
    }


def _format_quote(quote_data: dict) -> str:
    """Format an Animechan quote payload within Telegram's 4096-character limit."""
    text = (
        f"`{quote_data['quote']}`\n\n"
        f"—  **{quote_data['character']}** (From __{quote_data['anime']}__)"
    )
    return truncate_text(text)


def _quote_rich_html(quote_data: dict) -> str:
    """The quote as a centered pull quote, credited to its character and anime."""
    credit = (
        f"<b>{rich.esc(quote_data['character'])}</b> · <i>{rich.esc(quote_data['anime'])}</i>"
    )
    return rich.pull_quote(rich.esc(quote_data["quote"]), credit)


@on_command("quote")
async def quote(_client: Client, message: Message):
    """Send a random anime quote with a Refresh button."""
    quote_data = await _fetch_quote()
    if not quote_data:
        return await message.reply_text(
            "Could not fetch a quote right now. Try again later."
        )

    user_id = extract_user_id(message)
    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Refresh", callback_data=f"quoteref_{user_id}")]]
    )
    await rich.reply_rich(
        message, _quote_rich_html(quote_data), _format_quote(quote_data), reply_markup=markup
    )


@on_button(r"^quoteref_(.*)")
async def quote_btn(_client: Client, cq: CallbackQuery):
    """Refresh the displayed anime quote in place."""
    user_id = callback_text(cq).split("_")[-1]
    quote_data = await _fetch_quote()
    if not quote_data:
        return await cq.answer(
            "Quote API rate-limited or unavailable.", show_alert=True
        )

    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Refresh", callback_data=f"quoteref_{user_id}")]]
    )
    await rich.edit_rich(
        cq, _quote_rich_html(quote_data), _format_quote(quote_data), reply_markup=markup
    )
    await cq.answer()
