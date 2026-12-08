"""Owner-only git pull and bot restart commands."""

import asyncio
import html

from pyrogram import filters
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import Message

from .. import BOT_NAME, OWNER, TRIGGERS as trg, anibot
from ..client import HanabiClient


def _html_mono(value: str) -> str:
    escaped = html.escape(str(value).strip() or "No output")
    return f"<code>{escaped}</code>"


@anibot.on_message(
    filters.user(OWNER)
    & filters.command(
        ["gitpull", f"gitpull{BOT_NAME}", "restart", f"restart{BOT_NAME}"],
        prefixes=trg,
    )
)
async def gitpull_or_restart(client: HanabiClient, message: Message):
    """Pull latest git changes asynchronously and restart the bot process if needed."""
    status_msg = await message.reply_text("Trying to pull changes...")
    raw_text = (message.text or "").lower()
    is_forced = any(token in raw_text for token in ("restart", "force"))

    output = ""
    return_code = 0
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            "pull",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await process.communicate()
        return_code = process.returncode or 0
        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        output = "\n".join(part for part in (stdout_text, stderr_text) if part)
    except OSError as exc:
        return_code = 1
        output = f"git pull unavailable: {exc}"

    try:
        await status_msg.edit_text(
            _html_mono(output[:4000]), parse_mode=ParseMode.HTML
        )
    except MessageNotModified:
        pass

    if not is_forced and ("Already up to date" in output or return_code != 0):
        return

    restart_msg = await message.reply_text("Restarting...")
    try:
        await client.restart_hanabi()
    except Exception as exc:
        await restart_msg.edit_text(
            _html_mono(str(exc)[:4000]), parse_mode=ParseMode.HTML
        )
