"""Reverse image search plugin powered by SauceNAO JSON API v2."""

import asyncio
import os
from contextlib import suppress
from typing import cast

import aiohttp
from aiohttp import FormData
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
    LinkPreviewOptions,
    Message,
)

from .. import DOWN_PATH, SAUCENAO_API_KEY, get_session
from ..utils import rich
from ..utils.frames import (
    FRAME_MEDIA_ID,
    FRAME_ORDINALS,
    extract_frames,
    frame_label,
    frame_media,
    upload_frames,
)
from ..utils.helper import (
    BoundedDict,
    cache_get,
    cache_set,
    callback_text,
    chat_id_of,
    extract_user_id,
    nsfw_spoiler,
    on_button,
    on_command,
    rand_key,
)
from ..utils.tg import URL_MEDIA_ERRORS, failed_pic, is_http_url, nav_row

SAUCENAO_URL = "https://saucenao.com/search.php"
SAUCE_CACHE: BoundedDict = BoundedDict(maxsize=300)
SAUCE_FRAMES: BoundedDict = BoundedDict(maxsize=300)
MIN_SIMILARITY = 55.0
# SauceNAO's free tier allows 4 searches per 30s, so a clip is searched at most 3 times.
MAX_SAUCE_FRAMES = 3


def _read_file_bytes(file_path: str) -> bytes:
    """Read raw image bytes for upload; only files inside DOWN_PATH are allowed."""
    root = os.path.realpath(DOWN_PATH)
    path = os.path.realpath(file_path)
    if os.path.commonpath((root, path)) != root:
        raise ValueError(f"refusing to read outside {DOWN_PATH}: {file_path!r}")
    with open(path, "rb") as fp:
        return fp.read()


def _is_explicit(payload: dict, index: int) -> bool:
    """SauceNAO flags explicit results with a non-zero `hidden` in the result header."""
    results = payload.get("results") or []
    res_header = (results[index].get("header") or {}) if 0 <= index < len(results) else {}
    try:
        return int(res_header.get("hidden") or 0) > 0
    except (TypeError, ValueError):
        return False


def _similarity(res_header: dict) -> float:
    try:
        return float(res_header.get("similarity", 0))
    except (TypeError, ValueError):
        return 0.0


def _sauce_title_and_author(data: dict) -> tuple[str, str | None]:
    """Best available title and author across SauceNAO's per-index field names."""
    title = (
        data.get("title")
        or data.get("source")
        or data.get("eng_name")
        or data.get("jp_name")
        or "Untitled"
    )
    author = data.get("member_name") or data.get("author") or data.get("creator")
    if isinstance(author, list):
        author = ", ".join(str(item) for item in author if item)
    return title, author


def _source_link_rows(ext_urls: list) -> list[list[InlineKeyboardButton]]:
    """Up to four http(s) source links, two per row."""
    rows: list[list[InlineKeyboardButton]] = []
    url_row: list[InlineKeyboardButton] = []
    for url in ext_urls[:4]:
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        url_row.append(InlineKeyboardButton("Source Link", url=url))
        if len(url_row) == 2:
            rows.append(url_row)
            url_row = []
    if url_row:
        rows.append(url_row)
    return rows


def _sauce_nav_row(
    index: int, total: int, key: str, user: int, frame: int = 0
) -> list[InlineKeyboardButton]:
    return nav_row(
        f"sauce_{index - 1}_{frame}_{key}_{user}" if index > 0 else None,
        f"sauce_{index + 1}_{frame}_{key}_{user}" if index + 1 < total else None,
        first_cb=f"sauce_0_{frame}_{key}_{user}",
        last_cb=f"sauce_{total - 1}_{frame}_{key}_{user}",
    )


