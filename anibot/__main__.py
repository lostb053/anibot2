import asyncio
import logging
import os
from aiohttp import web
from pyrogram import idle
from . import BOT_NAME, anibot, has_user, user, close_session
from .utils.db import init_db, _close_db
from .utils.helper import AUTH_USERS, start_helper_scheduler, stop_helper_scheduler
from .plugins.livechartme import start_livechart_scheduler, stop_livechart_scheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


async def _oauth_home(_request: web.Request) -> web.Response:
    """Health-check endpoint for the built-in OAuth callback server."""
    return web.Response(text="API is working fine")


async def _oauth_anilist(request: web.Request) -> web.Response:
    code = request.query.get("code", "").strip()
    if not code:
        return web.Response(text="Missing 'code' parameter", status=400)
    inserted = await AUTH_USERS.insert_one({"code": code, "id": "pending"})
    bot_username = BOT_NAME.lstrip("@")
    raise web.HTTPFound(
        f"https://telegram.me/{bot_username}?start=code_{inserted.inserted_id}"
    )


async def _start_oauth_server() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", _oauth_home)
    app.router.add_get("/anilist", _oauth_anilist)
    app.router.add_get("/anilist/", _oauth_anilist)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", "5000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("OAuth callback server listening on 0.0.0.0:%s", port)
    return runner


async def main() -> None:
    bot_started = False
    user_started = False
    oauth_runner: web.AppRunner | None = None
    try:
        await init_db()
        oauth_runner = await _start_oauth_server()
        await anibot.start()
        bot_started = True
        if has_user and user is not None:
            await user.start()
            user_started = True
        start_helper_scheduler()
        start_livechart_scheduler()
        await idle()
    finally:
        stop_livechart_scheduler()
        stop_helper_scheduler()
        if oauth_runner is not None:
            try:
                await oauth_runner.cleanup()
            except Exception:
                logger.exception("Error while stopping OAuth server")
        if user_started and user is not None:
            try:
                await user.stop()
            except ConnectionError:
                pass
            except Exception:
                logger.exception("Error while stopping user client")
        if bot_started:
            try:
                await anibot.stop()
            except ConnectionError:
                pass
            except Exception:
                logger.exception("Error while stopping bot client")
        try:
            await close_session()
        except Exception:
            logger.exception("Error while closing HTTP session")
        try:
            _close_db()
        except Exception:
            logger.exception("Error while closing MongoDB client")


if __name__ == "__main__":
    asyncio.run(main())
