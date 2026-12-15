"""Ban/disable TTL guards, inline throttling, and connected-channel user resolution."""

from collections import deque
from time import monotonic
from typing import Any

from pyrogram.types import Message

from ... import OWNER
from ._chat_prefs import invalidate_sfw_cache, invalidate_spoiler_cache
from ._format import extract_user_id
from ._storage import (
    _GUARD_CACHE_TTL,
    _KNOWN_GROUPS,
    CONNECTED_CHANNELS,
    DISABLED_CMDS,
    IGNORE,
    INLINE_RATE_LIMITS,
    BoundedDict,
)

_IGNORED_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
_DISABLED_CMDS_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
# Bumped on every ban/unban and /disable change, so a DB read that started before
# the change can't cache the old answer (same pattern as `_SFW_GENERATION`).
_IGNORED_GENERATION = [0]
_DISABLED_CMDS_GENERATION = [0]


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
