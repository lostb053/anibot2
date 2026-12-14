"""Weekday airing schedule plugin (AniList airing schedules; the module name predates the switch)."""

from contextlib import suppress
from typing import cast

import aiohttp
from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import CallbackQuery, LinkPreviewOptions, Message

from ..utils import rich
from ..utils.data_parser import get_scheduled_rich
from ..utils.helper import (
    callback_text,
    extract_user_id,
    get_btns,
    on_button,
    on_command,
    truncate_text,
)
from ..utils.tg import edit_text_safe


@on_command("schedule")
async def get_scheduled_cmd(client: Client, message: Message):
    """Fetch scheduled anime for today with weekday navigation buttons."""
    status_msg = cast(Message, await message.reply_text("<code>Fetching Scheduled Animes</code>"))
    user_id = extract_user_id(message)
    try:
        schedule_rich, schedule_text, weekday_idx = await get_scheduled_rich()
    except (TimeoutError, aiohttp.ClientError):
        with suppress(MessageNotModified):
            await status_msg.edit_text(
                "Could not fetch airing schedule right now. Try again later."
            )
        return

    buttons = get_btns("SCHEDULED", result=[weekday_idx], user=user_id)
    if schedule_rich and await rich.try_edit_rich(status_msg, schedule_rich, reply_markup=buttons):
        return
    with suppress(MessageNotModified):
        await status_msg.edit_text(
            truncate_text(schedule_text),
            reply_markup=buttons,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


@on_button(r"^sched_(.*)")
async def schedule_cb(client: Client, cq: CallbackQuery):
    """Switch the displayed airing schedule to another weekday."""
    parts = callback_text(cq).split("_")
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
        schedule_rich, schedule_text, _ = await get_scheduled_rich(day_idx)
    except (TimeoutError, aiohttp.ClientError):
        return await cq.answer(
            "Could not fetch airing schedule right now.", show_alert=True
        )

    buttons = get_btns("SCHEDULED", result=[day_idx], user=user_id)
    if schedule_rich and await rich.try_edit_rich(cq, schedule_rich, reply_markup=buttons):
        return await cq.answer()
    await edit_text_safe(
        cq,
        truncate_text(schedule_text),
        reply_markup=buttons,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    await cq.answer()
