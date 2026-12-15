"""Application entrypoint running the Telegram client, OAuth callback server, and schedulers."""

import asyncio
import logging
import os
import secrets
from contextlib import suppress
from datetime import UTC, datetime

from aiohttp import web
from pyrogram import Client, idle

from . import BOT_NAME, BOT_TOKEN, ENV_USER_SESSION, anibot, build_user_client, close_session
from .plugins.livechartme import start_livechart_scheduler, stop_livechart_scheduler
from .utils.bot_config import get_stored_user_session
from .utils.data_parser import get_taxonomy_response
from .utils.db import _close_db, get_collection, init_db
from .utils.helper import AUTH_USERS, consume_oauth_state, is_user_ignored, query_anilist_graphql
from .utils.pic_cache import start_helper_scheduler, stop_helper_scheduler
from .webapp import register_routes as register_webapp_routes

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


async def _oauth_home(_request: web.Request) -> web.Response:
    """Health-check endpoint for the built-in OAuth callback server."""
    return web.Response(text="API is working fine")


async def _oauth_anilist(request: web.Request) -> web.Response:
    """Store pending AniList OAuth code for the user who started /auth, then redirect to the bot.

    The `state` query value was issued by /auth and is bound to one Telegram user, so a
    forwarded login link can only finish logging in that same user.
    """
    code = request.query.get("code", "").strip()
    if not code:
        return web.Response(text="Missing 'code' parameter", status=400)
    bot_username = BOT_NAME.lstrip("@")
    if not bot_username:
        return web.Response(text="BOT_NAME is not configured", status=500)
    owner_id = await consume_oauth_state(request.query.get("state", "").strip())
    if owner_id is None:
        return web.Response(
            text="This login link has expired or was already used. Send /auth to the bot again.",
            status=400,
        )
    link_token = secrets.token_urlsafe(24)
    await AUTH_USERS.insert_one(
        {
            "code": code,
            "id": "pending",
            "owner": owner_id,
            "link_token": link_token,
            "created_at": datetime.now(UTC),
        }
    )
    raise web.HTTPFound(
        f"https://telegram.me/{bot_username}?start=code_{link_token}"
    )


async def _is_linked(user_id: int) -> bool:
    """True when this Telegram user has a linked AniList token."""
    doc = await AUTH_USERS.find_one({"id": int(user_id)})
    return bool(doc and doc.get("token"))


class _MongoPrefs:
    """Mini App settings stored per Telegram user in the WEBAPP_PREFS collection."""

    def __init__(self) -> None:
        self._coll = get_collection("WEBAPP_PREFS")

    async def get(self, user_id: int) -> dict:
        doc = await self._coll.find_one({"_id": int(user_id)}) or {}
        return {key: value for key, value in doc.items() if key != "_id"}

    async def set(self, user_id: int, prefs: dict) -> None:
        await self._coll.update_one({"_id": int(user_id)}, {"$set": prefs}, upsert=True)


def _parse_port(raw_port: str | None) -> int:
    """Parse HTTP server port from env with a clear error on invalid values."""
    text = (raw_port or "").strip() or "5000"
    try:
        port = int(text)
    except ValueError as exc:
        raise RuntimeError(f"Invalid PORT value: {raw_port!r}") from exc
    if not (1 <= port <= 65535):
        raise RuntimeError(f"PORT out of valid range (1-65535): {port}")
    return port


async def _start_oauth_server() -> web.AppRunner:
    """Start the aiohttp web server serving AniList OAuth callbacks."""
    app = web.Application()
    app.router.add_get("/", _oauth_home)
    app.router.add_get("/anilist", _oauth_anilist)
    app.router.add_get("/anilist/", _oauth_anilist)
    register_webapp_routes(
        app,
        BOT_TOKEN,
        query_anilist_graphql,
        _is_linked,
        _MongoPrefs(),
        taxonomy_source=get_taxonomy_response,
        is_banned=is_user_ignored,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    port = _parse_port(os.environ.get("PORT", "5000"))
    # The bot runs in a container; the callback server must listen on every interface to be reachable.
    site = web.TCPSite(runner, "0.0.0.0", port)  # nosec B104
    await site.start()
    logger.info("OAuth callback server listening on 0.0.0.0:%s", port)
    return runner


async def _start_user_client() -> Client | None:
    """Start the optional user account: the /generatesession one first, then USER_SESSION.

    A stored session that no longer works (logged out from another device, say) falls
    back to the .env one, so a stale database entry cannot take the preview cache down.
    """
    try:
        stored = await get_stored_user_session()
    except Exception:
        logger.warning("Could not read the stored user session; using USER_SESSION", exc_info=True)
        stored = ""
    candidates = [("stored /generatesession", stored), ("USER_SESSION from .env", ENV_USER_SESSION)]
    seen: set[str] = set()
    for label, session_string in candidates:
        if not session_string or session_string in seen:
            continue
        seen.add(session_string)
        client = build_user_client(session_string)
        try:
            await client.start()
        except Exception as exc:
            logger.warning("User session (%s) failed to start: %s", label, type(exc).__name__)
            with suppress(Exception):
                await client.stop()
            continue
        logger.info("User client started with the %s session.", label)
        anibot.user_client = client
        return client
    anibot.user_client = None
    return None


async def _log_failure(action, what: str) -> None:
    """Await `action()`, logging (not raising) any error, so shutdown carries on."""
    try:
        await action()
    except Exception:
        logger.exception("Error while %s", what)


async def _stop_client(client: Client, what: str) -> None:
    """Stop a Telegram client; an already lost connection is not an error."""
    try:
        await client.stop()
    except ConnectionError:
        pass
    except Exception:
        logger.exception("Error while stopping %s", what)


async def _shutdown(oauth_runner: web.AppRunner | None, user: Client | None, bot_started: bool) -> None:
    """Stop everything `main` started, each step independent of the others failing."""
    stop_livechart_scheduler()
    stop_helper_scheduler()
    if oauth_runner is not None:
        await _log_failure(oauth_runner.cleanup, "stopping OAuth server")
    if user is not None:
        await _stop_client(user, "user client")
    if bot_started:
        await _stop_client(anibot, "bot client")
    await _log_failure(close_session, "closing HTTP session")
    try:
        _close_db()
    except Exception:
        logger.exception("Error while closing MongoDB client")


async def main() -> None:
    """Initialize database, web server, Telegram clients, schedulers, and idle loop."""
    bot_started = False
    user: Client | None = None
    oauth_runner: web.AppRunner | None = None
    try:
        await init_db()
        oauth_runner = await _start_oauth_server()
        await anibot.start()
        bot_started = True
        user = await _start_user_client()
        start_helper_scheduler()
        start_livechart_scheduler()
        await idle()
    finally:
        await _shutdown(oauth_runner, user, bot_started)


if __name__ == "__main__":
    asyncio.run(main())
