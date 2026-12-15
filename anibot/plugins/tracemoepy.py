"""Reverse anime scene search plugin powered by trace.moe."""

# Originally adapted from @DeletedUser420's Userge-Plugins repo
# (originally authored by Phyco-Ninja, https://github.com/Phyco-Ninja).

import asyncio
import logging
import os
import secrets
from contextlib import suppress
from traceback import format_exc
from typing import cast

import aiohttp
from pyrogram import Client
from pyrogram.errors import (
    MessageNotModified,
    RPCError,
)
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    InputRichMessageMedia,
    Message,
)
from tracemoepy.async_trace import AsyncTrace
from tracemoepy.errors import ServerError

from .. import BOT_NAME, get_session
from ..utils import rich
from ..utils.data_parser import check_if_adult
from ..utils.frames import FRAME_MEDIA_ID as _FRAME_MEDIA_ID
from ..utils.frames import FRAME_ORDINALS as _FRAME_ORDINALS
from ..utils.frames import extract_frames as _extract_frames
from ..utils.frames import frame_label as _frame_label
from ..utils.frames import frame_media as _frame_media
from ..utils.frames import upload_frames as _upload_frames
from ..utils.helper import (
    BoundedDict,
    cache_get,
    cache_set,
    callback_text,
    chat_id_of,
    clog,
    extract_user_id,
    is_sfw_chat,
    nsfw_spoiler,
    on_button,
    on_command,
    rand_key,
)
from ..utils.tg import URL_MEDIA_ERRORS, failed_pic, is_http_url, nav_row, no_pic

logger = logging.getLogger(__name__)

TRACE_MOE: BoundedDict = BoundedDict(maxsize=300)

_NSFW_NOTICE = "The results seems to be 18+ and not allowed in this group"


def _preview_url(entry: dict) -> str | None:
    """trace.moe's preview clip URL, or None unless it is http(s)."""
    video = entry.get("video")
    return video if is_http_url(video) else None


def _title_line(titles: dict) -> str:
    """Primary title, with the native one in backticks when it differs."""
    primary_title = titles.get("english") or titles.get("romaji") or titles.get("native") or "Unknown"
    native_title = titles.get("native")
    if native_title and native_title != primary_title:
        return f"{primary_title} (`{native_title}`)"
    return f"{primary_title}"


def _entry_anilist_fields(entry: dict) -> tuple[int | None, str, bool | None]:
    """(AniList ID, title line, trace.moe's 18+ flag) from a result's `anilist` field.

    trace.moe sends either the full AniList object or just its ID.
    """
    anilist_info = entry.get("anilist")
    if isinstance(anilist_info, dict):
        is_adult = anilist_info.get("isAdult")
        return (
            anilist_info.get("id"),
            _title_line(anilist_info.get("title") or {}),
            is_adult if isinstance(is_adult, bool) else None,
        )
    anilist_id = anilist_info if isinstance(anilist_info, int) else None
    return anilist_id, str(entry.get("filename") or "Unknown"), None


def _similarity_text(entry: dict) -> str:
    """Similarity as a percentage with two decimals ("0.00" when missing or bad)."""
    try:
        return f"{float(entry.get('similarity', 0)) * 100:.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _extract_entry_details(entry: dict) -> tuple[str, int | None, str | None, bool | None]:
    """Return (caption, anilist_id, preview_video_url, inline_is_adult) from a trace.moe result."""
    anilist_id, title_line, inline_adult = _entry_anilist_fields(entry)
    episode = entry.get("episode")
    episode_str = str(episode) if episode is not None else "?"
    # Deep link opens the bot's own anime card; falls back to AniList when BOT_NAME is unset.
    id_str = "`N/A`" if anilist_id is None else f"[{anilist_id}]({_card_url(anilist_id)})"

    caption = (
        f"**Title**: {title_line}\n"
        f"**Anilist ID:** {id_str}\n"
        f"**Similarity**: `{_similarity_text(entry)}`\n"
        f"**Episode**: `{episode_str}`"
    )
    return caption, anilist_id, _preview_url(entry), inline_adult


