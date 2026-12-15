"""Command handler decorator (`control_user`), group registration, and command gates."""

import html
import logging
from functools import wraps

from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import RPCError
from pyrogram.types import Message

from ... import OWNER, SUPPORT_CHAT
from ._chat_prefs import invalidate_sfw_cache, invalidate_spoiler_cache
from ._execution import _execute_with_retry, _record_spam_and_check_ban
from ._format import _extract_raw_cmd, chat_id_of, extract_user_id, matched_command
from ._guards import (
    get_user_from_channel,
    invalidate_disabled_cmds_cache,
    is_cmd_disabled,
    is_user_ignored,
)
from ._logging import clog
from ._storage import _KNOWN_GROUPS, GROUPS

logger = logging.getLogger(__name__)

# Handlers whose message text holds a secret (AniList code, git token): never sent to the log.
_SECRET_HANDLERS = {"man_code_cmd": "code", "git_cmd": "git"}


async def _register_group(message: Message) -> None:
    """Record a group the first time a command arrives from it (logged as NEW_GROUP)."""
    chat_id, chat_type = message.chat.id, message.chat.type
    if chat_type not in (ChatType.SUPERGROUP, ChatType.GROUP):
        return
    if chat_id not in _KNOWN_GROUPS and not await GROUPS.find_one({"_id": chat_id}):
        chat_title = getattr(message.chat, "username", None) or getattr(
            message.chat, "title", None
        )
        upsert_res = await GROUPS.update_one(
            {"_id": chat_id},
            {"$setOnInsert": {"grp": chat_title}},
            upsert=True,
        )
        if upsert_res.upserted_id is not None:
            await clog(
                "ANIBOT",
                f"Bot added to a new group\n\n{chat_title}\nID: `{chat_id}`",
                "NEW_GROUP",
            )
    _KNOWN_GROUPS[chat_id] = True


async def _spam_blocked(message: Message, user_id: int) -> bool:
    """Count this action toward the spam limit; warn, or ban and return True."""
    if user_id in OWNER:
        return False
    spam_state = await _record_spam_and_check_ban(user_id)
    if spam_state == "warn":
        try:
            await message.reply_text(
                "Stop spamming bot!!!\nElse you will be blacklisted"
            )
        except RPCError as exc:
            logger.debug("Failed to send spam warning: %s", exc)
    elif spam_state == "ban":
        try:
            await message.reply_text(
                "You have been exempted from using this bot "
                "now due to spamming (10+ actions in 10s)!!!"
                f"\nTo remove restriction plead to {html.escape(SUPPORT_CHAT)}",
                parse_mode=ParseMode.HTML,  # keeps "__" in invite links literal
            )
        except RPCError as exc:
            logger.debug("Failed to send ban notice: %s", exc)
        return True
    return False


def _refresh_caches_after(raw_cmd: str, chat_id: int) -> None:
    """Drop the guard caches a settings-changing command just made stale."""
    if raw_cmd in ("disable", "enable"):
        invalidate_disabled_cmds_cache(chat_id)
    elif raw_cmd == "dbcleanup":
        invalidate_disabled_cmds_cache(None)
        invalidate_sfw_cache(None)
        invalidate_spoiler_cache(None)
        _KNOWN_GROUPS.clear()


async def _command_disabled_here(message: Message, raw_cmd: str) -> bool:
    """True when a group disabled this command (/connected and /disconnect follow /connect)."""
    if message.chat.type == ChatType.PRIVATE:
        return False
    matched_cmd = matched_command(message) or raw_cmd
    check_cmd = "connect" if matched_cmd in ("disconnect", "connected") else matched_cmd
    return bool(check_cmd) and await is_cmd_disabled(chat_id_of(message), check_cmd)


def _secret_command_name(func, raw_cmd: str, msg_text: str = "") -> str:
    """The command name to show redacted in error reports, or "" for a normal command.

    /code carries an AniList authorization code: keep it out of error reports.
    Classify by the dispatched handler too, since overlapping prefixes can
    make the parsed command name differ from the one the filter matched.
    """
    if raw_cmd == "start" and "code_" in msg_text:
        return "start"  # /start code_<token> finishes an AniList login
    return _SECRET_HANDLERS.get(func.__name__) or (raw_cmd if raw_cmd in ("code", "git") else "")


async def _sender_ignored(message: Message, user_id) -> tuple[bool, int | None]:
    """(sender is banned, user who /connect-ed this channel or None).

    A /connect-ed channel or anonymous admin acts for the user who connected
    it, so that user's ban and spam count apply too.
    """
    if await is_user_ignored(user_id):
        return True, None
    connected_uid = None if getattr(message, "from_user", None) else await get_user_from_channel(user_id)
    if connected_uid is not None and await is_user_ignored(connected_uid):
        return True, connected_uid
    return False, connected_uid


async def _command_blocked(message: Message, user_id) -> bool:
    """True when a ban, a group's disabled command, or the spam limit stops this command."""
    ignored, connected_uid = await _sender_ignored(message, user_id)
    if ignored:
        return True
    if await _command_disabled_here(message, _extract_raw_cmd(message.text or message.caption or "")):
        return True
    spam_id = connected_uid if connected_uid is not None else user_id
    return await _spam_blocked(message, spam_id)


def control_user(func):
    """Enforce group registration, ban/disable gates, spam limits, and FloodWait retries."""
    @wraps(func)
    async def wrapper(client, message: Message):
        if getattr(message, "chat", None) is None:
            return
        chat_id = chat_id_of(message)
        await _register_group(message)
        if await _command_blocked(message, extract_user_id(message)):
            return
        msg_text = message.text or message.caption or ""
        raw_cmd = _extract_raw_cmd(msg_text)
        reply_msg = (
            message.reply_to_message if func.__name__ == "reverse_search_cmd" else None
        )
        secret_name = _secret_command_name(func, raw_cmd, msg_text)
        await _execute_with_retry(
            lambda: func(client, message),
            f"Message:\n/{secret_name} [redacted]" if secret_name else f"Message:\n{msg_text}",
            "COMMAND",
            msg=None if secret_name else message,
            replied=reply_msg,
        )
        _refresh_caches_after(raw_cmd, chat_id)

    return wrapper
