"""Anime watch-order lookup plugin powered by Chiaki API."""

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
from ..utils.data_parser import get_wo, get_wols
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

DISABLED_CMDS = get_collection("DISABLED_CMDS")
WATCH_CACHE: BoundedDict = BoundedDict(maxsize=300)
_MAX_WATCH_BUTTONS = 45

_WATCH_FILTER = filters.command(["watch", f"watch{BOT_NAME}"], prefixes=trg)


def _build_series_buttons(entries: list, user_id: int | str) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(
                str(entry[1]),
                callback_data=f"watch_{entry[0]}_0_{user_id}",
            )
        ]
        for entry in entries[:_MAX_WATCH_BUTTONS]
    ]
    return InlineKeyboardMarkup(buttons)


@anibot.on_message(_WATCH_FILTER)
@anibot.on_edited_message(_WATCH_FILTER)
@control_user
async def get_watch_order(client: Client, message: Message):
    """Search series watch order from Chiaki."""
    chat_id = message.chat.id
    disabled_doc = await DISABLED_CMDS.find_one({"_id": chat_id})
    if disabled_doc is not None and "watch" in disabled_doc.get("cmd_list", "").split():
        return

    args = (message.text or message.caption or "").split(None, 1)
    if len(args) < 2 or not args[1].strip():
        return await message.reply_text("Nothing given to search for!!!")

    query = args[1].strip()
    user_id = extract_user_id(message)
    try:
        entries = await get_wols(query)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return await message.reply_text(
            "Could not reach watch-order service right now. Try again later."
        )

    if not entries:
        return await message.reply_text("No results found!!!")

    cache_key = rand_key()
    WATCH_CACHE[cache_key] = query
    await cache_set(f"watch:{cache_key}", query)

    await message.reply_text(
        f"Found related animes for the query {query}",
        reply_markup=_build_series_buttons(entries, user_id),
    )


@anibot.on_callback_query(filters.regex(pattern=r"watch_(.*)"))
@check_user
async def watch_(client: Client, cq: CallbackQuery):
    """Render paginated watch-order entries for a selected Chiaki group ID."""
    parts = (cq.data or "").split("_")
    if len(parts) < 4:
        return await cq.answer("Invalid watch-order callback.", show_alert=True)

    prefix, group_id_str, page_str, user_id = parts[0], parts[1], parts[-2], parts[-1]
    try:
        group_id = int(group_id_str)
        page = int(page_str)
    except ValueError:
        return await cq.answer("Invalid watch-order parameters.", show_alert=True)

    try:
        watch_text, total = await get_wo(group_id, page)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return await cq.answer(
            "Could not reach watch-order service right now.", show_alert=True
        )

    if total <= 0:
        return await cq.answer(watch_text[:200], show_alert=True)

    total_pages, remainder = divmod(total, 50)
    if remainder != 0:
        total_pages += 1

    nav_row: list[InlineKeyboardButton] = []
    if total > 50:
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="Prev",
                    callback_data=f"{prefix}_{group_id}_{page - 1}_{user_id}",
                )
            )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text="Next",
                    callback_data=f"{prefix}_{group_id}_{page + 1}_{user_id}",
                )
            )
    buttons = [nav_row] if nav_row else []
    safe_text = watch_text[:4093] + "..." if len(watch_text) > 4096 else watch_text
    with suppress(MessageNotModified):
        await cq.edit_message_text(
            safe_text, reply_markup=InlineKeyboardMarkup(buttons)
        )
    await cq.answer()


@anibot.on_callback_query(filters.regex(pattern=r"wol_(.*)"))
@check_user
async def wls(client: Client, cq: CallbackQuery):
    """Display watch-order search matches for a cached key or query token."""
    parts = (cq.data or "").split("_")
    if len(parts) < 3:
        return await cq.answer("Invalid callback data.", show_alert=True)

    user_id = parts[-1]
    token = "_".join(parts[1:-1])
    query = WATCH_CACHE.get(token) or await cache_get(f"watch:{token}") or token
    if token and query != token:
        WATCH_CACHE[token] = query

    try:
        entries = await get_wols(query)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return await cq.answer(
            "Could not reach watch-order service right now.", show_alert=True
        )

    if not entries:
        return await cq.answer("No results found!!!", show_alert=True)

    with suppress(MessageNotModified):
        await cq.edit_message_text(
            f"Found related animes for the query {query}",
            reply_markup=_build_series_buttons(entries, user_id),
        )
    await cq.answer()
