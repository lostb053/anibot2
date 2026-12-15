"""Spam tracking, FloodWait retries, safe message deletion, and quiet callback answers."""

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from time import monotonic
from traceback import format_exc
from typing import Any

from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import CallbackQuery, Message

from ..tg import flood_wait_seconds
from ._guards import _IGNORED_GENERATION, _IGNORED_TTL_CACHE
from ._logging import clog
from ._storage import _GUARD_CACHE_TTL, IGNORE, USER_RATE_LIMITS

logger = logging.getLogger(__name__)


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


async def _answer_quietly(cq: CallbackQuery, text: str, *, show_alert: bool, what: str) -> None:
    """Answer a callback; a failed answer is only worth a debug line."""
    try:
        await cq.answer(text, show_alert=show_alert)
    except RPCError as exc:
        logger.debug("Failed to answer %s callback: %s", what, exc)
