"""Shared bot plumbing: DB caches, OAuth state, AniList GraphQL client, logging, and handler guards."""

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
from time import monotonic
from traceback import format_exc
from typing import Any, cast

from aiohttp import ContentTypeError
from pyrogram import filters
from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import CallbackQuery, Message

from .. import BOT_NAME, LOG_CHANNEL_ID, OWNER, SUPPORT_CHAT, TRIGGERS, anibot, get_session
from .db import get_collection
from .formatting import (
    _MAX_TG_TEXT_LEN,
    LISTING_CHAR_BUDGET,
    _chat_id_or_none,
    _update_chat_id,
    callback_chat_id,
    callback_text,
    chat_id_of,
    chunk_lines,
    country_to_flag,
    extract_user_id,
    format_countdown,
    format_duration_ms,
    get_current_season,
    get_thread_id,
    get_weekday_name,
    is_int_text,
    matched_command,
    ordinal_suffix,
    rand_key,
    truncate_text,
)
from .tg import flood_wait_seconds

logger = logging.getLogger(__name__)

_MAX_CALLBACK_BYTES = 64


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

# ---------------------------------------------------------------------------
# Collections, LRU caches, query cache, and OAuth state tokens
# ---------------------------------------------------------------------------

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
_GUARD_CACHE_TTL = 60.0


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
# Bumped on every ban/unban and /disable change, so a DB read that started before
# the change can't cache the old answer (same pattern as `_SFW_GENERATION`).
_IGNORED_GENERATION = [0]
_DISABLED_CMDS_GENERATION = [0]

_SFW_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
# Bumped on every toggle or invalidation, so a slow DB read can't overwrite a newer state.
_SFW_GENERATION = [0]

_SPOILER_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
# Bumped on every toggle or invalidation, so a slow DB read can't overwrite a newer state.
_SPOILER_GENERATION = [0]


async def cache_set(key: str, value: Any) -> None:
    """Persist callback query state to MongoDB (24h TTL) so buttons survive restarts."""
    await QUERY_CACHE.update_one(
        {"_id": key},
        {"$set": {"value": value, "created_at": datetime.now(UTC)}},
        upsert=True,
    )


async def cache_delete(key: str) -> None:
    """Drop persisted callback query state (cache_get then returns None, as when unset)."""
    await QUERY_CACHE.delete_one({"_id": key})


async def cache_get(key: str) -> Any:
    """Fetch persisted callback query state from MongoDB if evicted from RAM."""
    doc = await QUERY_CACHE.find_one({"_id": key})
    return doc.get("value") if doc else None


def _oauth_state_expired(created_at: Any) -> bool:
    """Return True if an OAuth state timestamp is missing or past its TTL."""
    if not isinstance(created_at, datetime):
        return True
    if created_at.tzinfo is None:  # PyMongo returns naive UTC datetimes by default
        created_at = created_at.replace(tzinfo=UTC)
    return (datetime.now(UTC) - created_at).total_seconds() > OAUTH_STATE_TTL_SECONDS


async def create_oauth_state(user_id: int) -> str:
    """Return an active AniList OAuth `state` token for `user_id`, or create a new one."""
    uid = int(user_id)
    existing = await OAUTH_STATES.find_one({"user": uid})
    if existing:
        if not _oauth_state_expired(existing.get("created_at")):
            return str(existing["_id"])
        await OAUTH_STATES.delete_one({"_id": existing["_id"]})
    token = secrets.token_urlsafe(24)
    await OAUTH_STATES.insert_one(
        {"_id": token, "user": uid, "created_at": datetime.now(UTC)}
    )
    return token


async def consume_oauth_state(token: str) -> int | None:
    """Redeem an OAuth `state` token once, returning its Telegram user ID if still valid."""
    if not token:
        return None
    doc = await OAUTH_STATES.find_one_and_delete({"_id": token})
    if not doc or _oauth_state_expired(doc.get("created_at")):
        return None
    user_id = doc.get("user")
    return int(user_id) if user_id is not None else None


