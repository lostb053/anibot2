"""Owner-only tools: /term and /ban, /unban."""

import asyncio
import html
import io
import os
import re
import signal
import traceback
from contextlib import suppress
from pathlib import Path

from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.types import Message

from .. import OWNER
from ..utils.helper import (
    IGNORE,
    OWNER_ONLY,
    clog,
    invalidate_ignored_user_cache,
    is_int_text,
    on_command,
)

_TERM_TIMEOUT_SECONDS = 60
# sudo where a command starts: line start, or after ; & | ( ` $( and optional VAR=value prefixes.
_SUDO_WORD = re.compile(r"(?:^|[;&|(`\n])\s*(?:[A-Za-z_]\w*=\S*\s+)*sudo(?![\w-])")
_TERM_KILL_GRACE_SECONDS = 5


async def _stop_process_group(process) -> bool:
    """SIGTERM the command's process group (sudo relays it), then SIGKILL. True if it is gone."""
    if not hasattr(os, "killpg"):
        with suppress(ProcessLookupError, OSError):
            process.kill()
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with suppress(ProcessLookupError, OSError):
            os.killpg(process.pid, sig)
        # The shell may exit before its children, so wait on the whole group.
        if await _wait_group_gone(process.pid, _TERM_KILL_GRACE_SECONDS):
            break
    with suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=1)
    return not _group_has_live_process(process.pid)


async def _wait_group_gone(pgid: int, timeout: float) -> bool:
    """Poll until no live process is left in the group, or the timeout passes."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _group_has_live_process(pgid):
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.1)
    return True


def _group_has_live_process(pgid: int) -> bool:
    """True if a non-zombie process is still in the group (orphans may never be reaped here)."""
    try:
        stats = list(Path("/proc").glob("[0-9]*/stat"))
    except OSError:
        stats = []
    if not stats:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True  # EPERM: a root process from sudo is still in the group
        return True
    for stat in stats:
        with suppress(OSError, ValueError, IndexError):
            fields = stat.read_text().rsplit(")", 1)[1].split()
            if int(fields[2]) == pgid and fields[0] not in ("Z", "X"):
                return True
    return False


def _sudo_allowed() -> bool:
    """sudo in /term is opt-in; the Docker image sets ALLOW_SUDO=true."""
    return os.environ.get("ALLOW_SUDO", "").strip().lower() in ("1", "true", "yes", "on")


async def _send_term_output(message: Message, stdout_bytes: bytes, stderr_bytes: bytes) -> None:
    """Reply with a command's combined output: inline, as a file when too long, or "No Output"."""
    stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    combined_parts = [chunk for chunk in (stdout_text, stderr_text) if chunk]
    output = "\n".join(combined_parts)

    if not output:
        await message.reply_text("**Output:**\n`No Output`")
        return

    formatted_html = f"<b>Output:</b>\n<pre>{html.escape(output)}</pre>"
    if len(formatted_html) > 4096:
        with io.BytesIO(output.encode("utf-8")) as out_buf:
            out_buf.name = "output.txt"
            await message.reply_document(
                document=out_buf,
                caption="`Output file`",
            )
        return

    await message.reply_text(formatted_html, parse_mode=ParseMode.HTML)


@on_command("term", "termwait", only=OWNER_ONLY)
async def terminal(_client: Client, message: Message):
    """Execute shell command asynchronously (60s timeout for /term; unbounded for /termwait)."""
    raw_text = message.text or message.caption or ""
    parts = raw_text.split(None, 1)
    cmd_head = parts[0].split("@", 1)[0].lower() if parts else ""
    is_termwait = cmd_head.endswith("termwait")
    if len(parts) < 2 or not parts[1].strip():
        usage_cmd = "termwait" if is_termwait else "term"
        await message.reply_text(f"Usage: `/{usage_cmd} echo owo`")
        return

    command_str = parts[1].strip()
    if _SUDO_WORD.search(command_str) and not _sudo_allowed():
        await message.reply_text("sudo is off. Set `ALLOW_SUDO=true` in `.env` and restart to allow it.")
        return
    try:
        process = await asyncio.create_subprocess_shell(
            command_str,
            # No terminal to answer prompts: apt/dpkg must not ask, and sudo keeps this var.
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Own process group, so a timeout can stop the commands the shell started too.
            start_new_session=True,
        )
        try:
            if is_termwait:
                stdout_bytes, stderr_bytes = await process.communicate()
            else:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    process.communicate(), timeout=_TERM_TIMEOUT_SECONDS
                )
        except TimeoutError:
            stopped = await _stop_process_group(process)
            outcome = (
                "was terminated"
                if stopped
                else "was signalled, but part of it may still be running (check with <code>ps -ef</code>)"
            )
            await message.reply_text(
                f"<b>Timeout:</b> Command exceeded {_TERM_TIMEOUT_SECONDS}s and {outcome}. "
                "Use <code>/termwait</code> for commands without a timeout.",
                parse_mode=ParseMode.HTML,
            )
            return
    except Exception:
        error_trace = traceback.format_exc()
        await message.reply_text(
            f"<b>Error:</b>\n<pre>{html.escape(error_trace[:3900])}</pre>",
            parse_mode=ParseMode.HTML,
        )
        return

    await _send_term_output(message, stdout_bytes, stderr_bytes)


def _resolve_target_user_id(message: Message) -> int | None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1:
        token = parts[1].strip().split()[0]
        if is_int_text(token, signed=True):
            return int(token)
    replied = message.reply_to_message
    if replied and replied.from_user:
        return replied.from_user.id
    return None


@on_command("ban", only=OWNER_ONLY, edited=False)
async def ban_user_cmd(_client: Client, message: Message):
    """Blacklist a user from using the bot by reply or user ID."""
    target_id = _resolve_target_user_id(message)
    if target_id is None:
        await message.reply_text("Reply to a user or provide a numeric user ID.")
        return
    if target_id in OWNER:
        await message.reply_text("Cannot ban an owner.")
        return
    await IGNORE.update_one(
        {"_id": target_id}, {"$setOnInsert": {"_id": target_id}}, upsert=True
    )
    invalidate_ignored_user_cache(target_id)
    await clog("ANIBOT", f"UserID: {target_id}", "BAN")
    await message.reply_text(f"Banned user `{target_id}`.")


@on_command("unban", only=OWNER_ONLY, edited=False)
async def unban_user_cmd(_client: Client, message: Message):
    """Remove a user from the bot blacklist by reply or user ID."""
    target_id = _resolve_target_user_id(message)
    if target_id is None:
        await message.reply_text("Reply to a user or provide a numeric user ID.")
        return
    res = await IGNORE.delete_one({"_id": target_id})
    invalidate_ignored_user_cache(target_id)
    if res.deleted_count:
        await clog("ANIBOT", f"UserID: {target_id}", "UNBAN")
        await message.reply_text(f"Unbanned user `{target_id}`.")
    else:
        await message.reply_text(f"User `{target_id}` was not banned.")