async def _match_is_adult(anilist_id: int | None, inline_adult: bool | None) -> bool:
    """Whether the matched anime is 18+: trace.moe's flag, else an AniList lookup by ID.

    A failed lookup counts as 18+ (fail closed).
    """
    if inline_adult is not None:
        return inline_adult is True
    if anilist_id is None:
        return False
    try:
        return await check_if_adult(int(anilist_id), fail_closed=True) == "True"
    except Exception as exc:
        logger.warning("Failed 18+ check for anime %s, failing closed: %s", anilist_id, exc)
        return True


async def _is_blocked_nsfw(
    chat_id: int, anilist_id: int | None, inline_adult: bool | None
) -> bool:
    """Return True if the chat enforces SFW mode and the matched anime is 18+."""
    if not await is_sfw_chat(chat_id):
        return False
    return await _match_is_adult(anilist_id, inline_adult)


async def _match_spoiler(
    update: Message | CallbackQuery, anilist_id: int | None, inline_adult: bool | None
) -> bool:
    """Spoiler this match's clip: it is 18+ and the chat keeps "Spoiler NSFW" on."""
    return await nsfw_spoiler(update, await _match_is_adult(anilist_id, inline_adult))


def _trace_cb(page_idx: int, frame_idx: int, cache_key: str, user_id: int | str) -> str:
    return f"tracech_{page_idx}_{frame_idx}_{cache_key}_{user_id}"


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
        rows.append([InlineKeyboardButton("More Info", url=f"https://anilist.co/anime/{anilist_id}")])

    def page_cb(page: int) -> str | None:
        return _trace_cb(page, frame_idx, cache_key, user_id) if 0 <= page < total_results else None

    results_row = nav_row(
        page_cb(page_idx - 1),
        page_cb(page_idx + 1),
        prev_label="Back",
        first_cb=_trace_cb(0, frame_idx, cache_key, user_id),
        last_cb=_trace_cb(total_results - 1, frame_idx, cache_key, user_id),
    )
    if results_row:
        rows.append(results_row)

    def frame_cb(frame: int) -> str | None:
        # Switching frame starts again from that frame's first result (page 0).
        return _trace_cb(0, frame, cache_key, user_id) if 0 <= frame < total_frames else None

    frame_row = total_frames > 1 and nav_row(
        frame_cb(frame_idx - 1), frame_cb(frame_idx + 1), prev_label="Prev Frame", next_label="Next Frame"
    )
    if frame_row:
        rows.append(frame_row)
    return InlineKeyboardMarkup(rows)


async def _search_frames(frame_paths: list[str]) -> list[list[dict]]:
    """trace.moe results for each frame that matched; a ServerError is retried once, then skipped."""
    return [results for _, results in await _search_frames_with_paths(frame_paths)]


async def _search_frames_with_paths(frame_paths: list[str]) -> list[tuple[str, list[dict]]]:
    """Like `_search_frames`, but keeps which frame file each result list came from."""
    session = await get_session()
    tracemoe = AsyncTrace(session=session)
    frames_results: list[tuple[str, list[dict]]] = []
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
            frames_results.append((frame_path, res))
    return frames_results


async def _report_trace_failure(status_msg: Message, replied: Message, fallback: str) -> None:
    """Show the last traceback line to the user and log the full traceback (call from except)."""
    trace_str = format_exc()
    err_lines = [ln for ln in trace_str.splitlines() if ln.strip()]
    summary_line = err_lines[-1] if err_lines else fallback
    # Log first, so a failed edit can't lose the traceback; edit even if logging fails.
    try:
        await clog("ANIBOT", trace_str, "TRACEMOE", replied=replied)
    finally:
        with suppress(RPCError):
            await status_msg.edit_text(
                f"{summary_line}\n\nTrying again in 2-3 minutes might just fix this"
            )


