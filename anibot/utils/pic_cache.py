"""Monthly refresh of Telegram's cached link previews for AniList cover URLs (via @webpagebot)."""

import asyncio
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import aiofiles
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pyrogram.errors import FloodWait, RPCError

from .. import DOWN_PATH, anibot
from .helper import (
    PIC_DB,
    logger,
    rand_key,
)
from .tg import flood_wait_seconds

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
    if msg_ids and user_client is not None:
        try:
            await user_client.delete_messages("me", msg_ids)
        except RPCError as exc:
            logger.debug("Failed to delete temp Saved Messages: %s", exc)


async def _refresh_pic_link(link: str, cur_ts: float) -> None:
    """Compare a poster with a cache-busted copy and ask @webpagebot to refresh it if they differ."""
    user_client = anibot.user_client
    if user_client is None:
        return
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
