"""Media conversion for frame commands: stickers, GIFs and videos to images via ffmpeg."""

import asyncio
import os
from contextlib import suppress
from os.path import basename

from pyrogram.types import Message

from .. import DOWN_PATH
from .helper import (
    _safe_delete,
    logger,
    rand_key,
)

# ffmpeg, ffprobe and lottie_convert.py finish in seconds on real media; a crafted
# file must not keep one running for good.
SUBPROCESS_TIMEOUT = 60.0


# /reverse and /sauce search one frame: a bigger file is not downloaded at all.
MAX_MEDIA_BYTES = 10 * 1024 * 1024
TOO_BIG_TEXT = "That file is over 10 MB. Send a smaller one."


def media_too_big(media) -> bool:
    """True when Telegram reports the media as larger than MAX_MEDIA_BYTES."""
    size = getattr(media, "file_size", None)
    return isinstance(size, int) and size > MAX_MEDIA_BYTES


async def communicate_or_kill(
    process: asyncio.subprocess.Process, seconds: float = SUBPROCESS_TIMEOUT
) -> tuple[bytes, bytes]:
    """`process.communicate()`, killing the process if it times out or the caller is cancelled.

    Raises TimeoutError on timeout.
    """
    try:
        return await asyncio.wait_for(process.communicate(), seconds)
    except BaseException:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        raise


async def _exec_args(*args: str) -> tuple[str, str, int, int]:
    """Execute a subprocess without a shell, returning (stdout, stderr, returncode, pid)."""
    if not args:
        return ("", "Empty command", 1, 0)
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return ("", f"Executable not found: {args[0]}", 127, 0)
    try:
        stdout, stderr = await communicate_or_kill(process)
    except TimeoutError:
        return ("", f"Timed out after {SUBPROCESS_TIMEOUT:g}s: {args[0]}", 124, process.pid)
    return (
        stdout.decode("utf-8", "replace").strip(),
        stderr.decode("utf-8", "replace").strip(),
        process.returncode or 0,
        process.pid,
    )


async def _fail_status(status_msg: Message, text: str) -> None:
    """Show an error on the status message for 5 seconds, then delete it."""
    await status_msg.edit_text(text)
    await asyncio.sleep(5)
    await _safe_delete(status_msg)


def _remove_if_exists(path: str) -> None:
    if os.path.exists(path):
        os.remove(path)


def _sticker_kind(sticker, downloaded_path: str) -> str | None:
    """Classify a sticker as "tgs" (Lottie), "video" (WebM) or "webp"; None for non-stickers.

    Telegram's flags are not always set, so the file extension is checked as a fallback.
    """
    if not sticker:
        return None
    names = ((sticker.file_name or "").lower(), downloaded_path.lower())
    if getattr(sticker, "is_animated", False) or any(n.endswith(".tgs") for n in names):
        return "tgs"
    if getattr(sticker, "is_video", False) or any(n.endswith(".webm") for n in names):
        return "video"
    if any(n.endswith(".webp") for n in names):
        return "webp"
    return None


async def _convert_or_fail(
    convert, downloaded: str, output_path: str, status_msg: Message, failure_text: str
) -> str | None:
    """Run `convert()`, always drop the download, and return output_path if it is non-empty."""
    try:
        await convert()
    finally:
        _remove_if_exists(downloaded)
    if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        return output_path
    _remove_if_exists(output_path)
    await _fail_status(status_msg, failure_text)
    return None


async def _lottie_to_png(tgs_path: str, png_path: str) -> None:
    """Render the first frame of an animated (Lottie) sticker to PNG, logging a failure.

    lottie writes PNG only with cairosvg installed, so it writes SVG and ffmpeg
    (built with librsvg) rasterizes that.
    """
    svg_path = f"{os.path.splitext(png_path)[0]}.svg"
    try:
        for args in (
            ("lottie_convert.py", "--frame", "0", "-if", "lottie", "-of", "svg",
             tgs_path, svg_path),
            ("ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", svg_path,
             "-frames:v", "1", png_path),
        ):
            _, stderr, returncode, _ = await _exec_args(*args)
            if returncode != 0:
                logger.warning("%s failed (%s): %s", args[0], returncode, stderr)
                return
    finally:
        _remove_if_exists(svg_path)


