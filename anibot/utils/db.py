"""MongoDB connection and collection helpers."""

__all__ = ["_close_db", "get_collection", "init_db"]

import logging

from motor.core import AgnosticClient, AgnosticCollection, AgnosticDatabase
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import OperationFailure, PyMongoError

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
    try:
        # /start in a private chat looks users up by Telegram ID; without this
        # index every lookup scans the whole USERS collection.
        await _DATABASE["USERS"].create_index("id")
    except PyMongoError as exc:
        logger.warning("Could not ensure index on USERS.id: %s", exc)


def get_collection(name: str) -> AgnosticCollection:
    """Create or get a collection from the anibot database."""
    return _DATABASE[name]


def _close_db() -> None:
    """Close the shared MongoDB client on shutdown."""
    _MGCLIENT.close()
