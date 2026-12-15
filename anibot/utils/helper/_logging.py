"""Log-channel reporting helpers (`clog` and media/text attachment upload)."""

import asyncio
import os
from collections.abc import Callable
from io import BytesIO
from typing import Any

from pyrogram.errors import FloodWait
from pyrogram.types import CallbackQuery, Message

from ... import LOG_CHANNEL_ID, anibot
from ..tg import flood_wait_seconds
from ._format import _MAX_TG_TEXT_LEN


async def _send_log_with_retry(coro_factory: Callable[[], Any]) -> None:
    try:
        await coro_factory()
    except FloodWait as exc:
        await asyncio.sleep(flood_wait_seconds(exc))
        await coro_factory()


async def clog(
    name: str,
    text: str,
    tag: str,
    msg: Message | None = None,
    cq: CallbackQuery | None = None,
    replied: Message | None = None,
    file: str | None = None,
    send_as_file: str | None = None,
) -> None:
    """Send formatted log message and optional trace/media attachments to LOG_CHANNEL_ID."""
    log = f"#{name.upper()}  #{tag.upper()}\n\n{text}"
    overflow_text: str | None = None
    if len(log) > _MAX_TG_TEXT_LEN:
        overflow_text = log
        log = log[: _MAX_TG_TEXT_LEN - 32] + "\n...[truncated]"

    await _send_log_with_retry(
        lambda: anibot.send_message(chat_id=LOG_CHANNEL_ID, text=log)
    )

    if overflow_text is not None:
        await _log_text_file(overflow_text, "full_log.txt")

    if msg or cq:
        chunks = [str(update) for update in (msg, cq) if update]
        await _log_text_file("\n\n\n\n".join(chunks) + "\n\n\n\n", "query_data.txt")

    if replied:
        await _log_replied_media(replied)

    if file:
        await _send_log_with_retry(
            lambda: anibot.send_document(LOG_CHANNEL_ID, file)
        )

    if send_as_file:
        await _log_text_file(str(send_as_file), "dataInQuestion.txt")


async def _log_text_file(text: str, filename: str) -> None:
    """Send `text` to the log channel as a document named `filename`."""
    def _send():
        buf = BytesIO(text.encode("utf-8"))
        buf.name = filename
        return anibot.send_document(LOG_CHANNEL_ID, buf)

    await _send_log_with_retry(_send)


async def _log_replied_media(replied: Message) -> None:
    """Forward the replied photo/sticker/GIF/video to the log channel as a file."""
    media = replied.photo or replied.sticker or replied.animation or replied.video
    if not media:
        return
    media_path: str | None = None
    try:
        downloaded = await anibot.download_media(media)
        media_path = downloaded if isinstance(downloaded, str) else None
        if media_path:
            await _send_log_with_retry(lambda: anibot.send_document(LOG_CHANNEL_ID, media_path))
    finally:
        if media_path and os.path.exists(media_path):
            os.remove(media_path)
