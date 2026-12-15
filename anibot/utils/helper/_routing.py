"""Command and callback decorators, spam/ban enforcement, and FloodWait retries."""

import asyncio
import html
import logging
from collections import deque
from collections.abc import Callable
from functools import wraps
from time import monotonic
from traceback import format_exc
from typing import Any, cast

from pyrogram import filters
from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import CallbackQuery, Message

from ... import BOT_NAME, OWNER, SUPPORT_CHAT, TRIGGERS, anibot
from ..tg import flood_wait_seconds
from ._format import (
    _extract_raw_cmd,
    callback_text,
    chat_id_of,
    extract_user_id,
    matched_command,
)
from ._guards import (
    _GUARD_CACHE_TTL,
    _IGNORED_GENERATION,
    _IGNORED_TTL_CACHE,
    _KNOWN_GROUPS,
    GROUPS,
    IGNORE,
    USER_RATE_LIMITS,
    get_user_from_channel,
    invalidate_disabled_cmds_cache,
    invalidate_sfw_cache,
    invalidate_spoiler_cache,
    is_cmd_disabled,
    is_user_ignored,
)
from ._logging import clog

logger = logging.getLogger(__name__)

# Handlers whose message text holds a secret (AniList code, git token): never sent to the log.
_SECRET_HANDLERS = {"man_code_cmd": "code", "git_cmd": "git"}


async def _record_spam_and_check_ban(user_id: int) -> str | None:
    """Track timestamps in a 10s sliding window; return 'ban' at >=10 events or 'warn' at 7."""
    now = monotonic()
    history = USER_RATE_LIMITS.get(user_id)
    if not isinstance(history, deque):
        history = deque()
    while history and now - history[0] > 10.0:
        history.popleft()
    history.append(now)
    USER_RATE_LIMITS[user_id] = history
    count = len(history)
    if count >= 10:
        result = await IGNORE.update_one(
            {"_id": user_id},
            {"$setOnInsert": {"_id": user_id}},
            upsert=True,
        )
        _IGNORED_GENERATION[0] += 1
        _IGNORED_TTL_CACHE[user_id] = (True, monotonic() + _GUARD_CACHE_TTL)
        # A burst can reach the limit in several handlers at once: log the ban once.
        if getattr(result, "upserted_id", None) is not None:
            await clog("ANIBOT", f"UserID: {user_id}", "BAN")
        return "ban"
    if count == 7:
        await clog("ANIBOT", f"UserID: {user_id}", "SPAM")
        return "warn"
    return None


async def _safe_delete(message: Message | None) -> None:
    if message is None:
        return
    try:
        await message.delete()
    except RPCError as exc:
        logger.debug("Failed to delete message: %s", exc)


async def _execute_with_retry(
    call: Callable[[], Any],
    error_header: str,
    log_tag: str,
    msg: Message | None = None,
    cq: CallbackQuery | None = None,
    replied: Message | None = None,
) -> None:
    """Execute a message or callback handler with FloodWait retry and safe error logging."""
    for attempt in range(2):
        try:
            await call()
            return
        except FloodWait as exc:
            if attempt == 0:
                await asyncio.sleep(flood_wait_seconds(exc))
            else:
                return
        except MessageNotModified:
            return
        except Exception:
            tb = format_exc()
            try:
                await clog(
                    "ANIBOT",
                    f"{error_header}\n\n```{tb}```",
                    log_tag,
                    msg=msg,
                    cq=cq,
                    replied=replied,
                )
            except Exception:
                try:
                    await clog("ANIBOT", tb, "FAILURE", msg=msg, cq=cq)
                except Exception:
                    logger.exception("Failed to send error report to LOG_CHANNEL_ID")
            return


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


async def _run_callback(
    func, cq: CallbackQuery, log_tag: str, client=None
) -> None:
    """Run a callback handler with retry and error reporting.

    Only the trace.moe button gets the replied-to media attached to error reports,
    because that media is the input the handler failed on.
    """
    active_client = client if client is not None else anibot
    reply_msg = (
        cq.message.reply_to_message
        if func.__name__ == "tracemoe_btn" and cq.message
        else None
    )
    await _execute_with_retry(
        lambda: func(active_client, cq),
        f"Callback:\n{callback_text(cq)}",
        log_tag,
        cq=cq,
        replied=reply_msg,
    )


async def _answer_quietly(cq: CallbackQuery, text: str, *, show_alert: bool, what: str) -> None:
    """Answer a callback; a failed answer is only worth a debug line."""
    try:
        await cq.answer(text, show_alert=show_alert)
    except RPCError as exc:
        logger.debug("Failed to answer %s callback: %s", what, exc)