async def _send_trace_result(
    message: Message,
    caption: str,
    preview_url: str | None,
    is_nsfw_blocked: bool,
    markup,
    spoiler: bool = False,
) -> None:
    """Reply with the match: NSFW placeholder, the preview clip, or text when there is no preview.

    `spoiler` blurs the clip of an 18+ match (where 18+ results are allowed).
    """
    if is_nsfw_blocked:
        await message.reply_photo(
            secrets.choice(no_pic),
            caption=_NSFW_NOTICE,
            reply_markup=markup,
        )
    elif preview_url:
        try:
            await message.reply_video(
                preview_url, caption=caption, reply_markup=markup, has_spoiler=spoiler
            )
        except URL_MEDIA_ERRORS:
            # Telegram could not fetch trace.moe's preview clip; show a placeholder image instead.
            await message.reply_photo(failed_pic, caption=caption, reply_markup=markup)
    else:
        await message.reply_text(caption, reply_markup=markup)


# ---------------------------------------------------------------------------
# Rich result layout: preview clip, details table and the searched frame
# ---------------------------------------------------------------------------

# Searched frames are uploaded once and reused by file_id when paging results.
TRACE_FRAMES: BoundedDict = BoundedDict(maxsize=300)


def _format_scene_time(seconds: object) -> str | None:
    """`83.4` -> `1:23`, `3725` -> `1:02:05`; None for missing or bad values."""
    try:
        total = int(float(seconds))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    hours, rest = divmod(max(0, total), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _card_url(anilist_id: int) -> str:
    bot_username = BOT_NAME.lstrip("@")
    if bot_username:
        return f"https://t.me/{bot_username}?start=anime_{anilist_id}"
    return f"https://anilist.co/anime/{anilist_id}"


def _trace_titles(entry: dict) -> tuple[int | None, str, list[str]]:
    """(AniList ID, display title, other titles) of a trace.moe match."""
    anilist_info = entry.get("anilist")
    anilist_id: int | None = None
    if isinstance(anilist_info, dict):
        anilist_id = anilist_info.get("id")
        titles = anilist_info.get("title") or {}
        title = titles.get("english") or titles.get("romaji") or titles.get("native") or "Unknown"
        native = titles.get("native")
        romaji = titles.get("romaji")
    else:
        if isinstance(anilist_info, int):
            anilist_id = anilist_info
        title = str(entry.get("filename") or "Unknown")
        native = romaji = None

    alt_titles = [alt for alt in dict.fromkeys((romaji, native)) if alt and alt != title]
    return anilist_id, title, alt_titles


def _trace_rows(entry: dict, anilist_id: int | None) -> list[tuple[str, str]]:
    """The AniList / Episode / Scene / Similarity rows of a trace.moe match."""
    try:
        similarity = f"{float(entry.get('similarity', 0)) * 100:.2f}%"
    except (TypeError, ValueError):
        similarity = "?"
    episode = entry.get("episode")
    scene_from = _format_scene_time(entry.get("from"))
    scene_to = _format_scene_time(entry.get("to"))
    scene = (
        f"{scene_from} – {scene_to}" if scene_from and scene_to and scene_from != scene_to
        else scene_from
    )

    rows: list[tuple[str, str]] = []
    if anilist_id is not None:
        rows.append(("AniList", rich.link(_card_url(anilist_id), rich.esc(anilist_id))))
    rows.append(("Episode", rich.esc(episode if episode is not None else "?")))
    if scene:
        rows.append(("Scene", rich.esc(scene)))
    rows.append(("Similarity", rich.esc(similarity)))
    return rows


def _trace_rich_layouts(
    entry: dict,
    *,
    is_nsfw_blocked: bool,
    page_idx: int,
    total_results: int,
    frame_idx: int,
    total_frames: int,
    has_frame: bool,
    spoiler: bool = False,
) -> list[str]:
    """Rich HTML for one match: with the preview clip first, then without it as a fallback."""
    if is_nsfw_blocked:
        body = rich.join(
            rich.image(secrets.choice(no_pic)),
            rich.paragraph(rich.esc(_NSFW_NOTICE)),
        )
        return [body]

    # `spoiler` (an 18+ match, "Spoiler NSFW" on) blurs the clip. The searched frame is
    # the user's own and never is.
    anilist_id, title, alt_titles = _trace_titles(entry)
    rows = _trace_rows(entry, anilist_id)

    match_line = f"Match {page_idx + 1} of {total_results} · trace.moe"
    frame_block = (
        rich.details(
            rich.esc(_frame_label(frame_idx, total_frames)),
            rich.image(f"tg://photo?id={_FRAME_MEDIA_ID}"),
        )
        if has_frame
        else None
    )
    text_blocks = rich.join(
        rich.heading(rich.esc(title), 3),
        rich.paragraph("<i>" + rich.esc(" · ".join(alt_titles)) + "</i>") if alt_titles else None,
        rich.kv_table(rows),
        frame_block,
        rich.footer(rich.esc(match_line)),
    )
    preview_url = _preview_url(entry)
    layouts = []
    if preview_url:
        layouts.append(rich.video(str(preview_url), spoiler=spoiler) + text_blocks)
    layouts.append(rich.image(failed_pic) + text_blocks if preview_url else text_blocks)
    return layouts


async def _load_frame_ids(cache_key: str) -> list | None:
    cached = TRACE_FRAMES.get(cache_key)
    if cached is None:
        cached = await cache_get(f"tracemoe_frames:{cache_key}")
        if cached:
            TRACE_FRAMES[cache_key] = cached
    return cached if isinstance(cached, list) else None


async def _send_trace_rich(
    message: Message,
    entry: dict,
    *,
    is_nsfw_blocked: bool,
    total_results: int,
    total_frames: int,
    frame_ids: list | None,
    markup,
    spoil: bool = False,
) -> bool:
    """Send the first match as a rich message; False if Telegram refused every layout."""
    media = None if is_nsfw_blocked else _frame_media(frame_ids, 0)
    layouts = _trace_rich_layouts(
        entry,
        is_nsfw_blocked=is_nsfw_blocked,
        page_idx=0,
        total_results=total_results,
        frame_idx=0,
        total_frames=total_frames,
        has_frame=media is not None,
        spoiler=spoil,
    )
    sent = await rich.try_reply_rich(message, layouts, reply_markup=markup, media=media)
    if sent is None and media is not None:
        # The frame itself may be what Telegram refused; the match matters more.
        layouts = _trace_rich_layouts(
            entry,
            is_nsfw_blocked=is_nsfw_blocked,
            page_idx=0,
            total_results=total_results,
            frame_idx=0,
            total_frames=total_frames,
            has_frame=False,
            spoiler=spoil,
        )
        sent = await rich.try_reply_rich(message, layouts, reply_markup=markup)
    return sent is not None


def _remove_files(paths: list[str]) -> None:
    """Delete temporary frame files, ignoring ones already gone."""
    for fp in paths:
        if fp and os.path.exists(fp):
            with suppress(OSError):
                os.remove(fp)


async def _search_replied_media(
    client: Client,
    message: Message,
    status_msg: Message,
    replied: Message,
    chat_id: int,
) -> tuple[list[list[dict]], list[str | None]] | None:
    """(results per frame, uploaded frame IDs), or None once the user has been told why not.

    Frame files are always removed. A failed frame extraction is re-raised after the status
    message says so, so control_user reports the traceback to LOG_CHANNEL_ID.
    """
    frame_paths: list[str] = []
    try:
        try:
            frame_paths = await _extract_frames(client, message, status_msg, replied)
        except Exception:
            with suppress(RPCError):
                await status_msg.edit_text("Failed to process this media. Try again later.")
            raise  # control_user reports the traceback to LOG_CHANNEL_ID
        if not frame_paths:
            return None

        try:
            matched = await _search_frames_with_paths(frame_paths)
            frames_results = [results for _, results in matched]
            frame_ids = await _upload_frames(client, chat_id, [path for path, _ in matched])
        except (TimeoutError, aiohttp.ClientError):
            await status_msg.edit_text(
                "Request to trace.moe timed out.\n\n"
                "Trying again in 2-3 minutes might just fix this."
            )
            return None
        except Exception:
            await _report_trace_failure(status_msg, replied, "Reverse search failed")
            return None
    finally:
        _remove_files(frame_paths)
    return frames_results, frame_ids


async def _cache_trace_results(frames_results: list[list[dict]], frame_ids: list[str | None]) -> str:
    """Store the results (and any uploaded frames) under a new cache key for the buttons."""
    cache_key = rand_key()
    TRACE_MOE[cache_key] = frames_results
    await cache_set(f"tracemoe:{cache_key}", frames_results)
    if any(frame_ids):
        TRACE_FRAMES[cache_key] = frame_ids
        await cache_set(f"tracemoe_frames:{cache_key}", frame_ids)
    return cache_key


async def _status_then_delete(status_msg: Message, text: str) -> None:
    """Show `text` on the status message for a few seconds, then remove it."""
    await status_msg.edit_text(text)
    await asyncio.sleep(5)
    with suppress(RPCError):
        await status_msg.delete()


async def _match_view(
    update: Message | CallbackQuery, chat_id: int, entry: dict
) -> tuple[str, int | None, str | None, bool, bool]:
    """(caption, AniList ID, preview URL, blocked as 18+ here, spoiler the clip) for one match."""
    caption, anilist_id, preview_url, inline_adult = _extract_entry_details(entry)
    is_nsfw_blocked = await _is_blocked_nsfw(chat_id, anilist_id, inline_adult)
    spoil = not is_nsfw_blocked and await _match_spoiler(update, anilist_id, inline_adult)
    return caption, anilist_id, preview_url, is_nsfw_blocked, spoil


async def _first_match_view(
    message: Message,
    chat_id: int,
    user_id: int,
    frames_results: list[list[dict]],
    frame_ids: list[str | None],
) -> tuple[str, str | None, bool, bool, InlineKeyboardMarkup]:
    """(caption, preview URL, blocked as 18+, spoiler, buttons) for the first frame's best match.

    Caches the results for the buttons.
    """
    results = frames_results[0]
    caption, anilist_id, preview_url, is_nsfw_blocked, spoil = await _match_view(message, chat_id, results[0])
    caption = _frame_caption(caption, 0, len(frames_results))

    cache_key = await _cache_trace_results(frames_results, frame_ids)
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
    return caption, preview_url, is_nsfw_blocked, spoil, markup


@on_command("reverse")
async def reverse_search_cmd(client: Client, message: Message):
    """Reverse search anime clips, GIFs, stickers, or screenshots via trace.moe."""
    chat_id = chat_id_of(message)
    user_id = extract_user_id(message)
    status_msg = cast(Message, await message.reply_text("Reverse searching the given media"))
    replied = message.reply_to_message
    if not replied:
        return await _status_then_delete(status_msg, "Reply to some media !")

    searched = await _search_replied_media(client, message, status_msg, replied, chat_id)
    if searched is None:
        return
    frames_results, frame_ids = searched

    if not frames_results:
        await status_msg.edit_text("No matching anime scene found!!!")
        return

    caption, preview_url, is_nsfw_blocked, spoil, markup = await _first_match_view(
        message, chat_id, user_id, frames_results, frame_ids
    )
    try:
        sent_rich = await _send_trace_rich(
            message,
            frames_results[0][0],
            is_nsfw_blocked=is_nsfw_blocked,
            total_results=len(frames_results[0]),
            total_frames=len(frames_results),
            frame_ids=frame_ids,
            markup=markup,
            spoil=spoil,
        )
        if not sent_rich:
            await _send_trace_result(message, caption, preview_url, is_nsfw_blocked, markup, spoiler=spoil)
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


def _trace_media_item(
    is_nsfw_blocked: bool, preview_url: str | None, caption: str, spoiler: bool = False
):
    """Pick the media shown for a result: NSFW notice, video preview, or fallback picture."""
    if is_nsfw_blocked:
        return InputMediaPhoto(secrets.choice(no_pic), caption=caption)
    if preview_url:
        return InputMediaVideo(preview_url, caption=caption, has_spoiler=spoiler)
    return InputMediaPhoto(failed_pic, caption=caption)


def _pick_trace_page(cached, page_str: str, frame_str: str) -> tuple[list[list[dict]], int, int] | str:
    """(results per frame, frame index, page index) for a button press, or the alert to show."""
    frames_results = cached if isinstance(cached, list) else [(cached.get("result") or [])]
    try:
        page_idx = int(page_str)
        frame_idx = int(frame_str)
    except ValueError:
        return "Invalid page."
    if not (0 <= frame_idx < len(frames_results)):
        return "No more frames available."
    if not (0 <= page_idx < len(frames_results[frame_idx])):
        return "No more results available."
    return frames_results, frame_idx, page_idx


def _cq_chat_id(cq: CallbackQuery) -> int:
    """The chat the button was pressed in (0 when unknown, e.g. inline messages)."""
    return (cq.message.chat.id if cq.message and cq.message.chat else None) or 0


@on_button(r"^tracech_(.*)")
async def tracemoe_btn(_client: Client, cq: CallbackQuery):
    """Paginate through cached trace.moe search matches."""
    parsed = _parse_trace_callback(callback_text(cq))
    if parsed is None:
        return await cq.answer("Invalid callback data.", show_alert=True)
    page_str, frame_str, cache_key, user_id = parsed

    cached = await _load_trace_cache(cache_key)
    if not cached:
        return await cq.answer(
            "Query Expired!!!\nCreate new one", show_alert=True
        )

    picked = _pick_trace_page(cached, page_str, frame_str)
    if isinstance(picked, str):
        return await cq.answer(picked, show_alert=True)
    frames_results, frame_idx, page_idx = picked
    results = frames_results[frame_idx]

    caption, anilist_id, preview_url, is_nsfw_blocked, spoil = await _match_view(
        cq, _cq_chat_id(cq), results[page_idx]
    )
    caption = (
        _NSFW_NOTICE if is_nsfw_blocked else _frame_caption(caption, frame_idx, len(frames_results))
    )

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
    if rich.is_rich(cq.message):
        media = None if is_nsfw_blocked else _frame_media(await _load_frame_ids(cache_key), frame_idx)
        layouts = _trace_rich_layouts(
            results[page_idx],
            is_nsfw_blocked=is_nsfw_blocked,
            page_idx=page_idx,
            total_results=len(results),
            frame_idx=frame_idx,
            total_frames=len(frames_results),
            has_frame=media is not None,
            spoiler=spoil,
        )
        await _edit_trace_rich(cq, layouts, caption, markup, media)
    else:
        await _edit_trace_media(cq, _trace_media_item(is_nsfw_blocked, preview_url, caption, spoiler=spoil), caption, markup)
    await cq.answer()


async def _edit_trace_rich(
    cq: CallbackQuery,
    layouts: list[str],
    caption: str,
    markup: InlineKeyboardMarkup,
    media: list[InputRichMessageMedia] | None,
) -> None:
    """Redraw a rich trace card, or fall back to a plain rich text edit."""
    if not await rich.try_edit_rich(cq, layouts, reply_markup=markup, media=media):
        await rich.edit_rich(cq, [], caption, reply_markup=markup)


async def _edit_trace_media(
    cq: CallbackQuery,
    media_item: InputMediaPhoto | InputMediaVideo,
    caption: str,
    markup: InlineKeyboardMarkup,
) -> None:
    """Swap the card's photo for the new match, falling back to the failed picture."""
    try:
        await cq.edit_message_media(media_item, reply_markup=markup)
    except URL_MEDIA_ERRORS:
        with suppress(MessageNotModified):
            await cq.edit_message_media(
                InputMediaPhoto(failed_pic, caption=caption),
                reply_markup=markup,
            )
    except MessageNotModified:
        pass
