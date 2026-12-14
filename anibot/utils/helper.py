"""Shared bot plumbing: handler guards (spam, bans, disabled commands), AniList
GraphQL client, inline keyboards, log-channel reporting, media conversion for
reverse search, and the optional link-preview refresh job."""

import asyncio
import html
import logging
import os
import secrets
from collections import OrderedDict, deque
from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from io import BytesIO
from os.path import basename
from time import monotonic, time
from traceback import format_exc
from typing import Any, cast
from uuid import uuid4

import aiofiles
from aiohttp import ContentTypeError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pyrogram import filters
from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .. import (
    BOT_NAME,
    DOWN_PATH,
    LOG_CHANNEL_ID,
    OWNER,
    SUPPORT_CHAT,
    TRIGGERS,
    anibot,
    get_session,
)
from ..utils.db import get_collection
from .tg import flood_wait_seconds, nav_row, page_nav_row, search_last_page

logger = logging.getLogger(__name__)

AUTH_USERS = get_collection("AUTH_USERS")
IGNORE = get_collection("IGNORED_USERS")
DISABLED_CMDS = get_collection("DISABLED_CMDS")
PIC_DB = get_collection("PIC_DB")
GROUPS = get_collection("GROUPS")
CONNECTED_CHANNELS = get_collection("CONNECTED_CHANNELS")
QUERY_CACHE = get_collection("QUERY_CACHE")
OAUTH_STATES = get_collection("OAUTH_STATES")
SFW_GROUPS = get_collection("SFW_GROUPS")
# Groups that turned "Spoiler NSFW" off in /settings (it is on by default).
NSFW_UNSPOILED_GROUPS = get_collection("NSFW_UNSPOILED_GROUPS")

OAUTH_STATE_TTL_SECONDS = 600

_MAX_TG_TEXT_LEN = 4096
LISTING_CHAR_BUDGET = 3800  # leaves room under Telegram's 4096-character limit
_MAX_CALLBACK_BYTES = 64
_GUARD_CACHE_TTL = 60.0


def truncate_text(text: str, limit: int = _MAX_TG_TEXT_LEN) -> str:
    """Truncate text cleanly to fit Telegram message limits."""
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 3)] + "..."


def chunk_lines(
    lines: list[str], budget: int = LISTING_CHAR_BUDGET, sep: str = "\n"
) -> list[str]:
    """Join `lines` with `sep` into messages of at most `budget` characters each.

    Items are never split, so one item longer than `budget` gets a message of its own.
    """
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        if current and size + len(sep) + len(line) > budget:
            chunks.append(sep.join(current))
            current, size = [], 0
        size += len(line) + (len(sep) if current else 0)
        current.append(line)
    if current:
        chunks.append(sep.join(current))
    return chunks


async def cache_set(key: str, value: Any) -> None:
    """Persist callback query state to MongoDB (24h TTL) so buttons survive restarts."""
    await QUERY_CACHE.update_one(
        {"_id": key},
        {"$set": {"value": value, "created_at": datetime.now(UTC)}},
        upsert=True,
    )


async def cache_get(key: str) -> Any:
    """Fetch persisted callback query state from MongoDB if evicted from RAM."""
    doc = await QUERY_CACHE.find_one({"_id": key})
    return doc.get("value") if doc else None


async def create_oauth_state(user_id: int) -> str:
    """Create a single-use AniList OAuth `state` token bound to a Telegram user."""
    token = secrets.token_urlsafe(24)
    await OAUTH_STATES.insert_one(
        {"_id": token, "user": int(user_id), "created_at": datetime.now(UTC)}
    )
    return token


async def consume_oauth_state(token: str) -> int | None:
    """Redeem an OAuth `state` token once, returning its Telegram user ID if still valid."""
    if not token:
        return None
    doc = await OAUTH_STATES.find_one_and_delete({"_id": token})
    if not doc:
        return None
    created_at = doc.get("created_at")
    if not isinstance(created_at, datetime):
        return None
    if created_at.tzinfo is None:  # PyMongo returns naive UTC datetimes by default
        created_at = created_at.replace(tzinfo=UTC)
    age_seconds = (datetime.now(UTC) - created_at).total_seconds()
    if age_seconds > OAUTH_STATE_TTL_SECONDS:
        return None
    user_id = doc.get("user")
    return int(user_id) if user_id is not None else None


class BoundedDict(OrderedDict):
    """In-memory LRU-bounded dict to prevent unbounded RAM growth."""

    def __init__(self, maxsize: int = 500):
        if maxsize <= 0:
            raise ValueError("maxsize must be positive")
        super().__init__()
        self.maxsize = maxsize

    def __getitem__(self, key):
        value = super().__getitem__(key)
        self.move_to_end(key)
        return value

    def get(self, key, default=None):
        if key in self:
            return self[key]
        return default

    def __setitem__(self, key, value):
        if key in self:
            self.move_to_end(key)
        super().__setitem__(key, value)
        while len(self) > self.maxsize:
            self.popitem(last=False)


USER_RATE_LIMITS: BoundedDict = BoundedDict(maxsize=2000)
INLINE_RATE_LIMITS: BoundedDict = BoundedDict(maxsize=2000)
_IGNORED_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
_DISABLED_CMDS_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
# Group chats already confirmed to be in GROUPS. Registration never expires on its
# own (only /dbcleanup removes groups, and it clears this), so no TTL is needed;
# it saves one MongoDB lookup per command sent in a group.
_KNOWN_GROUPS: BoundedDict = BoundedDict(maxsize=5000)


async def is_user_ignored(user_id: int) -> bool:
    """Check whether user_id is in IGNORED_USERS with a 60s in-memory TTL cache."""
    now = monotonic()
    cached = _IGNORED_TTL_CACHE.get(user_id)
    if cached is not None and now < cached[1]:
        return cached[0]
    ignored = (await IGNORE.find_one({"_id": user_id})) is not None
    _IGNORED_TTL_CACHE[user_id] = (ignored, now + _GUARD_CACHE_TTL)
    return ignored


