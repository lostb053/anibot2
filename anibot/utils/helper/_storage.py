"""Database collections, BoundedDict LRU cache, query cache, and OAuth state tokens."""

import secrets
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

from ..db import get_collection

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
# Group chats already confirmed to be in GROUPS. Registration never expires on its
# own (only /dbcleanup removes groups, and it clears this), so no TTL is needed;
# it saves one MongoDB lookup per command sent in a group.
_KNOWN_GROUPS: BoundedDict = BoundedDict(maxsize=5000)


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
        await OAUTH_STATES.delete_many({"user": uid})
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
