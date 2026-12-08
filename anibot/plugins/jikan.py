"""Weekday airing schedule plugin (AniList airing schedules; the module name predates the switch)."""

import asyncio
import hmac
import re
from contextlib import suppress

import aiohttp
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, LinkPreviewOptions, Message

from .. import BOT_NAME, BOT_TOKEN, TRIGGERS, anibot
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
_SCHED_DATA = re.compile(r"sched_([0-6])_([0-9a-f]{32})_(-?[0-9]+)")


def _schedule_tag(message: Message, day: int, owner: str) -> str:
    payload = f"schedule:{message.chat.id}:{message.id}:{day}:{owner}".encode()
    return hmac.digest(BOT_TOKEN.encode(), payload, "sha256")[:16].hex()


def _schedule_buttons(message: Message, day: int, owner: int) -> InlineKeyboardMarkup:
    markup = get_btns("SCHEDULED", result=[day], user=owner)
    for row in markup.inline_keyboard:
        for button in row:
            action, weekday, owner_token = button.callback_data.split("_")
            tag = _schedule_tag(message, int(weekday), owner_token)
            # check_user expects the owner token to be the final field.
            button.callback_data = f"{action}_{weekday}_{tag}_{owner_token}"
    return markup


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

    buttons = _schedule_buttons(status_msg, weekday_idx, user_id)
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
    message = cq.message
    match = _SCHED_DATA.fullmatch(cq.data or "")
    if match is None or message is None or message.chat is None or cq.inline_message_id:
        return await cq.answer("Open a fresh panel with /schedule.", show_alert=True)

    weekday, tag, owner = match.groups()
    day_idx = int(weekday)
    if not hmac.compare_digest(tag, _schedule_tag(message, day_idx, owner)):
        return await cq.answer("Open a fresh panel with /schedule.", show_alert=True)

    try:
        schedule_text, _ = await get_scheduled(day_idx)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return await cq.answer(
            "Could not fetch airing schedule right now.", show_alert=True
        )

    buttons = _schedule_buttons(message, day_idx, int(owner))
    with suppress(MessageNotModified):
        await cq.edit_message_text(
            truncate_text(schedule_text),
            reply_markup=buttons,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    await cq.answer()
