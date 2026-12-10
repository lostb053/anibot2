"""Owner-only self-update: /gitpull, /restart and the /git settings they use."""

import asyncio
import html
import importlib.util
import logging
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path

from pyrogram import filters
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import Message

from .. import BOT_NAME, OWNER, TRIGGERS, anibot
from ..client import HanabiClient
from ..utils.bot_config import GIT_DOC_ID, get_config, set_config, unset_config
from ..utils.helper import OWNER_ONLY, PRIVATE_ONLY, on_command

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
UPDATER_PATH = PROJECT_ROOT / "scripts" / "self_update.py"
_UPDATE_TIMEOUT = 1200


def _load_updater():
    """Import scripts/self_update.py by path; it is a script, not part of the package."""
    spec = importlib.util.spec_from_file_location("anibot_self_update", UPDATER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


updater = _load_updater()


def _html_mono(value: str) -> str:
    """Wrap command output in an escaped HTML <code> block."""
    escaped = html.escape(str(value).strip() or "No output")
    return f"<code>{escaped}</code>"


_UPDATE_LOCK = asyncio.Lock()


async def run_self_update() -> tuple[int, str]:
    """Run scripts/self_update.py in a child process and return (exit code, output)."""
    try:
        process = await asyncio.create_subprocess_exec(  # nosec B603 # nosemgrep - fixed script path, no shell
            sys.executable,
            str(UPDATER_PATH),
            str(PROJECT_ROOT),
            cwd=PROJECT_ROOT,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,  # its own process group, so a timeout can stop git/pip too
        )
    except OSError as exc:
        return updater.EXIT_FAILED, f"Self-update could not run: {type(exc).__name__}"
    try:
        stdout_bytes, _ = await asyncio.wait_for(process.communicate(), _UPDATE_TIMEOUT)
    except TimeoutError:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        return updater.EXIT_FAILED, f"Self-update took over {_UPDATE_TIMEOUT // 60} minutes and was stopped."
    output = stdout_bytes.decode("utf-8", errors="replace").strip()
    return process.returncode or 0, output


@anibot.on_message(
    filters.user(OWNER)
    & filters.command(
        ["gitpull", f"gitpull{BOT_NAME}", "restart", f"restart{BOT_NAME}"],
        prefixes=TRIGGERS,
    )
)
async def gitpull_or_restart(client: HanabiClient, message: Message):
    """Pull new code (reinstalling requirements if they changed) and restart.

    /restart always restarts. /gitpull restarts only when new code arrived, or with `force`.
    """
    status_msg = await message.reply_text("Pulling changes...")
    tokens = (message.text or "").lower().split()
    is_explicit_restart = bool(tokens and "restart" in tokens[0])
    is_forced = "force" in tokens[1:] or is_explicit_restart

    # Held through the restart too: a second /restart must not start an updater that would
    # keep running after this process is replaced.
    async with _UPDATE_LOCK:
        return_code, output = await run_self_update()
        with suppress(MessageNotModified):
            await status_msg.edit_text(_html_mono(output[:4000]), parse_mode=ParseMode.HTML)

        if return_code != updater.EXIT_UPDATED and not is_forced:
            return

        restart_msg = await message.reply_text("Restarting...")
        try:
            await client.restart_hanabi()
        except Exception as exc:
            await restart_msg.edit_text(_html_mono(str(exc)[:4000]), parse_mode=ParseMode.HTML)


GIT_HELP = """<b>Self-update settings</b>

On every /restart and every container start, the bot pulls the newest code from this repo, \
and reinstalls requirements when requirements.txt changed.

<code>/git repo owner/name</code> or <code>/git repo https://github.com/owner/name</code>
Repo to pull from.
<code>/git token TOKEN</code>
GitHub token for a private repo (fine-grained, Contents: read-only is enough). \
Your message is deleted right away.
<code>/git branch NAME</code>
Branch to pull (default: main).
<code>/git clear token|repo|branch|all</code>
Remove a stored value.

After changing these, send /gitpull to pull now, or /restart.
GIT_REPO, GIT_BRANCH and GIT_TOKEN in .env override these values.

<b>Current</b>
{status}"""


def _env_note(name: str) -> str:
    return f" (overridden by {name} in .env)" if os.environ.get(name, "").strip() else ""


async def _git_status() -> str:
    """The stored settings, flagging any that .env overrides for the updater."""
    stored = await get_config(GIT_DOC_ID)
    token = "set" if stored.get("token") else "not set"
    return (
        f"Repo: <code>{html.escape(stored.get('repo') or 'not set (uses origin)')}</code>{_env_note('GIT_REPO')}\n"
        f"Branch: <code>{html.escape(stored.get('branch') or 'main')}</code>{_env_note('GIT_BRANCH')}\n"
        f"Token: {token}{_env_note('GIT_TOKEN')}"
    )


async def _delete_quietly(message: Message) -> bool:
    try:
        await message.delete()
    except RPCError:
        return False
    return True


async def _git_set_token(message: Message, value: str) -> None:
    deleted = await _delete_quietly(message)
    note = "" if deleted else "\nI could not delete your message, so delete it yourself."
    if not value:
        await message.reply_text("Send it as <code>/git token TOKEN</code>.", parse_mode=ParseMode.HTML)
        return
    await set_config(GIT_DOC_ID, token=value)
    await message.reply_text("Git token saved." + note)


async def _git_set_repo(message: Message, value: str) -> None:
    try:
        repo = updater.normalize_repo(value)
    except updater.UpdateError as exc:
        await message.reply_text(str(exc))
        return
    if not repo:
        await message.reply_text("Send it as <code>/git repo owner/name</code>.", parse_mode=ParseMode.HTML)
        return
    await set_config(GIT_DOC_ID, repo=repo)
    await message.reply_text(f"Repo set to <code>{html.escape(repo)}</code>.", parse_mode=ParseMode.HTML)


async def _git_set_branch(message: Message, value: str) -> None:
    if not value or value.startswith("-") or any(ch.isspace() for ch in value):
        await message.reply_text("Send it as <code>/git branch NAME</code>.", parse_mode=ParseMode.HTML)
        return
    await set_config(GIT_DOC_ID, branch=value)
    await message.reply_text(f"Branch set to <code>{html.escape(value)}</code>.", parse_mode=ParseMode.HTML)


async def _git_clear(message: Message, value: str) -> None:
    if value == "all":
        await unset_config(GIT_DOC_ID)
    elif value in ("token", "repo", "branch"):
        await unset_config(GIT_DOC_ID, value)
    else:
        await message.reply_text("Use <code>/git clear token|repo|branch|all</code>.", parse_mode=ParseMode.HTML)
        return
    await message.reply_text(f"Cleared {value}.")


_GIT_ACTIONS = {
    "token": _git_set_token,
    "repo": _git_set_repo,
    "branch": _git_set_branch,
    "clear": _git_clear,
}


# Owner only and private chat only: anywhere else the bot does not react to /git at all.
@on_command("git", only=OWNER_ONLY & PRIVATE_ONLY, edited=False)
async def git_cmd(client: HanabiClient, message: Message):
    """Owner, private chat: show help or store the repo, branch and token for self-update."""
    parts = (message.text or "").split(maxsplit=2)
    action = parts[1].lower() if len(parts) > 1 else ""
    value = parts[2].strip() if len(parts) > 2 else ""
    if action not in _GIT_ACTIONS and action.startswith(("ghp_", "github_pat_", "gho_", "ghs_")):
        action, value = "token", parts[1].strip()
    handler = _GIT_ACTIONS.get(action)
    if handler is None:
        await message.reply_text(
            GIT_HELP.format(status=await _git_status()),
            parse_mode=ParseMode.HTML,
        )
        return
    await handler(message, value)