def _callback_owner(cb_data: str, user_id: int) -> tuple[str, bool, bool]:
    """(owner token, pressed by its owner, token is a chat ID) for a callback_data.

    Every callback_data ends in `_<id of who asked>`. A user ID only lets that
    user press it; a chat ID (negative: channels, supergroups and basic
    groups) lets whoever /connect-ed that chat.
    """
    owner_token = cb_data.rsplit("_", 1)[-1] if "_" in cb_data else ""
    is_numeric_token = bool(owner_token) and owner_token.removeprefix("-").isdigit()
    is_channel_query = is_numeric_token and owner_token.startswith("-")
    is_owner = user_id in OWNER or (is_numeric_token and user_id == int(owner_token))
    return owner_token, is_owner, is_channel_query


async def _non_owner_may_press(
    cq: CallbackQuery, user_id: int, owner_token: str, is_channel_query: bool
) -> bool:
    """A non-owner may press only a chat's buttons, and only if they /connect-ed that chat."""
    if not is_channel_query:
        await _answer_quietly(cq, "Not your query!!!", show_alert=True, what="non-owner")
        return False
    if await get_user_from_channel(owner_token) != user_id:
        await _answer_quietly(
            cq,
            "No one can click buttons on queries made by "
            "channels unless connected with /connect!!!",
            show_alert=True,
            what="channel",
        )
        return False
    return True


async def _callback_spam_blocked(cq: CallbackQuery, user_id: int) -> bool:
    """Count the press toward spam limits; warn, or answer and return True once banned."""
    spam_state = await _record_spam_and_check_ban(user_id)
    if spam_state == "warn":
        await _answer_quietly(
            cq, "Stop spamming bot!!!\nElse you will be blacklisted", show_alert=False, what="spam warning"
        )
    elif spam_state == "ban":
        await _answer_quietly(cq, "You have been blacklisted for spamming!", show_alert=True, what="spam ban")
        return True
    return False


def check_user(func):
    """Enforce callback ownership, connected-channel access, ban/spam checks, and retries."""
    @wraps(func)
    async def wrapper(client, cq: CallbackQuery):
        if not cq.from_user:
            return
        user_id = cq.from_user.id
        if await is_user_ignored(user_id):
            return
        owner_token, is_owner, is_channel_query = _callback_owner(callback_text(cq), user_id)
        if not is_owner and not await _non_owner_may_press(cq, user_id, owner_token, is_channel_query):
            return
        if user_id not in OWNER and await _callback_spam_blocked(cq, user_id):
            return
        await _run_callback(
            func,
            cq,
            "CALLBACK" if is_owner else "CALLBACK_ANON",
            client=client,
        )

    return wrapper


# ---------------------------------------------------------------------------
# Handler registration shortcuts
# ---------------------------------------------------------------------------

# Chat/user restrictions for `on_command(..., only=...)`.
OWNER_ONLY = filters.user(cast(list[int | str], OWNER))
PRIVATE_ONLY = filters.private
NOT_PRIVATE = ~filters.private  # groups, supergroups and channels


def command_filter(*names: str):
    """Match `/name` and `/name@BotName` for every name, under any of TRIGGERS."""
    variants: list[str] = []
    for name in names:
        variants.append(name)
        if BOT_NAME:
            variants.append(f"{name}{BOT_NAME}")
    return filters.command(variants, prefixes=TRIGGERS)


def on_command(*names: str, only=None, edited: bool = True):
    """Register a command handler behind `control_user`.

    Replaces the usual four-line stack::

        @anibot.on_message(flt)
        @anibot.on_edited_message(flt)
        @control_user
        async def handler(client, message): ...

    with ``@on_command("name")``. `only` is ANDed in front of the command filter
    (e.g. OWNER_ONLY, NOT_PRIVATE). Edited messages re-run the command unless
    `edited=False`. Disabled-command, ban and spam checks all live in
    `control_user`, so handlers need not repeat them. The guarded function is
    returned, so `handler.__wrapped__` still reaches the undecorated body.
    """
    flt = command_filter(*names)
    if only is not None:
        flt = only & flt

    def decorator(func):
        guarded = control_user(func)
        anibot.on_message(flt)(guarded)
        if edited:
            anibot.on_edited_message(flt)(guarded)
        return guarded

    return decorator


def on_button(pattern: str):
    """Register a callback-query handler for `pattern` behind `check_user`.

    Shorthand for ``@anibot.on_callback_query(filters.regex(pattern))`` followed
    by ``@check_user`` (button ownership, connected channels, bans, spam).
    """

    def decorator(func):
        guarded = check_user(func)
        anibot.on_callback_query(filters.regex(pattern=pattern))(guarded)
        return guarded

    return decorator
