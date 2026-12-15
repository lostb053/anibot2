"""Database collections, bounded TTL caches, OAuth state tokens, and user/group guards."""

import secrets
from collections import OrderedDict, deque
from datetime import UTC, datetime
from time import monotonic
from typing import Any

from pyrogram.types import Message

from ... import OWNER
from ..db import get_collection
from ._format import _chat_id_or_none, _update_chat_id, extract_user_id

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
