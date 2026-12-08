"""Weekday airing schedule plugin (AniList airing schedules; the module name predates the switch)."""

import asyncio
from contextlib import suppress

import aiohttp
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import CallbackQuery, LinkPreviewOptions, Message

from .. import BOT_NAME, TRIGGERS, anibot
from ..utils.data_parser import get_scheduled
from ..utils.helper import (
    check_user,
    control_user,
    extract_user_id,
    get_btns,
    is_cmd_disabled,
    truncate_text,
)

_SCHED_FILTER = filters.command(["schedule", f"schedule{BOT_NAME}"], prefixes=TRIGGERS)


@anibot.on_message(_SCHED_FILTER)
@anibot.on_edited_message(_SCHED_FILTER)
@control_user
async def get_scheduled_cmd(client: Client, message: Message):
    """Fetch scheduled anime for today with weekday navigation buttons."""
    chat_id = message.chat.id
    if await is_cmd_disabled(chat_id, "schedule"):
        return

    status_msg = await message.reply_text("<code>Fetching Scheduled Animes</code>")
    user_id = extract_user_id(message)
    try:
        schedule_text, weekday_idx = await get_scheduled()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        with suppress(MessageNotModified):
            await status_msg.edit_text(
                "Could not fetch airing schedule right now. Try again later."
            )
        return

    buttons = get_btns("SCHEDULED", result=[weekday_idx], user=user_id)
    with suppress(MessageNotModified):
        await status_msg.edit_text(
            truncate_text(schedule_text),
            reply_markup=buttons,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


@anibot.on_callback_query(filters.regex(pattern=r"^sched_(.*)"))
@check_user
async def schedule_cb(client: Client, cq: CallbackQuery):
    """Switch the displayed airing schedule to another weekday."""
    parts = (cq.data or "").split("_")
    if len(parts) < 3:
        return await cq.answer("Invalid schedule callback.", show_alert=True)

    _, day_idx_str, user_id = parts[0], parts[1], parts[-1]
    try:
        day_idx = int(day_idx_str)
    except ValueError:
        return await cq.answer("Invalid weekday.", show_alert=True)

    if not (0 <= day_idx <= 6):
        return await cq.answer("Weekday out of range.", show_alert=True)

    try:
        schedule_text, _ = await get_scheduled(day_idx)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return await cq.answer(
            "Could not fetch airing schedule right now.", show_alert=True
        )

    buttons = get_btns("SCHEDULED", result=[day_idx], user=user_id)
    with suppress(MessageNotModified):
        await cq.edit_message_text(
            truncate_text(schedule_text),
            reply_markup=buttons,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    await cq.answer()
