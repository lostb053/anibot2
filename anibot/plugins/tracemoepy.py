"""Reverse anime scene search plugin powered by trace.moe."""

# Originally adapted from @DeletedUser420's Userge-Plugins repo
# (originally authored by Phyco-Ninja, https://github.com/Phyco-Ninja).

import asyncio
import logging
import os
import secrets
from contextlib import suppress
from traceback import format_exc

import aiohttp
import tracemoepy
from pyrogram import Client, filters
from pyrogram.errors import (
    MessageNotModified,
    RPCError,
    WebpageCurlFailed,
    WebpageMediaEmpty,
)
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)
from tracemoepy.errors import ServerError

from .. import BOT_NAME, DOWN_PATH, TRIGGERS, anibot, get_session
from ..utils.data_parser import check_if_adult
from ..utils.db import get_collection
from ..utils.helper import (
    BoundedDict,
    cache_get,
    cache_set,
    check_user,
    clog,
    control_user,
    extract_user_id,
    is_cmd_disabled,
    media_to_image,
    rand_key,
    take_screen_shot,
)
from .anilist import failed_pic, no_pic

logger = logging.getLogger(__name__)
SFW_GROUPS = get_collection("SFW_GROUPS")

TRACE_MOE: BoundedDict = BoundedDict(maxsize=300)

_REVERSE_FILTER = filters.command(["reverse", f"reverse{BOT_NAME}"], prefixes=TRIGGERS)


def _extract_entry_details(entry: dict) -> tuple[str, int | None, str | None, bool | None]:
    """Return (caption, anilist_id, preview_video_url, inline_is_adult) from a trace.moe result."""
    anilist_info = entry.get("anilist")
    anilist_id: int | None = None
    inline_adult: bool | None = None

    if isinstance(anilist_info, dict):
        anilist_id = anilist_info.get("id")
        titles = anilist_info.get("title") or {}
        primary_title = (
            titles.get("english")
            or titles.get("romaji")
            or titles.get("native")
            or "Unknown"
        )
        native_title = titles.get("native")
        title_line = (
            f"{primary_title} (`{native_title}`)"
            if native_title and native_title != primary_title
            else f"{primary_title}"
        )
        if isinstance(anilist_info.get("isAdult"), bool):
            inline_adult = anilist_info["isAdult"]
    else:
        if isinstance(anilist_info, int):
            anilist_id = anilist_info
        title_line = str(entry.get("filename") or "Unknown")

    try:
        similarity_str = f"{float(entry.get('similarity', 0)) * 100:.2f}"
    except (TypeError, ValueError):
        similarity_str = "0.00"

    episode = entry.get("episode")
    episode_str = str(episode) if episode is not None else "?"
    if anilist_id is None:
        id_str = "`N/A`"
    else:
        # Deep link opens the bot's own anime card; fall back to AniList when BOT_NAME is unset.
        bot_username = BOT_NAME.lstrip("@")
        card_url = (
            f"https://t.me/{bot_username}?start=anime_{anilist_id}"
            if bot_username
            else f"https://anilist.co/anime/{anilist_id}"
        )
        id_str = f"[{anilist_id}]({card_url})"

    caption = (
        f"**Title**: {title_line}\n"
        f"**Anilist ID:** {id_str}\n"
        f"**Similarity**: `{similarity_str}`\n"
        f"**Episode**: `{episode_str}`"
    )
    return caption, anilist_id, entry.get("video"), inline_adult


async def _is_blocked_nsfw(
    chat_id: int, anilist_id: int | None, inline_adult: bool | None
) -> bool:
    """Return True if the chat enforces SFW mode and the matched anime is 18+."""
    if not await SFW_GROUPS.find_one({"_id": int(chat_id)}):
        return False
    if inline_adult is not None:
        return inline_adult
    if anilist_id is None:
        return False
    try:
        return await check_if_adult(int(anilist_id)) == "True"
    except Exception as exc:
        logger.warning("Failed SFW check for anime %s, failing closed: %s", anilist_id, exc)
        return True


_FRAME_ORDINALS = ("1st Frame", "2nd Frame", "3rd Frame", "4th Frame", "5th Frame", "6th Frame")