def _sauce_frame_row(frame: int, total_frames: int, key: str, user: int) -> list[InlineKeyboardButton]:
    """Prev/Next Frame buttons; switching frame starts again from that frame's first match."""
    if total_frames <= 1:
        return []
    return nav_row(
        f"sauce_0_{frame - 1}_{key}_{user}" if frame > 0 else None,
        f"sauce_0_{frame + 1}_{key}_{user}" if frame + 1 < total_frames else None,
        prev_label="Prev Frame",
        next_label="Next Frame",
    )


def _pick_sauce_frames(frame_paths: list[str]) -> list[str]:
    """Spread at most MAX_SAUCE_FRAMES picks over the clip, keeping the first and last."""
    if len(frame_paths) <= MAX_SAUCE_FRAMES:
        return frame_paths
    last = len(frame_paths) - 1
    picks = sorted({round(i * last / (MAX_SAUCE_FRAMES - 1)) for i in range(MAX_SAUCE_FRAMES)})
    return [frame_paths[i] for i in picks]


def _sauce_entry(payload: dict, index: int) -> tuple[list, dict, dict, dict]:
    """(results, response header, match header, match data) for one SauceNAO match."""
    results = payload.get("results") or []
    # Callers already keep index in range; the guard only satisfies static analysis.
    entry = results[index] if 0 <= index < len(results) else {}
    return results, payload.get("header") or {}, entry.get("header") or {}, entry.get("data") or {}


def _quota_text(header: dict) -> str:
    return f"{header.get('short_remaining', '?')}/30s, {header.get('long_remaining', '?')}/24h"


def _sauce_caption_lines(res_header: dict, data: dict, frame: int, total_frames: int) -> list[str]:
    """Frame label, low-confidence warning, title, author, similarity and source lines."""
    similarity = _similarity(res_header)
    title, author = _sauce_title_and_author(data)
    lines = []
    if total_frames > 1:
        ordinal = FRAME_ORDINALS[frame] if frame < len(FRAME_ORDINALS) else f"Frame {frame + 1}"
        lines.append(f"**{ordinal}** of {total_frames}")
    if similarity < MIN_SIMILARITY:
        lines.append("⚠️ **Low confidence match**")
    lines.append(f"**Title:** `{title}`")
    if author:
        lines.append(f"**Author:** `{author}`")
    lines.append(f"**Similarity:** `{similarity:.2f}%`")
    lines.append(f"**Source:** `{res_header.get('index_name', 'Unknown Source')}`")
    return lines


def _format_sauce_result(
    payload: dict, index: int, key: str, user: int, frame: int = 0, total_frames: int = 1
):
    """Format a single SauceNAO result entry into (caption, thumbnail_url, markup)."""
    results, header, res_header, data = _sauce_entry(payload, index)
    lines = _sauce_caption_lines(res_header, data, frame, total_frames)
    lines.append(f"**Result:** `{index + 1}/{len(results)}` | Quota: `{_quota_text(header)}`")

    buttons = _source_link_rows(data.get("ext_urls") or [])
    for row in (
        _sauce_nav_row(index, len(results), key, user, frame),
        _sauce_frame_row(frame, total_frames, key, user),
    ):
        if row:
            buttons.append(row)

    thumb = res_header.get("thumbnail")
    return "\n".join(lines), thumb if is_http_url(thumb) else None, InlineKeyboardMarkup(buttons)