# ---------------------------------------------------------------------------
# Guard caches, inline throttle, and connected-channel resolution
# ---------------------------------------------------------------------------


async def is_user_ignored(user_id: int) -> bool:
    """Check whether user_id is in IGNORED_USERS with a 60s in-memory TTL cache."""
    cached = _IGNORED_TTL_CACHE.get(user_id)
    if cached is not None and monotonic() < cached[1]:
        return cached[0]
    generation = _IGNORED_GENERATION[0]
    ignored = (await IGNORE.find_one({"_id": user_id})) is not None
    if _IGNORED_GENERATION[0] == generation:  # no ban/unban landed while we read
        _IGNORED_TTL_CACHE[user_id] = (ignored, monotonic() + _GUARD_CACHE_TTL)
    return ignored


def invalidate_ignored_user_cache(user_id: int | None = None) -> None:
    """Invalidate cached IGNORED_USERS state for one user (or all users if None)."""
    _IGNORED_GENERATION[0] += 1
    if user_id is None:
        _IGNORED_TTL_CACHE.clear()
    else:
        _IGNORED_TTL_CACHE.pop(user_id, None)


async def get_disabled_cmds(chat_id: int) -> frozenset[str]:
    """Fetch disabled commands for chat_id with a 60s in-memory TTL cache."""
    cached = _DISABLED_CMDS_TTL_CACHE.get(chat_id)
    if cached is not None and monotonic() < cached[1]:
        return cached[0]
    generation = _DISABLED_CMDS_GENERATION[0]
    doc = await DISABLED_CMDS.find_one({"_id": chat_id})
    raw_list = (doc.get("cmd_list") or "") if doc else ""
    cmds = frozenset(raw_list.split())
    if _DISABLED_CMDS_GENERATION[0] == generation:  # no /disable or /enable landed while we read
        _DISABLED_CMDS_TTL_CACHE[chat_id] = (cmds, monotonic() + _GUARD_CACHE_TTL)
    return cmds


async def is_cmd_disabled(chat_id: int, cmd_name: str) -> bool:
    """Return True if cmd_name is disabled in chat_id (60s TTL cached)."""
    if not cmd_name:
        return False
    return cmd_name.lower() in await get_disabled_cmds(chat_id)


def invalidate_disabled_cmds_cache(chat_id: int | None = None) -> None:
    """Invalidate cached DISABLED_CMDS set for one chat (or all chats if None)."""
    _DISABLED_CMDS_GENERATION[0] += 1
    if chat_id is None:
        _DISABLED_CMDS_TTL_CACHE.clear()
    else:
        _DISABLED_CMDS_TTL_CACHE.pop(chat_id, None)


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


def forget_known_group(chat_id: Any) -> None:
    """Drop a group from the registered-groups cache, so its next command registers it again."""
    _KNOWN_GROUPS.pop(chat_id, None)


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


async def get_user_from_channel(cid) -> int | None:
    """Return the Telegram user ID that /connect-ed channel `cid`, or None."""
    if cid is None:
        return None
    doc = await CONNECTED_CHANNELS.find_one({"_id": str(cid)})
    # Links made before ownership checks keep working; a verified owner can
    # replace them with /connect.
    return doc.get("usr") if doc else None


async def resolve_users(message: Message) -> tuple[int, int]:
    """Return (display_user_id, auth_user_id) resolving connected channels."""
    if getattr(message, "from_user", None):
        uid = message.from_user.id
        return uid, uid
    uid = extract_user_id(message)
    ufc = await get_user_from_channel(uid)
    return uid, (ufc if ufc is not None else uid)


# ---------------------------------------------------------------------------
# AniList GraphQL HTTP client
# ---------------------------------------------------------------------------


