"""MongoDB connection and collection helpers."""

__all__ = ["get_collection", "init_db", "_close_db"]

import logging
from motor.motor_asyncio import AsyncIOMotorClient
from motor.core import AgnosticClient, AgnosticDatabase, AgnosticCollection
from pymongo.errors import DuplicateKeyError, OperationFailure, PyMongoError
from .. import DB_URL

logger = logging.getLogger(__name__)

_MGCLIENT: AgnosticClient = AsyncIOMotorClient(DB_URL)
_DATABASE: AgnosticDatabase = _MGCLIENT["anibot"]


async def init_db() -> None:
    """Verify MongoDB connection and ensure required collection indexes."""
    logger.info("Connecting to MongoDB...")
    try:
        db_names = await _MGCLIENT.list_database_names()
        if "anibot" in db_names:
            logger.info("anibot Database Found => Connected.")
        else:
            logger.info("anibot Database Not Found => Will initialize on first write.")
    except OperationFailure:
        # Database-scoped credentials may lack cluster-wide listDatabases permission.
        await _DATABASE.command("ping")
        logger.info("Connected to MongoDB (anibot database).")
    await _DATABASE["QUERY_CACHE"].create_index(
        "created_at", expireAfterSeconds=86400
    )
    await _ensure_auth_indexes()
    try:
        await _DATABASE["OAUTH_STATES"].create_index(
            "created_at", expireAfterSeconds=600
        )
        await _DATABASE["OAUTH_PENDING_LINKS"].create_index(
            "created_at", expireAfterSeconds=600
        )
    except PyMongoError as exc:
        logger.warning("Could not ensure TTL indexes for OAuth login: %s", exc)
    try:
        await _DATABASE["AUTH_USERS"].create_index("id")
        await _DATABASE["AUTH_USERS"].create_index("link_token", sparse=True)
        # Only pending login records carry created_at; linked accounts never expire.
        await _DATABASE["AUTH_USERS"].create_index(
            "created_at",
            expireAfterSeconds=600,
            partialFilterExpression={"id": "pending"},
        )
    except PyMongoError as exc:
        logger.warning("Could not ensure index on AUTH_USERS.id: %s", exc)


async def _ensure_auth_indexes() -> None:
    auth_users = _DATABASE["AUTH_USERS"]
    # Callback codes share this collection but have the string id "pending".
    owner_filter = {"id": {"$type": "number"}}
    index_options = dict(
        name="unique_credential_owner", unique=True, partialFilterExpression=owner_filter
    )
    try:
        await auth_users.create_index("id", **index_options)
    except DuplicateKeyError:
        # We cannot tell which of several credentials the owner meant to keep.
        # Delete the conflicting records by _id so a fresh link is never removed.
        async for duplicate in auth_users.aggregate([
            {"$match": owner_filter},
            {"$group": {"_id": "$id", "records": {"$push": "$_id"}, "count": {"$sum": 1}}},
            {"$match": {"count": {"$gt": 1}}},
        ]):
            await auth_users.delete_many({"_id": {"$in": duplicate["records"]}})
        logger.warning("Removed duplicate AniList credentials; affected users must relink.")
        await auth_users.create_index("id", **index_options)
    # Only unfinished exchanges have this deadline. Require both indexes before
    # starting the bot.
    await auth_users.create_index("link_expires_at", expireAfterSeconds=0)


def get_collection(name: str) -> AgnosticCollection:
    """Create or get a collection from the anibot database."""
    return _DATABASE[name]


def _close_db() -> None:
    _MGCLIENT.close()
