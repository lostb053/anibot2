"""Random anime quote plugin powered by Animechan API."""

from contextlib import suppress

import aiohttp
from pyrogram import Client
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .. import get_session
from ..utils.helper import (
    extract_user_id,
    on_button,
    on_command,
    truncate_text,
)

ANIMECHAN_URL = "https://api.animechan.io/v1/quotes/random"


async def _fetch_quote() -> dict | None:
    """Fetch a random anime quote from Animechan v1, returning None on error or rate-limit."""
    try:
        session = await get_session()
        async with session.get(ANIMECHAN_URL) as resp:
            if resp.status != 200:
                return None
            payload = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return None

    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    quote_content = (data.get("content") or "").strip()
    if not quote_content:
        return None
    character_info = data.get("character")
    anime_info = data.get("anime")
    return {
        "quote": quote_content,
        "character": (
            character_info.get("name", "Unknown")
            if isinstance(character_info, dict)
            else "Unknown"
        ),
        "anime": (
            anime_info.get("name", "Unknown")
            if isinstance(anime_info, dict)
            else "Unknown"
        ),
    }


def _format_quote(quote_data: dict) -> str:
    """Format an Animechan quote payload within Telegram's 4096-character limit."""
    text = (
        f"`{quote_data['quote']}`\n\n"
        f"—  **{quote_data['character']}** (From __{quote_data['anime']}__)"
    )
    return truncate_text(text)


@on_command("quote")
async def quote(client: Client, message: Message):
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
    await message.reply_text(_format_quote(quote_data), reply_markup=markup)


@on_button(r"^quoteref_(.*)")
async def quote_btn(client: Client, cq: CallbackQuery):
    """Refresh the displayed anime quote in place."""
    user_id = (cq.data or "").split("_")[-1]
    quote_data = await _fetch_quote()
    if not quote_data:
        return await cq.answer(
            "Quote API rate-limited or unavailable.", show_alert=True
        )

    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Refresh", callback_data=f"quoteref_{user_id}")]]
    )
    with suppress(MessageNotModified):
        await cq.edit_message_text(_format_quote(quote_data), reply_markup=markup)
    await cq.answer()