def invalidate_ignored_user_cache(user_id: int | None = None) -> None:
    """Invalidate cached IGNORED_USERS state for one user (or all users if None)."""
    if user_id is None:
        _IGNORED_TTL_CACHE.clear()
    else:
        _IGNORED_TTL_CACHE.pop(user_id, None)


async def get_disabled_cmds(chat_id: int) -> frozenset[str]:
    """Fetch disabled commands for chat_id with a 60s in-memory TTL cache."""
    now = monotonic()
    cached = _DISABLED_CMDS_TTL_CACHE.get(chat_id)
    if cached is not None and now < cached[1]:
        return cached[0]
    doc = await DISABLED_CMDS.find_one({"_id": chat_id})
    raw_list = (doc.get("cmd_list") or "") if doc else ""
    cmds = frozenset(raw_list.split())
    _DISABLED_CMDS_TTL_CACHE[chat_id] = (cmds, now + _GUARD_CACHE_TTL)
    return cmds


async def is_cmd_disabled(chat_id: int, cmd_name: str) -> bool:
    """Return True if cmd_name is disabled in chat_id (60s TTL cached)."""
    if not cmd_name:
        return False
    return cmd_name.lower() in await get_disabled_cmds(chat_id)


def invalidate_disabled_cmds_cache(chat_id: int | None = None) -> None:
    """Invalidate cached DISABLED_CMDS set for one chat (or all chats if None)."""
    if chat_id is None:
        _DISABLED_CMDS_TTL_CACHE.clear()
    else:
        _DISABLED_CMDS_TTL_CACHE.pop(chat_id, None)


_SFW_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
# Bumped on every toggle or invalidation, so a slow DB read can't overwrite a newer state.
_SFW_GENERATION = [0]


def chat_id_of(message: Any) -> int:
    """`message.chat.id`: Telegram always sends it, kurigram only types it as optional."""
    return cast(int, message.chat.id)


def callback_chat_id(cq: Any) -> int:
    """Chat of a callback's message, or the presser's id for inline-message callbacks."""
    return chat_id_of(cq.message) if cq.message else cq.from_user.id


def callback_text(cq: Any) -> str:
    """A callback query's data as text ("" when it has none)."""
    data = getattr(cq, "data", None) or ""
    return data if isinstance(data, str) else data.decode("utf-8", "replace")


def _chat_id_or_none(chat_id: Any) -> int | None:
    try:
        return int(chat_id) if chat_id is not None else None
    except (TypeError, ValueError):
        return None


async def is_sfw_chat(chat_id: Any) -> bool:
    """True if this group turned on the 18+ filter in /settings (an SFW_GROUPS entry).

    The one place every plugin asks this. Answers are cached for 60s like the other
    guard checks. The /settings toggle writes its new state straight into the cache
    (`remember_sfw_state`) and /dbcleanup clears it, so a change made through the
    bot applies on the very next message.
    """
    group_id = _chat_id_or_none(chat_id)
    if group_id is None:
        return False
    now = monotonic()
    cached = _SFW_TTL_CACHE.get(group_id)
    if cached is not None and now < cached[1]:
        return cached[0]
    generation = _SFW_GENERATION[0]
    filtered = (await SFW_GROUPS.find_one({"_id": group_id})) is not None
    if _SFW_GENERATION[0] == generation:  # no toggle landed while we read
        _SFW_TTL_CACHE[group_id] = (filtered, monotonic() + _GUARD_CACHE_TTL)
    return filtered


def remember_sfw_state(chat_id: Any, filtered: bool) -> None:
    """Store a group's new 18+ filter state right after /settings changes it."""
    group_id = _chat_id_or_none(chat_id)
    if group_id is not None:
        _SFW_GENERATION[0] += 1
        _SFW_TTL_CACHE[group_id] = (filtered, monotonic() + _GUARD_CACHE_TTL)


def invalidate_sfw_cache(chat_id: Any = None) -> None:
    """Forget the cached 18+ filter state for one chat (or all chats if None)."""
    group_id = _chat_id_or_none(chat_id)
    _SFW_GENERATION[0] += 1
    if group_id is None:
        _SFW_TTL_CACHE.clear()
    else:
        _SFW_TTL_CACHE.pop(group_id, None)


_SPOILER_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
# Bumped on every toggle or invalidation, so a slow DB read can't overwrite a newer state.
_SPOILER_GENERATION = [0]


async def spoiler_nsfw_chat(chat_id: Any) -> bool:
    """True when 18+ media in this chat goes behind a spoiler ("Spoiler NSFW" in
    /settings). On by default, and always on outside groups. Cached like `is_sfw_chat`.
    """
    group_id = _chat_id_or_none(chat_id)
    if group_id is None or group_id > 0:
        return True
    cached = _SPOILER_TTL_CACHE.get(group_id)
    if cached is not None and monotonic() < cached[1]:
        return cached[0]
    generation = _SPOILER_GENERATION[0]
    spoiler = (await NSFW_UNSPOILED_GROUPS.find_one({"_id": group_id})) is None
    if _SPOILER_GENERATION[0] == generation:  # no toggle landed while we read
        _SPOILER_TTL_CACHE[group_id] = (spoiler, monotonic() + _GUARD_CACHE_TTL)
    return spoiler


def remember_spoiler_state(chat_id: Any, spoiler: bool) -> None:
    """Store a group's new "Spoiler NSFW" state right after /settings changes it."""
    group_id = _chat_id_or_none(chat_id)
    if group_id is not None:
        _SPOILER_GENERATION[0] += 1
        _SPOILER_TTL_CACHE[group_id] = (spoiler, monotonic() + _GUARD_CACHE_TTL)


