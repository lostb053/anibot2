"""Frames for reverse searches: pick them from a clip, upload them, show them in rich results."""

import asyncio
import logging
import os
from contextlib import suppress

from pyrogram import Client, raw
from pyrogram.errors import RPCError
from pyrogram.types import InputMediaPhoto, InputRichMessageMedia, Message, Photo

from .. import DOWN_PATH
from . import rich
from .convert import TOO_BIG_TEXT, communicate_or_kill, media_to_image, media_too_big, take_screen_shot
from .helper import rand_key

logger = logging.getLogger(__name__)

# Rich results show the searched frame as tg://photo?id=FRAME_MEDIA_ID in a collapsible block.
FRAME_MEDIA_ID = "searched_frame"

FRAME_ORDINALS = ("1st Frame", "2nd Frame", "3rd Frame", "4th Frame", "5th Frame", "6th Frame")


def frame_timestamps(duration: float) -> list[float]:
    """Pick frame timestamps (seconds) to search, scaled to clip length.

    - unknown length: first frame only
    - under 1s: one frame at 50%
    - 1s to 5s: 0%, 33%, 66%, 100%
    - over 5s: 0%, 20%, 40%, 60%, 80%, 100%

    "100%" is taken 0.1s before the end (ffmpeg returns nothing at the exact end);
    other points are never clamped, so short clips keep their true midpoint.
    If none of these yield a frame, `extract_frames` falls back to the first frame.
    """
    if duration <= 0:
        return [0.0]
    if duration < 1.0:
        stamps = [duration / 2]
    else:
        inner = (1 / 3, 2 / 3) if duration <= 5.0 else (0.2, 0.4, 0.6, 0.8)
        last_frame = max(0.0, duration - 0.1)
        stamps = [0.0, *(fraction * duration for fraction in inner), last_frame]
    return list(dict.fromkeys(round(stamp, 2) for stamp in stamps))


async def probe_duration(video_path: str) -> float:
    """Return video duration in seconds via ffprobe, or 0.0 on failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            video_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await communicate_or_kill(proc)
        return max(0.0, float(stdout.decode().strip() or 0.0))
    except (OSError, ValueError):  # OSError covers TimeoutError
        return 0.0


async def _download_video(client: Client, status_msg: Message, replied: Message) -> str | None:
    """Download the replied video/GIF/video sticker; on failure (or over 10 MB) say so and return None."""
    if media_too_big(replied.video or replied.animation or replied.sticker):
        await _show_failure(status_msg, TOO_BIG_TEXT)
        return None
    os.makedirs(DOWN_PATH, exist_ok=True)
    downloaded = await client.download_media(
        replied, file_name=os.path.join(DOWN_PATH, f"{rand_key()}_{replied.id}")
    )
    if not isinstance(downloaded, str) or not os.path.exists(downloaded):
        await _show_failure(status_msg, "Failed to download media.")
        return None
    return downloaded


def _is_video_media(replied: Message) -> bool:
    """Videos, GIFs and video stickers are searched by several frames."""
    return bool(
        replied.video
        or replied.animation
        or (replied.sticker and getattr(replied.sticker, "is_video", False))
    )


async def _frames_from_video(video_path: str) -> list[str]:
    """Frame files taken at `frame_timestamps`; none are left behind if this raises."""
    frames: list[str] = []
    try:
        timestamps = frame_timestamps(await probe_duration(video_path))
        for ts in timestamps:
            await _add_frame(frames, video_path, ts)
        if not frames and timestamps != [0.0]:
            # e.g. a one-frame clip: seeking to its midpoint skips the only frame.
            await _add_frame(frames, video_path, 0.0)
    except BaseException:
        # The caller never gets these paths, so it can't clean them up.
        for path in frames:
            _remove_file(path)
        raise
    return frames


async def extract_frames(
    client: Client, message: Message, status_msg: Message, replied: Message
) -> list[str]:
    """Extract frames for videos/GIFs (see `frame_timestamps`), or 1 image for static media."""
    if not _is_video_media(replied):
        single = await media_to_image(client, message, status_msg, replied)
        return [single] if single else []

    downloaded = await _download_video(client, status_msg, replied)
    if downloaded is None:
        return []

    try:
        frames = await _frames_from_video(downloaded)
    finally:
        _remove_file(downloaded)
    if not frames:
        await _show_failure(status_msg, "Failed to extract image frames from media.")
    return frames


async def _show_failure(status_msg, text: str) -> None:
    """Put `text` on the status message, or delete it if Telegram refuses the edit,
    so a stale "Searching..." never stays behind."""
    try:
        await status_msg.edit_text(text)
    except RPCError:
        with suppress(RPCError):
            await status_msg.delete()


def _remove_file(path: str) -> None:
    if os.path.exists(path):
        with suppress(OSError):
            os.remove(path)


async def _add_frame(frames: list[str], video: str, ts: float) -> None:
    """Screenshot `video` at `ts` into a new JPEG and add it to `frames` if not empty."""
    out_jpg = os.path.join(DOWN_PATH, f"{rand_key()}.jpg")
    try:
        await take_screen_shot(video, ts, out_jpg)
    except BaseException:
        _remove_file(out_jpg)
        raise
    if os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 0:
        frames.append(out_jpg)
    else:
        _remove_file(out_jpg)


def frame_label(frame_idx: int, total_frames: int) -> str:
    """`Searched frame` or `Searched frame · 2nd of 4` when several frames were searched."""
    if total_frames <= 1:
        return "Searched frame"
    ordinal = (
        FRAME_ORDINALS[frame_idx].removesuffix(" Frame")
        if frame_idx < len(FRAME_ORDINALS)
        else f"#{frame_idx + 1}"
    )
    return f"Searched frame · {ordinal} of {total_frames}"


async def upload_frame(client: Client, chat_id: int, frame_path: str) -> str | None:
    """Upload a searched frame without posting it and return its photo file_id."""
    try:
        uploaded = await client.invoke(
            raw.functions.messages.UploadMedia(
                peer=await rich.input_peer(client, chat_id),
                media=raw.types.InputMediaUploadedPhoto(file=await client.save_file(frame_path)),
            )
        )
        raw_photo = getattr(uploaded, "photo", None)
        if not isinstance(raw_photo, raw.types.Photo):
            return None
        # kurigram has no public parser for a raw Photo.
        photo = Photo._parse(client, raw_photo)  # skipcq: PYL-W0212
        return photo.file_id if photo else None
    except (RPCError, OSError, ValueError, AttributeError) as exc:
        logger.warning("Could not upload searched frame %s: %s", frame_path, exc)
        return None


async def upload_frames(client: Client, chat_id: int, frame_paths: list[str]) -> list[str | None]:
    """Upload each matched frame (in order) so the result can show it in a collapsible block."""
    if not rich.RICH_ENABLED:
        return [None] * len(frame_paths)
    return list(
        await asyncio.gather(*(upload_frame(client, chat_id, path) for path in frame_paths))
    )


def frame_media(frame_ids: list | None, frame_idx: int) -> list[InputRichMessageMedia] | None:
    """The `media` entry that backs `tg://photo?id=searched_frame`, if that frame was uploaded."""
    if not frame_ids or not (0 <= frame_idx < len(frame_ids)) or not frame_ids[frame_idx]:
        return None
    return [InputRichMessageMedia(FRAME_MEDIA_ID, InputMediaPhoto(frame_ids[frame_idx]))]