def _sauce_rich_layouts(
    payload: dict,
    index: int,
    *,
    frame: int = 0,
    total_frames: int = 1,
    has_frame: bool = False,
    spoil_explicit: bool = True,
) -> list[str]:
    """One SauceNAO match as rich HTML: thumbnail, details table, searched frame, quota footer.

    The second layout drops the thumbnail, for when Telegram can't fetch it. An explicit
    match's thumbnail is spoilered when `spoil_explicit`; the searched frame never is.
    """
    results, header, res_header, data = _sauce_entry(payload, index)
    similarity = _similarity(res_header)
    title, author = _sauce_title_and_author(data)

    rows = [("Author", rich.esc(author))] if author else []
    rows.append(("Similarity", rich.esc(f"{similarity:.2f}%")))
    rows.append(("Source", rich.esc(res_header.get("index_name", "Unknown Source"))))
    low_confidence = similarity < MIN_SIMILARITY
    frame_name = frame_label(frame, total_frames) if total_frames > 1 else "Searched image"
    text_blocks = rich.join(
        rich.heading(rich.esc(title), 3),
        rich.blockquote("⚠️ <b>Low confidence match</b>, it may not be the source.") if low_confidence else None,
        rich.kv_table(rows),
        rich.details(rich.esc(frame_name), rich.image(f"tg://photo?id={FRAME_MEDIA_ID}")) if has_frame else None,
        rich.footer(rich.esc(f"Match {index + 1} of {len(results)} · SauceNAO quota {_quota_text(header)}")),
    )
    thumb = res_header.get("thumbnail")
    if not is_http_url(thumb):
        return [text_blocks]
    spoiler = spoil_explicit and _is_explicit(payload, index)
    return [rich.image(thumb, spoiler=spoiler) + text_blocks, text_blocks]


async def _query_saucenao(file_path: str) -> dict | None:
    """Upload image bytes to SauceNAO v2 JSON endpoint, returning None on network/HTTP error."""
    try:
        image_bytes = await asyncio.to_thread(_read_file_bytes, file_path)
        session = await get_session()
        form = FormData()
        form.add_field(
            "file",
            image_bytes,
            filename=os.path.basename(file_path),
        )
        params: dict[str, str | int] = {
            "api_key": SAUCENAO_API_KEY,
            "output_type": 2,
            "numres": 5,
        }
        async with session.post(SAUCENAO_URL, params=params, data=form) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
            return data if isinstance(data, dict) else None
    except (aiohttp.ClientError, ValueError, OSError):  # OSError covers TimeoutError
        return None


async def _search_sauce_frames(frame_paths: list[str]) -> tuple[list[dict], list[str], dict | None]:
    """Query SauceNAO frame by frame: (payloads with results, their frames, the last payload).

    Stops early when SauceNAO is unreachable or the short-term quota runs out.
    """
    payloads: list[dict] = []
    matched_paths: list[str] = []
    last_payload: dict | None = None
    for frame_path in _pick_sauce_frames(frame_paths):
        last_payload = await _query_saucenao(frame_path)
        if last_payload and last_payload.get("results"):
            payloads.append(last_payload)
            matched_paths.append(frame_path)
        remaining = ((last_payload or {}).get("header") or {}).get("short_remaining")
        if last_payload is None or remaining in (0, "0"):
            break  # rate limited or unreachable: keep what we have
    return payloads, matched_paths, last_payload


def _remove_files(paths: list[str]) -> None:
    for path in paths:
        if os.path.exists(path):
            with suppress(OSError):
                os.remove(path)


def _sauce_error_text(last_payload: dict | None) -> str:
    """What to tell the user when no frame matched: SauceNAO's own error if it sent one."""
    api_err = ((last_payload or {}).get("header") or {}).get("message")
    if api_err:
        return f"SauceNAO error: {api_err}"
    return "No SauceNAO results found (or rate limit reached)."


async def _search_replied_image(
    client: Client, message: Message, status_msg: Message, replied: Message
) -> tuple[list[dict], list[str | None], dict | None] | None:
    """(payloads per matched frame, uploaded frame IDs, last payload), or None when no frame
    could be taken (the status message then says why). Frame files are always removed."""
    frame_paths: list[str] = []
    try:
        frame_paths = await extract_frames(client, message, status_msg, replied)
        if not frame_paths:
            return None
        payloads, matched_paths, last_payload = await _search_sauce_frames(frame_paths)
        frame_ids = await upload_frames(client, chat_id_of(message), matched_paths)
    finally:
        _remove_files(frame_paths)
    return payloads, frame_ids, last_payload