def invalidate_spoiler_cache(chat_id: Any = None) -> None:
    """Forget the cached "Spoiler NSFW" state for one chat (or all chats if None)."""
    group_id = _chat_id_or_none(chat_id)
    _SPOILER_GENERATION[0] += 1
    if group_id is None:
        _SPOILER_TTL_CACHE.clear()
    else:
        _SPOILER_TTL_CACHE.pop(group_id, None)


def _update_chat_id(update: Any) -> int | None:
    """Chat id of a Message or of a CallbackQuery's message (None for inline ones)."""
    chat = getattr(update, "chat", None) or getattr(getattr(update, "message", None), "chat", None)
    return getattr(chat, "id", None)


async def nsfw_spoiler(update_or_chat: Any, adult: bool) -> bool:
    """Whether 18+ media sent in reply to `update_or_chat` (a Message, CallbackQuery
    or chat id) goes behind a spoiler: only when `adult` and the chat wants it."""
    if not adult:
        return False
    chat_id = update_or_chat if isinstance(update_or_chat, int) else _update_chat_id(update_or_chat)
    return await spoiler_nsfw_chat(chat_id)


def clear_guard_caches() -> None:
    """Forget every cached ban, disabled-command, 18+ filter/spoiler and known-group answer."""
    invalidate_ignored_user_cache(None)
    invalidate_disabled_cmds_cache(None)
    invalidate_sfw_cache(None)
    invalidate_spoiler_cache(None)
    _KNOWN_GROUPS.clear()


def _extract_raw_cmd(text: str) -> str:
    """Extract lowercase command name from message text if prefixed by TRIGGERS."""
    stripped = text.lstrip()
    if not stripped:
        return ""
    for prefix in sorted(TRIGGERS, key=len, reverse=True):
        if stripped.startswith(prefix):
            remainder = stripped[len(prefix):]
            if not remainder or remainder[0].isspace():
                return ""
            token = remainder.split(None, 1)[0]
            return token.split("@", 1)[0].lower()
    return ""


def matched_command(message: Message) -> str:
    """Name of the command the handler's filter matched, lowercased, without `@bot`.

    Pyrogram's command filter stores it in `message.command[0]`. That is the name
    to check against /disable: the raw text can differ, e.g. `/animeHanabiBot`
    (the filter accepts the bot mention without `@`) or overlapping TRIGGERS.
    """
    matched = getattr(message, "command", None)
    if isinstance(matched, list) and matched and isinstance(matched[0], str):
        return matched[0].split("@", 1)[0].lower()
    return ""


def get_thread_id(message: Message | None) -> int | None:
    """Return forum topic thread ID only if the message belongs to a forum topic.

    Kurigram flags topic messages with `topic_message` (the Bot API's
    `is_topic_message` is not set). Thread 1 is the General topic, which takes
    no thread ID when sending, so it counts as no topic.
    """
    if message is None or not getattr(message, "topic_message", False):
        return None
    thread_id = getattr(message, "message_thread_id", None)
    if not isinstance(thread_id, int) or thread_id <= 1:
        return None
    return thread_id


###### credits to @deleteduser420 on tg, code from USERGE-X ######


def rand_key() -> str:
    """Return a short collision-resistant hex key safe for 64-byte callback_data."""
    return uuid4().hex[:6]


def _checked_cb(callback_data: str) -> str:
    """Warn if callback_data exceeds Telegram's 64-byte limit."""
    byte_len = len(callback_data.encode("utf-8"))
    if byte_len > _MAX_CALLBACK_BYTES:
        logger.warning(
            "callback_data exceeds %d bytes (%d bytes): %s",
            _MAX_CALLBACK_BYTES,
            byte_len,
            callback_data,
        )
    return callback_data


async def _record_spam_and_check_ban(user_id: int) -> str | None:
    """Track timestamps in a 10s sliding window; return 'ban' at >=10 events or 'warn' at 7."""
    now = time()
    history = USER_RATE_LIMITS.get(user_id)
    if not isinstance(history, deque):
        history = deque()
    while history and now - history[0] > 10.0:
        history.popleft()
    history.append(now)
    USER_RATE_LIMITS[user_id] = history
    count = len(history)
    if count >= 10:
        await IGNORE.update_one(
            {"_id": user_id},
            {"$setOnInsert": {"_id": user_id}},
            upsert=True,
        )
        _IGNORED_TTL_CACHE[user_id] = (True, monotonic() + _GUARD_CACHE_TTL)
        await clog("ANIBOT", f"UserID: {user_id}", "BAN")
        return "ban"
    if count == 7:
        await clog("ANIBOT", f"UserID: {user_id}", "SPAM")
        return "warn"
    return None


# Telegram sends an inline query on (almost) every keystroke, so typing a long title
# legitimately produces bursts. This limit only answers with nothing for a moment;
# it never bans, logs, or touches the command spam counter.
_INLINE_WINDOW_SECONDS = 10.0
_INLINE_MAX_QUERIES = 30


def is_inline_throttled(user_id: int) -> bool:
    """Return True if user_id sent more than _INLINE_MAX_QUERIES inline queries in the window."""
    if not user_id or user_id in OWNER:
        return False
    now = monotonic()
    history = INLINE_RATE_LIMITS.get(user_id)
    if not isinstance(history, deque):
        history = deque()
    while history and now - history[0] > _INLINE_WINDOW_SECONDS:
        history.popleft()
    if len(history) >= _INLINE_MAX_QUERIES:
        INLINE_RATE_LIMITS[user_id] = history
        return True
    history.append(now)
    INLINE_RATE_LIMITS[user_id] = history
    return False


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


def forget_known_group(chat_id: Any) -> None:
    """Drop a group from the registered-groups cache, so its next command registers it again."""
    _KNOWN_GROUPS.pop(chat_id, None)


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
    elif raw_cmd in ("mute", "unmute"):
        invalidate_ignored_user_cache(None)