async def _anilist_headers(auth: bool, user: int | None) -> dict[str, str]:
    """JSON headers, plus the user's AniList bearer token when `auth` and they linked one."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if auth and user is not None:
        auth_doc = await AUTH_USERS.find_one({"id": int(user)})
        if auth_doc and auth_doc.get("token"):
            headers["Authorization"] = f"Bearer {auth_doc['token']}"
    return headers


def _retry_delay(retry_header: str) -> int:
    """Seconds to wait from a Retry-After header: 2 when it isn't a number, kept within 1-5."""
    return min(max(int(retry_header) if retry_header.isdigit() else 2, 1), 5)


async def query_anilist_graphql(
    query: str,
    vars_: dict,
    auth: bool = False,
    user: int | None = None,
) -> dict:
    """Execute an AniList GraphQL request with optional auth token and retry logic."""
    url = "https://graphql.anilist.co"
    headers = await _anilist_headers(auth, user)
    session = await get_session()
    payload = {"query": query, "variables": vars_}
    for attempt in range(2):
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status not in (429, 502, 503, 504) or attempt == 1:
                return await _anilist_json(resp)
            retry_header = resp.headers.get("Retry-After", "2")
        # Wait outside the request, so the pooled connection is free meanwhile.
        await asyncio.sleep(_retry_delay(retry_header))
    return {"errors": [{"message": "AniList API unavailable"}], "data": {}}


async def _anilist_json(resp) -> dict:
    """The JSON body of an AniList reply, or an `errors` dict when it isn't a JSON object."""
    try:
        data = await resp.json(content_type=None)
    except (ContentTypeError, ValueError):  # ValueError covers JSONDecodeError
        return {
            "errors": [{"message": f"AniList API error (HTTP {resp.status})"}],
            "data": {},
        }
    if isinstance(data, dict):
        return data
    return {
        "errors": [{"message": "Unexpected AniList API response"}],
        "data": {},
    }


# ---------------------------------------------------------------------------
# Log-channel reporting (`clog`)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Command & callback middleware (`control_user`, `check_user`, `on_command`, `on_button`)
# ---------------------------------------------------------------------------

# Handlers whose message text holds a secret (AniList code, git token): never sent to the log.
_SECRET_HANDLERS = {"man_code_cmd": "code", "git_cmd": "git"}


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


__all__ = [
    "AUTH_USERS",
    "CONNECTED_CHANNELS",
    "DISABLED_CMDS",
    "GROUPS",
    "IGNORE",
    "INLINE_RATE_LIMITS",
    "LISTING_CHAR_BUDGET",
    "NOT_PRIVATE",
    "NSFW_UNSPOILED_GROUPS",
    "OAUTH_STATES",
    "OAUTH_STATE_TTL_SECONDS",
    "OWNER_ONLY",
    "PIC_DB",
    "PRIVATE_ONLY",
    "QUERY_CACHE",
    "SFW_GROUPS",
    "USER_RATE_LIMITS",
    "_MAX_CALLBACK_BYTES",
    "_MAX_TG_TEXT_LEN",
    "BoundedDict",
    "_checked_cb",
    "cache_delete",
    "cache_get",
    "cache_set",
    "callback_chat_id",
    "callback_text",
    "chat_id_of",
    "check_user",
    "chunk_lines",
    "clear_guard_caches",
    "clog",
    "command_filter",
    "consume_oauth_state",
    "control_user",
    "country_to_flag",
    "create_oauth_state",
    "extract_user_id",
    "forget_known_group",
    "format_countdown",
    "format_duration_ms",
    "get_current_season",
    "get_disabled_cmds",
    "get_thread_id",
    "get_user_from_channel",
    "get_weekday_name",
    "invalidate_disabled_cmds_cache",
    "invalidate_ignored_user_cache",
    "invalidate_sfw_cache",
    "invalidate_spoiler_cache",
    "is_cmd_disabled",
    "is_inline_throttled",
    "is_int_text",
    "is_sfw_chat",
    "is_user_ignored",
    "matched_command",
    "nsfw_spoiler",
    "on_button",
    "on_command",
    "ordinal_suffix",
    "query_anilist_graphql",
    "rand_key",
    "remember_sfw_state",
    "remember_spoiler_state",
    "resolve_users",
    "spoiler_nsfw_chat",
    "truncate_text",
]