def frame_timestamps(duration: float) -> list[float]:
    """Pick frame timestamps (seconds) to search, scaled to clip length.

    - unknown length: first frame only
    - under 1s: one frame at 50%
    - 1s to 5s: 0%, 33%, 66%, 100%
    - over 5s: 0%, 20%, 40%, 60%, 80%, 100%

    "100%" is taken 0.1s before the end (ffmpeg returns nothing at the exact end);
    other points are never clamped, so short clips keep their true midpoint.
    If none of these yield a frame, `_extract_frames` falls back to the first frame.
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


async def _probe_duration(video_path: str) -> float:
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
        stdout, _ = await proc.communicate()
        return max(0.0, float(stdout.decode().strip() or 0.0))
    except (OSError, ValueError):
        return 0.0


async def _extract_frames(
    client: Client, message: Message, status_msg: Message, replied: Message
) -> list[str]:
    """Extract frames for videos/GIFs (see `frame_timestamps`), or 1 image for static media."""
    is_video_media = bool(
        replied.video
        or replied.animation
        or (replied.sticker and getattr(replied.sticker, "is_video", False))
    )
    if not is_video_media:
        single = await media_to_image(client, message, status_msg, replied)
        return [single] if single else []

    os.makedirs(DOWN_PATH, exist_ok=True)
    downloaded = await client.download_media(
        replied, file_name=os.path.join(DOWN_PATH, f"{rand_key()}_{replied.id}")
    )
    if not downloaded or not os.path.exists(downloaded):
        with suppress(RPCError):
            await status_msg.edit_text("Failed to download media.")
        return []

    frames: list[str] = []
    try:
        timestamps = frame_timestamps(await _probe_duration(downloaded))
        for ts in timestamps:
            out_jpg = os.path.join(DOWN_PATH, f"{rand_key()}.jpg")
            await take_screen_shot(downloaded, ts, out_jpg)
            if os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 0:
                frames.append(out_jpg)
            elif os.path.exists(out_jpg):
                with suppress(OSError):
                    os.remove(out_jpg)
        if not frames and timestamps != [0.0]:
            # e.g. a one-frame clip: seeking to its midpoint skips the only frame.
            out_jpg = os.path.join(DOWN_PATH, f"{rand_key()}.jpg")
            await take_screen_shot(downloaded, 0.0, out_jpg)
            if os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 0:
                frames.append(out_jpg)
            elif os.path.exists(out_jpg):
                with suppress(OSError):
                    os.remove(out_jpg)
    finally:
        if os.path.exists(downloaded):
            with suppress(OSError):
                os.remove(downloaded)
    if not frames:
        with suppress(RPCError):
            await status_msg.edit_text("Failed to extract image frames from media.")
    return frames


def _build_trace_buttons(
    anilist_id: int | None,
    is_nsfw_blocked: bool,
    page_idx: int,
    total_results: int,
    cache_key: str,
    user_id: int | str,
    frame_idx: int = 0,
    total_frames: int = 1,
) -> InlineKeyboardMarkup:
    """Build navigation, frame-switch, and AniList link buttons for trace.moe results."""
    rows: list[list[InlineKeyboardButton]] = []
    if not is_nsfw_blocked and anilist_id is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    "More Info",
                    url=f"https://anilist.co/anime/{anilist_id}",
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    if page_idx > 0:
        nav_row.append(
            InlineKeyboardButton(
                "Back",
                callback_data=f"tracech_{page_idx - 1}_{frame_idx}_{cache_key}_{user_id}",
            )
        )
    if page_idx + 1 < total_results:
        nav_row.append(
            InlineKeyboardButton(
                "Next",
                callback_data=f"tracech_{page_idx + 1}_{frame_idx}_{cache_key}_{user_id}",
            )
        )
    if nav_row:
        rows.append(nav_row)

    if total_frames > 1:
        frame_row: list[InlineKeyboardButton] = []
        if frame_idx > 0:
            frame_row.append(
                InlineKeyboardButton(
                    "Prev Frame",
                    callback_data=f"tracech_0_{frame_idx - 1}_{cache_key}_{user_id}",
                )
            )
        if frame_idx + 1 < total_frames:
            frame_row.append(
                InlineKeyboardButton(
                    "Next Frame",
                    callback_data=f"tracech_0_{frame_idx + 1}_{cache_key}_{user_id}",
                )
            )
        if frame_row:
            rows.append(frame_row)
    return InlineKeyboardMarkup(rows)


async def _search_frames(frame_paths: list[str]) -> list[list[dict]]:
    """trace.moe results for each frame that matched; a ServerError is retried once, then skipped."""
    session = await get_session()
    tracemoe = tracemoepy.AsyncTrace(session=session)
    frames_results: list[list[dict]] = []
    for frame_path in frame_paths:
        try:
            search_data = await tracemoe.search(frame_path, upload_file=True)
        except ServerError:
            try:
                search_data = await tracemoe.search(frame_path, upload_file=True)
            except ServerError:
                continue
        res = (search_data or {}).get("result") or []
        if res:
            frames_results.append(res)
    return frames_results


async def _report_trace_failure(status_msg: Message, replied: Message, fallback: str) -> None:
    """Show the last traceback line to the user and log the full traceback (call from except)."""
    trace_str = format_exc()
    err_lines = [ln for ln in trace_str.splitlines() if ln.strip()]
    summary_line = err_lines[-1] if err_lines else fallback
    await status_msg.edit_text(
        f"{summary_line}\n\nTrying again in 2-3 minutes might just fix this"
    )
    await clog("ANIBOT", trace_str, "TRACEMOE", replied=replied)


async def _send_trace_result(
    message: Message, caption: str, preview_url: str | None, is_nsfw_blocked: bool, markup
) -> None:
    """Reply with the match: NSFW placeholder, the preview clip, or text when there is no preview."""
    if is_nsfw_blocked:
        await message.reply_photo(
            secrets.choice(no_pic),
            caption="The results seems to be 18+ and not allowed in this group",
            reply_markup=markup,
        )
    elif preview_url:
        try:
            await message.reply_video(preview_url, caption=caption, reply_markup=markup)
        except (WebpageMediaEmpty, WebpageCurlFailed):
            # Telegram could not fetch trace.moe's preview clip; show a placeholder image instead.
            await message.reply_photo(failed_pic, caption=caption, reply_markup=markup)
    else:
        await message.reply_text(caption, reply_markup=markup)


@anibot.on_message(_REVERSE_FILTER)
@anibot.on_edited_message(_REVERSE_FILTER)
@control_user
async def reverse_search_cmd(client: Client, message: Message):
    """Reverse search anime clips, GIFs, stickers, or screenshots via trace.moe."""
    chat_id = message.chat.id
    user_id = extract_user_id(message)
    if await is_cmd_disabled(chat_id, "reverse"):
        return

    status_msg = await message.reply_text("Reverse searching the given media")
    replied = message.reply_to_message
    if not replied:
        await status_msg.edit_text("Reply to some media !")
        await asyncio.sleep(5)
        with suppress(RPCError):
            await status_msg.delete()
        return

    frame_paths: list[str] = []
    frames_results: list[list[dict]] = []
    try:
        try:
            frame_paths = await _extract_frames(client, message, status_msg, replied)
        except Exception:
            with suppress(RPCError):
                await status_msg.edit_text("Failed to process this media. Try again later.")
            raise  # control_user reports the traceback to LOG_CHANNEL_ID
        if not frame_paths:
            return

        try:
            frames_results = await _search_frames(frame_paths)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            await status_msg.edit_text(
                "Request to trace.moe timed out.\n\n"
                "Trying again in 2-3 minutes might just fix this."
            )
            return
        except Exception:
            await _report_trace_failure(status_msg, replied, "Reverse search failed")
            return
    finally:
        for fp in frame_paths:
            if fp and os.path.exists(fp):
                with suppress(OSError):
                    os.remove(fp)

    if not frames_results:
        await status_msg.edit_text("No matching anime scene found!!!")
        return

    results = frames_results[0]
    first_entry = results[0]
    caption, anilist_id, preview_url, inline_adult = _extract_entry_details(first_entry)
    if len(frames_results) > 1:
        caption = f"**{_FRAME_ORDINALS[0]}**\n\n{caption}"
    is_nsfw_blocked = await _is_blocked_nsfw(chat_id, anilist_id, inline_adult)

    cache_key = rand_key()
    TRACE_MOE[cache_key] = frames_results
    await cache_set(f"tracemoe:{cache_key}", frames_results)

    markup = _build_trace_buttons(
        anilist_id=anilist_id,
        is_nsfw_blocked=is_nsfw_blocked,
        page_idx=0,
        total_results=len(results),
        cache_key=cache_key,
        user_id=user_id,
        frame_idx=0,
        total_frames=len(frames_results),
    )

    try:
        await _send_trace_result(message, caption, preview_url, is_nsfw_blocked, markup)
    except Exception:
        await _report_trace_failure(status_msg, replied, "Failed to send result")
        return

    with suppress(RPCError):
        await status_msg.delete()


def _parse_trace_callback(data: str | None) -> tuple[str, str, str, str] | None:
    """Split `tracech_<page>[_<frame>]_<cache_key>_<user_id>` into its parts."""
    parts = (data or "").split("_")
    if len(parts) < 4:
        return None
    if len(parts) >= 5:
        return parts[1], parts[2], parts[3], parts[-1]
    return parts[1], "0", parts[2], parts[-1]


async def _load_trace_cache(cache_key: str):
    """Return cached trace.moe results from memory, falling back to the shared cache."""
    cached = TRACE_MOE.get(cache_key)
    if not cached:
        cached = await cache_get(f"tracemoe:{cache_key}")
        if cached:
            TRACE_MOE[cache_key] = cached
    return cached


def _frame_caption(caption: str, frame_idx: int, total_frames: int) -> str:
    """Prefix the caption with the frame label when several frames were searched."""
    if total_frames <= 1:
        return caption
    label = _FRAME_ORDINALS[frame_idx] if frame_idx < len(_FRAME_ORDINALS) else f"Frame {frame_idx + 1}"
    return f"**{label}**\n\n{caption}"


def _trace_media_item(is_nsfw_blocked: bool, preview_url: str | None, caption: str):
    """Pick the media shown for a result: NSFW notice, video preview, or fallback picture."""
    if is_nsfw_blocked:
        return InputMediaPhoto(
            secrets.choice(no_pic),
            caption="The results seems to be 18+ and not allowed in this group",
        )
    if preview_url:
        return InputMediaVideo(preview_url, caption=caption)
    return InputMediaPhoto(failed_pic, caption=caption)


@anibot.on_callback_query(filters.regex(pattern=r"^tracech_(.*)"))
@check_user
async def tracemoe_btn(client: Client, cq: CallbackQuery):
    """Paginate through cached trace.moe search matches."""
    parsed = _parse_trace_callback(cq.data)
    if parsed is None:
        return await cq.answer("Invalid callback data.", show_alert=True)
    page_str, frame_str, cache_key, user_id = parsed

    cached = await _load_trace_cache(cache_key)
    if not cached:
        return await cq.answer(
            "Query Expired!!!\nCreate new one", show_alert=True
        )

    frames_results = cached if isinstance(cached, list) else [(cached.get("result") or [])]
    try:
        page_idx = int(page_str)
        frame_idx = int(frame_str)
    except ValueError:
        return await cq.answer("Invalid page.", show_alert=True)

    if not (0 <= frame_idx < len(frames_results)):
        return await cq.answer("No more frames available.", show_alert=True)
    results = frames_results[frame_idx]
    if not (0 <= page_idx < len(results)):
        return await cq.answer("No more results available.", show_alert=True)

    caption, anilist_id, preview_url, inline_adult = _extract_entry_details(results[page_idx])
    caption = _frame_caption(caption, frame_idx, len(frames_results))
    chat_id = cq.message.chat.id if cq.message and cq.message.chat else 0
    is_nsfw_blocked = await _is_blocked_nsfw(chat_id, anilist_id, inline_adult)

    markup = _build_trace_buttons(
        anilist_id=anilist_id,
        is_nsfw_blocked=is_nsfw_blocked,
        page_idx=page_idx,
        total_results=len(results),
        cache_key=cache_key,
        user_id=user_id,
        frame_idx=frame_idx,
        total_frames=len(frames_results),
    )
    media_item = _trace_media_item(is_nsfw_blocked, preview_url, caption)

    try:
        await cq.edit_message_media(media_item, reply_markup=markup)
    except (WebpageMediaEmpty, WebpageCurlFailed):
        with suppress(MessageNotModified):
            await cq.edit_message_media(
                InputMediaPhoto(failed_pic, caption=caption),
                reply_markup=markup,
            )
    except MessageNotModified:
        pass

    await cq.answer()