async def _command_disabled_here(message: Message, raw_cmd: str) -> bool:
    """True when a group disabled this command (/connected and /disconnect follow /connect)."""
    if message.chat.type == ChatType.PRIVATE:
        return False
    matched_cmd = matched_command(message) or raw_cmd
    check_cmd = "connect" if matched_cmd in ("disconnect", "connected") else matched_cmd
    return bool(check_cmd) and await is_cmd_disabled(chat_id_of(message), check_cmd)


def _secret_command_name(func, raw_cmd: str) -> str:
    """The command name to show redacted in error reports, or "" for a normal command.

    /code carries an AniList authorization code: keep it out of error reports.
    Classify by the dispatched handler too, since overlapping prefixes can
    make the parsed command name differ from the one the filter matched.
    """
    return _SECRET_HANDLERS.get(func.__name__) or (raw_cmd if raw_cmd in ("code", "git") else "")


def control_user(func):
    """Enforce group registration, ban/disable gates, spam limits, and FloodWait retries."""
    @wraps(func)
    async def wrapper(client, message: Message):
        if getattr(message, "chat", None) is None:
            return
        chat_id = chat_id_of(message)
        await _register_group(message)
        user_id = extract_user_id(message)
        if await is_user_ignored(user_id):
            return
        msg_text = message.text or message.caption or ""
        raw_cmd = _extract_raw_cmd(msg_text)
        if await _command_disabled_here(message, raw_cmd):
            return
        if await _spam_blocked(message, user_id):
            return
        reply_msg = (
            message.reply_to_message if func.__name__ == "reverse_search_cmd" else None
        )
        secret_name = _secret_command_name(func, raw_cmd)
        secret_cmd = bool(secret_name)
        await _execute_with_retry(
            lambda: func(client, message),
            f"Message:\n/{secret_name} [redacted]" if secret_cmd else f"Message:\n{msg_text}",
            "COMMAND",
            msg=None if secret_cmd else message,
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


async def _non_owner_may_press(cq: CallbackQuery, user_id: int, owner_token: str, is_channel_query: bool) -> bool:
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


async def _exec_args(*args: str) -> tuple[str, str, int, int]:
    """Execute a subprocess without a shell, returning (stdout, stderr, returncode, pid)."""
    if not args:
        return ("", "Empty command", 1, 0)
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return ("", f"Executable not found: {args[0]}", 127, 0)
    stdout, stderr = await process.communicate()
    return (
        stdout.decode("utf-8", "replace").strip(),
        stderr.decode("utf-8", "replace").strip(),
        process.returncode or 0,
        process.pid,
    )


async def _fail_status(status_msg: Message, text: str) -> None:
    """Show an error on the status message for 5 seconds, then delete it."""
    await status_msg.edit_text(text)
    await asyncio.sleep(5)
    await _safe_delete(status_msg)


def _remove_if_exists(path: str) -> None:
    if os.path.exists(path):
        os.remove(path)


def _sticker_kind(sticker, downloaded_path: str) -> str | None:
    """Classify a sticker as "tgs" (Lottie), "video" (WebM) or "webp"; None for non-stickers.

    Telegram's flags are not always set, so the file extension is checked as a fallback.
    """
    if not sticker:
        return None
    names = ((sticker.file_name or "").lower(), downloaded_path.lower())
    if getattr(sticker, "is_animated", False) or any(n.endswith(".tgs") for n in names):
        return "tgs"
    if getattr(sticker, "is_video", False) or any(n.endswith(".webm") for n in names):
        return "video"
    if any(n.endswith(".webp") for n in names):
        return "webp"
    return None


async def _convert_or_fail(
    convert, downloaded: str, output_path: str, status_msg: Message, failure_text: str
) -> str | None:
    """Run `convert()`, always drop the download, and return output_path if it is non-empty."""
    try:
        await convert()
    finally:
        _remove_if_exists(downloaded)
    if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        return output_path
    _remove_if_exists(output_path)
    await _fail_status(status_msg, failure_text)
    return None


async def media_to_image(
    client, _message: Message, status_msg: Message, replied: Message
) -> str | None:
    """Download photo/sticker/GIF/video and return a local image path for reverse search."""
    media = (
        replied.photo
        or replied.sticker
        or replied.animation
        or replied.video
    )
    if not media:
        await _fail_status(status_msg, "Media Type Is Invalid !")
        return None

    os.makedirs(DOWN_PATH, exist_ok=True)
    downloaded = await client.download_media(
        media,
        file_name=os.path.join(DOWN_PATH, rand_key()),
    )
    if not downloaded or not os.path.exists(downloaded):
        await _fail_status(status_msg, "Failed to download media.")
        return None

    out_dir = os.path.dirname(downloaded) or DOWN_PATH
    kind = _sticker_kind(replied.sticker, downloaded)

    if kind == "tgs":
        png_file = os.path.join(out_dir, f"{rand_key()}.png")
        return await _convert_or_fail(
            lambda: _exec_args(
                "lottie_convert.py", "--frame", "0", "-if", "lottie", "-of", "png",
                downloaded, png_file,
            ),
            downloaded, png_file, status_msg,
            "Failed to convert animated sticker to image.",
        )

    if kind == "video" or replied.animation or replied.video:
        await status_msg.edit_text("`Converting Media To Image ...`")
        jpg_file = os.path.join(out_dir, f"{rand_key()}.jpg")
        return await _convert_or_fail(
            lambda: take_screen_shot(downloaded, 0, jpg_file),
            downloaded, jpg_file, status_msg,
            "Failed to extract image frame from media.",
        )

    if kind == "webp":
        # Renamed, not converted: the bytes stay WebP under a .png name, which the
        # trace.moe / SauceNAO uploads have been accepting.
        png_file = os.path.join(out_dir, f"{rand_key()}.png")
        try:
            os.replace(downloaded, png_file)
        except OSError:
            _remove_if_exists(downloaded)
            await _fail_status(status_msg, "```Sticker not found...```")
            return None
        return png_file

    return downloaded


async def take_screen_shot(
    video_file: str, duration: float, path: str = ""
) -> str | None:
    """Extract a single frame from a video/animation using ffmpeg."""
    logger.debug(
        "Extracting frame from %s at duration=%s",
        video_file,
        duration,
    )
    os.makedirs(DOWN_PATH, exist_ok=True)
    thumb_image_path = path or os.path.join(
        DOWN_PATH, f"{basename(video_file)}.jpg"
    )
    _, stderr, returncode, _ = await _exec_args(
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        str(duration),
        "-i",
        video_file,
        "-vframes",
        "1",
        thumb_image_path,
    )
    if returncode != 0 and stderr:
        logger.warning("ffmpeg screenshot error: %s", stderr)
    if os.path.exists(thumb_image_path) and os.path.getsize(thumb_image_path) > 0:
        return thumb_image_path
    if os.path.exists(thumb_image_path):
        os.remove(thumb_image_path)
    return None


##################################################################


def extract_user_id(message: Message) -> int:
    """Return user ID from message, falling back to sender_chat or chat ID."""
    if getattr(message, "from_user", None):
        return message.from_user.id
    if getattr(message, "sender_chat", None):
        return cast(int, message.sender_chat.id)
    return chat_id_of(message)


async def resolve_users(message: Message) -> tuple[int, int]:
    """Return (display_user_id, auth_user_id) resolving connected channels."""
    if getattr(message, "from_user", None):
        uid = message.from_user.id
        return uid, uid
    uid = extract_user_id(message)
    ufc = await get_user_from_channel(uid)
    return uid, (ufc if ufc is not None else uid)


async def get_user_from_channel(cid) -> int | None:
    """Return the Telegram user ID that /connect-ed channel `cid`, or None."""
    if cid is None:
        return None
    doc = await CONNECTED_CHANNELS.find_one({"_id": str(cid)})
    # Links made before ownership checks keep working; a verified owner can
    # replace them with /connect.
    return doc.get("usr") if doc else None


async def query_anilist_graphql(
    query: str,
    vars_: dict,
    auth: bool = False,
    user: int | None = None,
) -> dict:
    """Execute an AniList GraphQL request with optional auth token and retry logic."""
    url = "https://graphql.anilist.co"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if auth and user is not None:
        auth_doc = await AUTH_USERS.find_one({"id": int(user)})
        if auth_doc and auth_doc.get("token"):
            headers["Authorization"] = f"Bearer {auth_doc['token']}"
    session = await get_session()
    payload = {"query": query, "variables": vars_}
    for attempt in range(2):
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status in (429, 502, 503, 504) and attempt == 0:
                retry_header = resp.headers.get("Retry-After", "2")
                delay = min(max(int(retry_header) if retry_header.isdigit() else 2, 1), 5)
                await asyncio.sleep(delay)
                continue
            try:
                data = await resp.json(content_type=None)
            except (ContentTypeError, ValueError):  # ValueError covers JSONDecodeError
                return {
                    "errors": [
                        {"message": f"AniList API error (HTTP {resp.status})"}
                    ],
                    "data": {},
                }
            if isinstance(data, dict):
                return data
            return {
                "errors": [{"message": "Unexpected AniList API response"}],
                "data": {},
            }
    return {"errors": [{"message": "AniList API unavailable"}], "data": {}}


_COUNTRY_FLAGS = {
    "JP": "\U0001F1EF\U0001F1F5",
    "CN": "\U0001F1E8\U0001F1F3",
    "KR": "\U0001F1F0\U0001F1F7",
    "TW": "\U0001F1F9\U0001F1FC",
}


def country_to_flag(country) -> str:
    """Return Unicode regional flag emoji for a 2-letter country code, or ''."""
    return _COUNTRY_FLAGS.get(country, "")


def ordinal_suffix(num) -> str:
    """Return English ordinal suffix ('st', 'nd', 'rd', 'th') for an integer."""
    num_str = str(num).strip()
    if not num_str:
        return "th"
    if len(num_str) >= 2 and num_str[-2] == "1":
        return "th"
    return {"1": "st", "2": "nd", "3": "rd"}.get(num_str[-1], "th")


def format_duration_ms(duration_ms) -> str:
    """Convert a millisecond duration into a human-readable string."""
    total_ms = max(0, int(duration_ms))
    if total_ms == 0:
        return "0 Seconds"
    seconds, milliseconds = divmod(total_ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = []
    if days:
        parts.append(f"{days} Days")
    if hours:
        parts.append(f"{hours} Hours")
    if minutes:
        parts.append(f"{minutes} Minutes")
    if seconds:
        parts.append(f"{seconds} Seconds")
    if milliseconds:
        parts.append(f"{milliseconds} ms")
    return ", ".join(parts)


def format_countdown(seconds_left) -> str:
    """Format an airing countdown in days, hours and minutes, dropping seconds.

    Under a minute (and above zero) reads as "Less than a minute"; zero or less is "".
    """
    total = max(0, int(seconds_left))
    if total == 0:
        return ""
    if total < 60:
        return "Less than a minute"
    return format_duration_ms((total // 60) * 60 * 1000)


async def _send_log_with_retry(coro_factory: Callable[[], Any]) -> None:
    try:
        await coro_factory()
    except FloodWait as exc:
        await asyncio.sleep(flood_wait_seconds(exc))
        await coro_factory()


async def clog(
    name: str,
    text: str,
    tag: str,
    msg: Message | None = None,
    cq: CallbackQuery | None = None,
    replied: Message | None = None,
    file: str | None = None,
    send_as_file: str | None = None,
) -> None:
    """Send formatted log message and optional trace/media attachments to LOG_CHANNEL_ID."""
    log = f"#{name.upper()}  #{tag.upper()}\n\n{text}"
    overflow_text: str | None = None
    if len(log) > _MAX_TG_TEXT_LEN:
        overflow_text = log
        log = log[: _MAX_TG_TEXT_LEN - 32] + "\n...[truncated]"

    await _send_log_with_retry(
        lambda: anibot.send_message(chat_id=LOG_CHANNEL_ID, text=log)
    )

    if overflow_text is not None:
        await _log_text_file(overflow_text, "full_log.txt")

    if msg or cq:
        chunks = [str(update) for update in (msg, cq) if update]
        await _log_text_file("\n\n\n\n".join(chunks) + "\n\n\n\n", "query_data.txt")

    if replied:
        await _log_replied_media(replied)

    if file:
        await _send_log_with_retry(
            lambda: anibot.send_document(LOG_CHANNEL_ID, file)
        )

    if send_as_file:
        await _log_text_file(str(send_as_file), "dataInQuestion.txt")


async def _log_text_file(text: str, filename: str) -> None:
    """Send `text` to the log channel as a document named `filename`."""
    def _send():
        buf = BytesIO(text.encode("utf-8"))
        buf.name = filename
        return anibot.send_document(LOG_CHANNEL_ID, buf)

    await _send_log_with_retry(_send)


async def _log_replied_media(replied: Message) -> None:
    """Forward the replied photo/sticker/GIF/video to the log channel as a file."""
    media = replied.photo or replied.sticker or replied.animation or replied.video
    if not media:
        return
    media_path: str | None = None
    try:
        downloaded = await anibot.download_media(media)
        media_path = downloaded if isinstance(downloaded, str) else None
        if media_path:
            await _send_log_with_retry(lambda: anibot.send_document(LOG_CHANNEL_ID, media_path))
    finally:
        if media_path and os.path.exists(media_path):
            os.remove(media_path)


def _scheduled_buttons(day_idx: int, user: int | str) -> list:
    """Previous/next weekday buttons for the airing schedule (Monday=0 .. Sunday=6)."""
    has_prev, has_next = day_idx > 0, day_idx < 6
    row = nav_row(
        _checked_cb(f"sched_{day_idx - 1}_{user}") if has_prev else None,
        _checked_cb(f"sched_{day_idx + 1}_{user}") if has_next else None,
        prev_label=get_weekday_name(day_idx - 1) if has_prev else "",
        next_label=get_weekday_name(day_idx + 1) if has_next else "",
    )
    return [row] if row else []


def _relation_buttons(result: list | tuple, auth: bool, user: int | str) -> list:
    """Prequel/Sequel buttons from `get_anime`'s result[3] and result[4] media IDs."""

    def related_cb(idx: int) -> str | None:
        if len(result) > idx and result[idx] not in (None, "None"):
            return _checked_cb(f"btn_{result[idx]}_{auth}_{user}")
        return None

    row = nav_row(related_cb(3), related_cb(4), prev_label="Prequel", next_label="Sequel")
    return [row] if row else []


def _pagination_buttons(
    media: str, query_suffix: str, list_page: int, has_next: bool | int, auth: bool, user: int | str
) -> list:
    """«/Prev/Next/» buttons for a paginated search result (`page_` callbacks).

    `has_next` is the parser's `has_next_value`: an int carries AniList's lastPage.
    """
    last_page = search_last_page(has_next)
    row = page_nav_row(
        list_page,
        bool(has_next),
        _checked_cb(f"page_{media}{query_suffix}_{list_page - 1}_{auth}_{user}"),
        _checked_cb(f"page_{media}{query_suffix}_{list_page + 1}_{auth}_{user}"),
        _checked_cb(f"page_{media}{query_suffix}_1_{auth}_{user}"),
        _checked_cb(f"page_{media}{query_suffix}_{last_page}_{auth}_{user}")
        if last_page is not None
        else None,
    )
    return [row] if row else []


def _media_info_rows(
    media: str, result: list | tuple, suffix: str, auth: bool, user: int | str, hide_adult: bool
) -> list:
    """The info rows at the top of a `get_btns` keyboard (Characters, Description, More Info...)."""
    buttons: list = []
    if media == "ANIME" and not hide_adult:
        buttons.append([
            InlineKeyboardButton(
                "Characters",
                callback_data=_checked_cb(
                    f"char_{result[2][0]}_ANI{suffix}_{auth}_1_{user}"
                ),
            ),
            InlineKeyboardButton(
                "Description",
                callback_data=_checked_cb(
                    f"desc_{result[2][0]}_ANI{suffix}_{auth}_{user}"
                ),
            ),
            InlineKeyboardButton(
                "List Series",
                callback_data=_checked_cb(
                    f"ls_{result[2][0]}_ANI{suffix}_{auth}_{user}"
                ),
            ),
        ])
    elif media == "CHARACTER":
        buttons.append([
            InlineKeyboardButton(
                "Description",
                callback_data=_checked_cb(
                    f"desc_{result[2][0]}_CHAR{suffix}_{auth}_{user}"
                ),
            )
        ])
        buttons.append([
            InlineKeyboardButton(
                "List Series",
                callback_data=_checked_cb(
                    f"lsc_{result[2][0]}{suffix}_{auth}_{user}"
                ),
            )
        ])
    elif media == "SCHEDULED":
        buttons.extend(_scheduled_buttons(result[0], user))
    elif media == "MANGA" and not hide_adult:
        buttons.append([InlineKeyboardButton("More Info", url=result[1][2])])
    elif media == "AIRING" and not hide_adult:
        buttons.append([InlineKeyboardButton("More Info", url=result[1][0])])

    return buttons


def get_btns(
    media: str,
    user: int | str,
    result: list | tuple,
    list_query: str | None = None,
    list_page: int | None = None,
    auth: bool = False,
    hide_adult: bool = False,
) -> InlineKeyboardMarkup:
    """Build inline action and pagination keyboard for AniList/schedule cards.

    `result` is the tuple returned by the matching `data_parser` getter, read by
    position:

    - ANIME: `get_anime` -> (banner, caption, meta, prequel_id, sequel_id), or
      `get_anilist` -> (banner, [caption, has_next], meta)
    - MANGA: (banner, [caption, has_next, site_url], meta)
    - AIRING: ([cover, caption], [site_url, has_next], meta)
    - CHARACTER: (image, [caption, has_next], [char_id, is_fav])
    - SCHEDULED: (weekday_index, ...)

    where meta is [media_id, in_list, list_entry_id, is_fav, "True"/"False" adult].
    `list_query`/`list_page` are set for paginated searches and are threaded into
    every callback so a button can rebuild the same page. `hide_adult` is set when
    an 18+ card is being hidden in a filtered group; it then drops the buttons
    that would reveal the content.

    Other keyboards (archive, staff, trace.moe, SauceNAO, browse...)
    have their own builders next to their handlers; they share the row pieces
    in `utils/tg.py` (`nav_row`, `page_nav_row`, `tab_button`) instead of being
    folded into this function.
    """
    query_suffix = f"_{list_query}" if list_query is not None else ""
    page_suffix = f"_{list_page}" if list_page is not None else ""
    buttons = _media_info_rows(media, result, f"{query_suffix}{page_suffix}", auth, user, hide_adult)
    if auth is True and media != "SCHEDULED" and not hide_adult:
        buttons.append(
            get_auth_btns(media, user, result[2], list_page=list_page, list_query=list_query)
        )
    buttons.extend(_relation_buttons(result, auth, user))
    if list_query is not None and list_page is not None and len(result) > 1:
        buttons.extend(
            _pagination_buttons(
                media, query_suffix, int(list_page), result[1][1], auth, user
            )
        )
    return InlineKeyboardMarkup(buttons)


def get_auth_btns(
    media: str,
    user: int | str,
    data: list,
    list_query: str | None = None,
    list_page: int | None = None,
) -> list:
    """Build authenticated Favourite, List Status, and Progress buttons.

    `data` is the meta list described in `get_btns`: [char_id, is_fav] for
    characters, else [media_id, in_list, list_entry_id, is_fav, adult].
    """
    buttons = []
    query_suffix = f"_{list_query}" if list_query is not None else ""
    page_suffix = f"_{list_page}" if list_page is not None else ""
    if media == "CHARACTER":
        buttons.append(
            InlineKeyboardButton(
                text="Add to Favs" if data[1] is not True else "Remove from Favs",
                callback_data=_checked_cb(f"fav_{media}_{data[0]}{query_suffix}{page_suffix}_{user}"),
            )
        )
    else:
        buttons.append(
            InlineKeyboardButton(
                text="Add to Favs" if data[3] is not True else "Remove from Favs",
                callback_data=_checked_cb(f"fav_{media}_{data[0]}{query_suffix}{page_suffix}_{user}"),
            )
        )
        buttons.append(
            InlineKeyboardButton(
                text="Add to List" if data[1] is False else "Update in List",
                callback_data=_checked_cb(
                    f"lsadd_{media}_{data[0]}{query_suffix}{page_suffix}_{user}"
                    if data[1] is False
                    else f"lsupdt_{media}_{data[0]}_{data[2]}{query_suffix}{page_suffix}_{user}"
                ),
            )
        )
        if media in ("ANIME", "MANGA"):
            buttons.append(
                InlineKeyboardButton(
                    text="Progress",
                    callback_data=_checked_cb(f"progmenu_{media}_{data[0]}_{user}"),
                )
            )
            if data[1] is True:  # AniList only scores entries already in the user's list
                buttons.append(
                    InlineKeyboardButton(
                        text="Score",
                        callback_data=_checked_cb(f"scoremenu_{media}_{data[0]}_{user}"),
                    )
                )
    return buttons


def get_progress_buttons(
    media: str, media_id: int, current: int, total: int | None, user: int
) -> InlineKeyboardMarkup:
    """Build +/- progress buttons scaled to total episodes/chapters."""
    effective_total = total if (total is not None and total > 0) else None
    steps = [1]
    for step in (10, 100, 1000):
        if effective_total is None or effective_total >= step:
            steps.append(step)

    def _clamp(val: int) -> int:
        val = max(0, val)
        return min(effective_total, val) if effective_total is not None else val

    pos_row = [
        InlineKeyboardButton(
            f"+{step}",
            callback_data=_checked_cb(
                f"prog_{media}_{media_id}_{_clamp(current + step)}_{user}"
            ),
        )
        for step in steps
    ]
    neg_row = [
        InlineKeyboardButton(
            f"-{step}",
            callback_data=_checked_cb(
                f"prog_{media}_{media_id}_{_clamp(current - step)}_{user}"
            ),
        )
        for step in steps
    ]
    action_row = [
        InlineKeyboardButton(
            "Set 0",
            callback_data=_checked_cb(f"prog_{media}_{media_id}_0_{user}"),
        ),
        InlineKeyboardButton(
            "Apply",
            callback_data=_checked_cb(f"progapply_{media}_{media_id}_{current}_{user}"),
        ),
        InlineKeyboardButton(
            "Close",
            callback_data=_checked_cb(f"progclose_{user}"),
        ),
    ]
    return InlineKeyboardMarkup([pos_row, neg_row, action_row])


_DAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
_SEASONS = ("WINTER", "SPRING", "SUMMER", "FALL")


def get_weekday_name(day_index: int) -> str:
    """Return weekday name for 0-based index (0=Monday .. 6=Sunday)."""
    return _DAYS[day_index]


def get_current_season(future: bool = False) -> tuple[str, int]:
    """Return the current (or next when `future=True`) AniList season and year."""
    now = datetime.now(UTC)
    month = now.month + (3 if future else 0)
    year = now.year + (1 if month > 12 else 0)
    month = ((month - 1) % 12) + 1
    return _SEASONS[(month - 1) // 3], year


#### Update Pics cache using @webpagebot ####
# Telegram caches link previews (and the poster images AniList cards send by URL),
# so a changed poster can keep showing the old image. When USER_SESSION is set,
# cover URLs used by the bot are queued here; once a month each one is sent to
# Saved Messages twice (plain and with a cache-busting query) and, if the two
# images differ, @webpagebot is asked to refresh Telegram's cached copy. PIC_DB
# records which URLs were already handled this month.
PIC_LS: list[str] = []


async def _user_call(coro_factory: Callable[[], Any]):
    """Run a user-client Telegram call with ConnectionError and FloodWait retry."""
    for attempt in range(2):
        try:
            return await coro_factory()
        except FloodWait as exc:
            if attempt == 0:
                await asyncio.sleep(flood_wait_seconds(exc))
            else:
                raise
        except ConnectionError:
            if attempt == 0:
                await asyncio.sleep(5)
            else:
                raise


async def _files_differ(first_path: Any, second_path: Any) -> bool:
    """True if both downloads exist and their bytes differ."""
    if not (
        isinstance(first_path, str) and isinstance(second_path, str)
        and os.path.exists(first_path) and os.path.exists(second_path)
    ):
        return False
    async with aiofiles.open(first_path, "rb") as first_file:
        first_bytes = await first_file.read()
    async with aiofiles.open(second_path, "rb") as second_file:
        second_bytes = await second_file.read()
    return first_bytes != second_bytes


async def _cleanup_pic_refresh(paths, messages) -> None:
    """Delete the temporary downloads and Saved Messages made while checking a poster."""
    user_client = anibot.user_client
    for path in paths:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
    msg_ids = [msg.id for msg in messages if msg is not None]
    if msg_ids:
        try:
            await user_client.delete_messages("me", msg_ids)
        except RPCError as exc:
            logger.debug("Failed to delete temp Saved Messages: %s", exc)


async def _refresh_pic_link(link: str, cur_ts: float) -> None:
    """Compare a poster with a cache-busted copy and ask @webpagebot to refresh it if they differ."""
    user_client = anibot.user_client
    me_msg = None
    orig_msg = None
    orig_path = None
    busted_path = None
    try:
        sep = "&" if "?" in link else "?"
        me_msg = await _user_call(
            lambda: user_client.send_photo("me", f"{link}{sep}a={cur_ts}")
        )
        orig_msg = await _user_call(lambda: user_client.send_photo("me", link))
        await PIC_DB.update_one(
            {"_id": link},
            {"$setOnInsert": {"_id": link}},
            upsert=True,
        )
        await asyncio.sleep(7)
        orig_path = await user_client.download_media(
            orig_msg.photo,
            file_name=os.path.join(DOWN_PATH, f"{rand_key()}_1.png"),
        )
        busted_path = await user_client.download_media(
            me_msg.photo,
            file_name=os.path.join(DOWN_PATH, f"{rand_key()}_2.png"),
        )
        if await _files_differ(orig_path, busted_path):
            await _user_call(lambda: user_client.send_message("webpagebot", link))
    except Exception:
        logger.warning("Failed to refresh webpage preview cache for %s", link, exc_info=True)
    finally:
        await _cleanup_pic_refresh((orig_path, busted_path), (me_msg, orig_msg))


async def update_pics_cache() -> None:
    """Refresh stale Telegram link previews for queued poster URLs once per month."""
    if anibot.user_client is None:
        return
    now = datetime.now(UTC)
    cur_month = now.month
    cur_ts = datetime(now.year, cur_month, 1, tzinfo=UTC).timestamp()
    os.makedirs(DOWN_PATH, exist_ok=True)

    month_doc = await PIC_DB.find_one({"_id": "month"})
    if month_doc is None:
        await PIC_DB.insert_one({"_id": "month", "m": cur_month})
    elif cur_month != month_doc.get("m"):
        await PIC_DB.drop()
        await PIC_DB.insert_one({"_id": "month", "m": cur_month})

    # Snapshot before awaiting: URLs queued meanwhile wait for the next run.
    queued = list(PIC_LS)
    already_refreshed = await _links_in_pic_db(queued)
    pending = [link for link in queued if link not in already_refreshed]
    for link in pending:
        await _refresh_pic_link(link, cur_ts)


async def _links_in_pic_db(links: list[str]) -> set[str]:
    """Return which of `links` are already recorded in PIC_DB, using one query."""
    if not links:
        return set()
    cursor = PIC_DB.find({"_id": {"$in": list(links)}}, {"_id": 1})
    return {doc["_id"] async for doc in cursor}


async def remove_useless_elements() -> None:
    """Prune URLs from `PIC_LS` that are already recorded in `PIC_DB`."""
    already_refreshed = await _links_in_pic_db(PIC_LS)
    if already_refreshed:
        PIC_LS[:] = [link for link in PIC_LS if link not in already_refreshed]


helper_scheduler = AsyncIOScheduler()
helper_scheduler.add_job(update_pics_cache, "interval", minutes=60)
helper_scheduler.add_job(remove_useless_elements, "interval", minutes=3)


def start_helper_scheduler() -> None:
    """Start the background preview cache scheduler when a user session is active."""
    if anibot.user_client is not None and not helper_scheduler.running:
        helper_scheduler.start()


def stop_helper_scheduler() -> None:
    """Shut down the preview cache scheduler cleanly."""
    if helper_scheduler.running:
        helper_scheduler.shutdown(wait=False)