async def _download_for_search(client, status_msg: Message, replied: Message) -> str | None:
    """Download the replied photo/sticker/GIF/video; on failure say why and return None."""
    media = (
        replied.photo
        or replied.sticker
        or replied.animation
        or replied.video
    )
    if not media:
        await _fail_status(status_msg, "Media Type Is Invalid !")
        return None
    if media_too_big(media):
        await _fail_status(status_msg, TOO_BIG_TEXT)
        return None

    os.makedirs(DOWN_PATH, exist_ok=True)
    downloaded = await client.download_media(
        media,
        file_name=os.path.join(DOWN_PATH, rand_key()),
    )
    if not downloaded or not os.path.exists(downloaded):
        await _fail_status(status_msg, "Failed to download media.")
        return None
    return downloaded


async def _rename_webp(downloaded: str, out_dir: str, status_msg: Message) -> str | None:
    """Give a WebP sticker a .png name (renamed, not converted)."""
    # The bytes stay WebP under a .png name, which the trace.moe / SauceNAO uploads
    # have been accepting.
    png_file = os.path.join(out_dir, f"{rand_key()}.png")
    try:
        os.replace(downloaded, png_file)
    except OSError:
        _remove_if_exists(downloaded)
        await _fail_status(status_msg, "```Sticker not found...```")
        return None
    return png_file


async def _first_frame(downloaded: str, out_dir: str, status_msg: Message) -> str | None:
    """The first frame of a video, GIF or video sticker as a JPEG."""
    await status_msg.edit_text("`Converting Media To Image ...`")
    jpg_file = os.path.join(out_dir, f"{rand_key()}.jpg")
    return await _convert_or_fail(
        lambda: take_screen_shot(downloaded, 0, jpg_file),
        downloaded, jpg_file, status_msg,
        "Failed to extract image frame from media.",
    )


async def media_to_image(
    client, _message: Message, status_msg: Message, replied: Message
) -> str | None:
    """Download photo/sticker/GIF/video and return a local image path for reverse search."""
    downloaded = await _download_for_search(client, status_msg, replied)
    if downloaded is None:
        return None

    out_dir = os.path.dirname(downloaded) or DOWN_PATH
    kind = _sticker_kind(replied.sticker, downloaded)

    if kind == "tgs":
        png_file = os.path.join(out_dir, f"{rand_key()}.png")
        return await _convert_or_fail(
            lambda: _lottie_to_png(downloaded, png_file),
            downloaded, png_file, status_msg,
            "Failed to convert animated sticker to image.",
        )
    if kind == "video" or replied.animation or replied.video:
        return await _first_frame(downloaded, out_dir, status_msg)
    if kind == "webp":
        return await _rename_webp(downloaded, out_dir, status_msg)
    return downloaded


async def take_screen_shot(
    video_file: str, duration: float, path: str = ""
) -> str | None:
    """Extract a single frame from a video/animation using ffmpeg."""
    logger.debug(
        "Extracting frame from %s at duration=%s",
        video_file,
        duration,
    )
    os.makedirs(DOWN_PATH, exist_ok=True)
    thumb_image_path = path or os.path.join(
        DOWN_PATH, f"{basename(video_file)}.jpg"
    )
    _, stderr, returncode, _ = await _exec_args(
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        str(duration),
        "-i",
        video_file,
        "-vframes",
        "1",
        thumb_image_path,
    )
    if returncode != 0 and stderr:
        logger.warning("ffmpeg screenshot error: %s", stderr)
    if os.path.exists(thumb_image_path) and os.path.getsize(thumb_image_path) > 0:
        return thumb_image_path
    if os.path.exists(thumb_image_path):
        os.remove(thumb_image_path)
    return None
