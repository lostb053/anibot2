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
    """Wrap command output in an escaped HTML <code> block."""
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
    tokens = raw_text.split()
    is_explicit_restart = bool(tokens and "restart" in tokens[0])
    is_forced = "force" in tokens[1:] or is_explicit_restart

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

    if return_code != 0 and not is_explicit_restart:
        return
    if not is_forced and "Already up to date" in output:
        return

    restart_msg = await message.reply_text("Restarting...")
    try:
        await client.restart_hanabi()
    except Exception as exc:
        await restart_msg.edit_text(
            _html_mono(str(exc)[:4000]), parse_mode=ParseMode.HTML
        )