async def _cache_sauce_results(payloads: list[dict], frame_ids: list[str | None]) -> str:
    """Store the matches (and any uploaded frames) under a new cache key for the buttons."""
    cache_key = rand_key()
    SAUCE_CACHE[cache_key] = payloads
    await cache_set(f"sauce:{cache_key}", payloads)
    if any(frame_ids):
        SAUCE_FRAMES[cache_key] = frame_ids
        await cache_set(f"sauce_frames:{cache_key}", frame_ids)
    return cache_key


async def _reply_sauce_plain(
    message: Message, payload: dict, caption: str, thumb: str | None, markup: InlineKeyboardMarkup
) -> None:
    """Reply with the match thumbnail and caption, or the caption alone if Telegram can't fetch it."""
    if thumb:
        try:
            await message.reply_photo(
                thumb,
                caption=caption,
                reply_markup=markup,
                has_spoiler=await nsfw_spoiler(message, _is_explicit(payload, 0)),
            )
            return
        except URL_MEDIA_ERRORS:
            pass
    await message.reply_text(
        caption,
        reply_markup=markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@on_command("sauce")
async def sauce_cmd(client: Client, message: Message):
    """Reverse search artwork or manga panels via SauceNAO."""
    if not SAUCENAO_API_KEY:
        return await message.reply_text("SAUCENAO_API_KEY is not configured.")

    replied = message.reply_to_message
    if not replied:
        return await message.reply_text(
            "Reply to an image, sticker, or GIF to search SauceNAO."
        )

    status_msg = cast(Message, await message.reply_text("Searching SauceNAO..."))
    searched = await _search_replied_image(client, message, status_msg, replied)
    if searched is None:
        return  # the status message now says what failed
    payloads, frame_ids, last_payload = searched
    if not payloads:
        return await status_msg.edit_text(_sauce_error_text(last_payload))

    user_id = extract_user_id(message)
    cache_key = await _cache_sauce_results(payloads, frame_ids)

    total_frames = len(payloads)
    caption, thumb, markup = _format_sauce_result(
        payloads[0], 0, cache_key, user_id, 0, total_frames
    )
    with suppress(RPCError):
        await status_msg.delete()

    if await _reply_sauce_rich(message, payloads[0], total_frames, frame_ids, markup):
        return
    await _reply_sauce_plain(message, payloads[0], caption, thumb, markup)


async def _reply_sauce_rich(
    message: Message,
    payload: dict,
    total_frames: int,
    frame_ids: list | None,
    markup: InlineKeyboardMarkup,
) -> bool:
    """Send the first match as a rich message; retry without the frame if Telegram refuses it."""
    media = frame_media(frame_ids, 0)
    spoil = await nsfw_spoiler(message, True)
    layouts = _sauce_rich_layouts(
        payload, 0, total_frames=total_frames, has_frame=media is not None, spoil_explicit=spoil
    )
    if await rich.try_reply_rich(message, layouts, reply_markup=markup, media=media):
        return True
    if media is None:
        return False
    layouts = _sauce_rich_layouts(payload, 0, total_frames=total_frames, spoil_explicit=spoil)
    return await rich.try_reply_rich(message, layouts, reply_markup=markup) is not None


def _parse_sauce_callback(data: str | None) -> tuple[str, str, str, str] | None:
    """Split `sauce_<match>[_<frame>]_<cache_key>_<user_id>` into its parts."""
    parts = (data or "").split("_")
    if len(parts) < 4:
        return None
    if len(parts) >= 5:
        return parts[1], parts[2], parts[3], parts[-1]
    return parts[1], "0", parts[2], parts[-1]


async def _load_sauce_cache(cache_key: str) -> list[dict] | None:
    """Cached per-frame payloads; an older single-payload entry counts as one frame."""
    cached = SAUCE_CACHE.get(cache_key)
    if not cached:
        cached = await cache_get(f"sauce:{cache_key}")
        if cached:
            SAUCE_CACHE[cache_key] = cached
    if isinstance(cached, dict):
        cached = [cached]
    return cached if isinstance(cached, list) and cached else None


async def _load_sauce_frames(cache_key: str) -> list | None:
    cached = SAUCE_FRAMES.get(cache_key)
    if cached is None:
        cached = await cache_get(f"sauce_frames:{cache_key}")
        if cached:
            SAUCE_FRAMES[cache_key] = cached
    return cached if isinstance(cached, list) else None


def _pick_sauce_page(payloads: list[dict], idx_str: str, frame_str: str, user_str: str):
    """(match index, frame index, user ID) for a button press, or the alert text to show."""
    try:
        index = int(idx_str)
        frame = int(frame_str)
        user_id = int(user_str)
    except ValueError:
        return "Invalid pagination state."
    if not (0 <= frame < len(payloads)):
        return "No more frames available."
    if not (0 <= index < len(payloads[frame].get("results") or [])):
        return "No more results available."
    return index, frame, user_id


async def _edit_sauce_rich(cq: CallbackQuery, payload: dict, index: int, *, cache_key: str, frame: int,
                           total_frames: int, caption: str, markup: InlineKeyboardMarkup, spoil: bool) -> None:
    """Redraw a rich SauceNAO card with the searched frame, else as rich text without it."""
    media = frame_media(await _load_sauce_frames(cache_key), frame)
    layouts = _sauce_rich_layouts(
        payload,
        index,
        frame=frame,
        total_frames=total_frames,
        has_frame=media is not None,
        spoil_explicit=spoil,
    )
    if not await rich.try_edit_rich(cq, layouts, reply_markup=markup, media=media):
        await rich.edit_rich(
            cq,
            _sauce_rich_layouts(
                payload, index, frame=frame, total_frames=total_frames, spoil_explicit=spoil
            ),
            caption,
            reply_markup=markup,
            disable_preview=True,
        )


async def _edit_sauce_plain(
    cq: CallbackQuery, caption: str, thumb: str | None, markup: InlineKeyboardMarkup, spoil: bool
) -> None:
    """Swap a photo card's picture and caption, or edit a text card's text."""
    with suppress(MessageNotModified):
        if cq.message and cq.message.photo:
            # Always swap the picture: editing only the caption would leave the
            # previous match's thumbnail above this match's details and links.
            try:
                await cq.edit_message_media(
                    InputMediaPhoto(
                        thumb or failed_pic,
                        caption=caption,
                        has_spoiler=spoil,
                    ),
                    reply_markup=markup,
                )
            except URL_MEDIA_ERRORS:
                await cq.edit_message_media(
                    InputMediaPhoto(failed_pic, caption=caption),
                    reply_markup=markup,
                )
        else:
            await cq.edit_message_text(
                caption,
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )


@on_button(r"^sauce_(.*)")
async def sauce_cb(_client: Client, cq: CallbackQuery):
    """Paginate through cached SauceNAO matches."""
    parsed = _parse_sauce_callback(callback_text(cq))
    if not parsed:
        return await cq.answer("Invalid callback data.", show_alert=True)

    idx_str, frame_str, cache_key, user_str = parsed
    payloads = await _load_sauce_cache(cache_key)
    if not payloads:
        return await cq.answer("Query expired, please search again.", show_alert=True)

    picked = _pick_sauce_page(payloads, idx_str, frame_str, user_str)
    if isinstance(picked, str):
        return await cq.answer(picked, show_alert=True)
    index, frame, user_id = picked
    payload = payloads[frame]

    total_frames = len(payloads)
    caption, thumb, markup = _format_sauce_result(
        payload, index, cache_key, user_id, frame, total_frames
    )
    spoil = await nsfw_spoiler(cq, _is_explicit(payload, index))
    if rich.is_rich(cq.message):
        await _edit_sauce_rich(cq, payload, index, cache_key=cache_key, frame=frame, total_frames=total_frames,
                               caption=caption, markup=markup, spoil=spoil)
    else:
        await _edit_sauce_plain(cq, caption, thumb, markup, spoil)
    await cq.answer()
