"""Cached per-group 18+ filter (SFW) and NSFW spoiler preferences."""

from time import monotonic
from typing import Any

from ._format import _chat_id_or_none, _update_chat_id
from ._storage import (
    _GUARD_CACHE_TTL,
    NSFW_UNSPOILED_GROUPS,
    SFW_GROUPS,
    BoundedDict,
)

_SFW_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
# Bumped on every toggle or invalidation, so a slow DB read can't overwrite a newer state.
_SFW_GENERATION = [0]

_SPOILER_TTL_CACHE: BoundedDict = BoundedDict(maxsize=2000)
# Bumped on every toggle or invalidation, so a slow DB read can't overwrite a newer state.
_SPOILER_GENERATION = [0]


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
