"""Anime filler list lookup plugin."""

import asyncio
from contextlib import suppress

import aiohttp
from pyrogram import Client, filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .. import BOT_NAME, TRIGGERS as trg, anibot
from ..utils.data_parser import parse_filler, search_filler
from ..utils.db import get_collection
from ..utils.helper import (
    BoundedDict,
    cache_get,
    cache_set,
    check_user,
    control_user,
    extract_user_id,
    rand_key,
)

FILLERS: BoundedDict = BoundedDict(maxsize=300)
DISABLED_CMDS = get_collection("DISABLED_CMDS")
_MAX_FILLER_BUTTONS = 45

_FILLERS_FILTER = filters.command(["fillers", f"fillers{BOT_NAME}"], prefixes=trg)


def _format_filler_text(title: str, result: dict | None) -> str:
    """Format canon and filler episode ranges within Telegram's 4096-character limit."""
    data = result or {}
    manga_canon = data.get("total_ep") or "None"
    mixed_canon = data.get("mixed_ep") or "None"
    fillers = data.get("filler_ep") or "None"

    lines = [
        f"**Fillers for anime** `{title}`",
        f"\n**Manga Canon episodes:**\n{manga_canon}",
        f"\n**Mixed/Canon fillers:**\n{mixed_canon}",
        f"\n**Fillers:**\n{fillers}",
    ]
    if data.get("ac_ep") is not None:
        lines.append(f"\n**Anime Canon episodes:**\n{data.get('ac_ep') or 'None'}")

    text = "\n".join(lines)
    return text[:4093] + "..." if len(text) > 4096 else text


@anibot.on_message(_FILLERS_FILTER)
@anibot.on_edited_message(_FILLERS_FILTER)
@control_user
async def fillers_cmd(client: Client, message: Message):
    """Search anime filler episodes from animefillerlist.com."""
    disabled_doc = await DISABLED_CMDS.find_one({"_id": message.chat.id})
    if disabled_doc is not None and "fillers" in disabled_doc.get("cmd_list", "").split():
        return

    user_id = extract_user_id(message)
    args = (message.text or message.caption or "").split(None, 1)
    if len(args) < 2 or not args[1].strip():
        return await message.reply_text(
            "Give some anime name to search fillers for\n"
            "example: /fillers Detective Conan"
        )

    query = args[1].strip()
    try:
        matches = await search_filler(query)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return await message.reply_text(
            "Could not reach filler list service right now. Try again later."
        )

    if not matches:
        return await message.reply_text("No fillers found for the given anime...")

    entries = [[slug, title] for title, slug in list(matches.items())[:_MAX_FILLER_BUTTONS]]
    if len(entries) == 1:
        slug, title = entries[0]
        try:
            result = await parse_filler(slug)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return await message.reply_text(
                "Could not fetch filler details right now. Try again later."
            )
        return await message.reply_text(_format_filler_text(title, result))

    cache_key = rand_key()
    FILLERS[cache_key] = entries
    await cache_set(f"fillers:{cache_key}", entries)

    buttons = [
        [
            InlineKeyboardButton(
                title,
                callback_data=f"fill_{cache_key}_{idx}_{user_id}",
            )
        ]
        for idx, (_, title) in enumerate(entries)
    ]
    await message.reply_text(
        "Pick anime you want to see fillers list for:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


@anibot.on_callback_query(filters.regex(pattern=r"fill_(.*)"))
@check_user
async def filler_btn(client: Client, cq: CallbackQuery):
    """Display filler breakdown for a selected anime from the search list."""
    parts = (cq.data or "").split("_")
    if len(parts) < 3:
        return await cq.answer("Invalid callback data.", show_alert=True)

    cache_key = parts[1]
    cached_value = FILLERS.get(cache_key)
    if not cached_value:
        cached_value = await cache_get(f"fillers:{cache_key}")
        if cached_value:
            FILLERS[cache_key] = cached_value
    if not cached_value:
        return await cq.answer("Query expired, please search again.", show_alert=True)

    # Support both indexed list format `fill_<key>_<idx>_<user>` and legacy `fill_<key>_<user>`
    if len(parts) >= 4 and isinstance(cached_value, list) and cached_value and isinstance(cached_value[0], list):
        try:
            idx = int(parts[2])
            slug, title = cached_value[idx]
        except (ValueError, IndexError):
            return await cq.answer("Invalid selection.", show_alert=True)
    elif isinstance(cached_value, list) and len(cached_value) == 2 and isinstance(cached_value[0], str):
        slug, title = cached_value[0], cached_value[1]
    else:
        return await cq.answer("Query expired, please search again.", show_alert=True)

    try:
        result = await parse_filler(slug)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return await cq.answer(
            "Could not fetch filler details right now.", show_alert=True
        )

    with suppress(MessageNotModified):
        await cq.edit_message_text(_format_filler_text(title, result))
    await cq.answer()
