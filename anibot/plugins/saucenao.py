"""Reverse image search plugin powered by SauceNAO JSON API v2."""

import asyncio
import os
from contextlib import suppress

import aiohttp
from aiohttp import FormData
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
    LinkPreviewOptions,
    Message,
)

from .. import BOT_NAME, SAUCENAO_API_KEY, TRIGGERS, anibot, get_session
from ..utils.helper import (
    BoundedDict,
    cache_get,
    cache_set,
    check_user,
    control_user,
    extract_user_id,
    is_cmd_disabled,
    media_to_image,
    rand_key,
)

SAUCENAO_URL = "https://saucenao.com/search.php"
SAUCE_CACHE: BoundedDict = BoundedDict(maxsize=300)
MIN_SIMILARITY = 55.0

_SAUCE_FLT = filters.command(["sauce", f"sauce{BOT_NAME}"], prefixes=TRIGGERS)


def _read_file_bytes(file_path: str) -> bytes:
    """Read raw image bytes from disk for upload."""
    with open(file_path, "rb") as fp:
        return fp.read()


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


def _sauce_nav_row(index: int, total: int, key: str, user: int) -> list[InlineKeyboardButton]:
    nav_row: list[InlineKeyboardButton] = []
    if index > 0:
        nav_row.append(
            InlineKeyboardButton("Prev", callback_data=f"sauce_{index - 1}_{key}_{user}")
        )
    if index + 1 < total:
        nav_row.append(
            InlineKeyboardButton("Next", callback_data=f"sauce_{index + 1}_{key}_{user}")
        )
    return nav_row


def _format_sauce_result(payload: dict, index: int, key: str, user: int):
    """Format a single SauceNAO result entry into (caption, thumbnail_url, markup)."""
    results = payload.get("results") or []
    header = payload.get("header") or {}
    # Callers already keep index in range; the guard only satisfies static analysis.
    entry = results[index] if 0 <= index < len(results) else {}
    res_header = entry.get("header") or {}
    data = entry.get("data") or {}
    similarity = _similarity(res_header)
    index_name = res_header.get("index_name", "Unknown Source")
    title, author = _sauce_title_and_author(data)

    lines = []
    if similarity < MIN_SIMILARITY:
        lines.append("⚠️ **Low confidence match**")
    lines.append(f"**Title:** `{title}`")
    if author:
        lines.append(f"**Author:** `{author}`")
    lines.append(f"**Similarity:** `{similarity:.2f}%`")
    lines.append(f"**Source:** `{index_name}`")
    lines.append(
        f"**Result:** `{index + 1}/{len(results)}` | "
        f"Quota: `{header.get('short_remaining', '?')}/30s, {header.get('long_remaining', '?')}/24h`"
    )

    buttons = _source_link_rows(data.get("ext_urls") or [])
    nav_row = _sauce_nav_row(index, len(results), key, user)
    if nav_row:
        buttons.append(nav_row)

    thumb = res_header.get("thumbnail")
    return "\n".join(lines), thumb, InlineKeyboardMarkup(buttons)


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
        params = {
            "api_key": SAUCENAO_API_KEY,
            "output_type": 2,
            "numres": 5,
        }
        async with session.post(SAUCENAO_URL, params=params, data=form) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
            return data if isinstance(data, dict) else None
    except (TimeoutError, aiohttp.ClientError, ValueError, OSError):
        return None


@anibot.on_message(_SAUCE_FLT)
@anibot.on_edited_message(_SAUCE_FLT)
@control_user
async def sauce_cmd(client: Client, message: Message):
    """Reverse search artwork or manga panels via SauceNAO."""
    chat_id = message.chat.id
    if await is_cmd_disabled(chat_id, "sauce"):
        return
    if not SAUCENAO_API_KEY:
        return await message.reply_text("SAUCENAO_API_KEY is not configured.")

    replied = message.reply_to_message
    if not replied:
        return await message.reply_text(
            "Reply to an image, sticker, or GIF to search SauceNAO."
        )

    status_msg = await message.reply_text("Searching SauceNAO...")
    media_path: str | None = None
    try:
        media_path = await media_to_image(client, message, status_msg, replied)
        if not media_path:
            with suppress(RPCError):
                await status_msg.delete()
            return
        payload = await _query_saucenao(media_path)
    finally:
        if media_path and os.path.exists(media_path):
            with suppress(OSError):
                os.remove(media_path)

    if not payload or not payload.get("results"):
        api_err = ((payload or {}).get("header") or {}).get("message")
        err_text = (
            f"SauceNAO error: {api_err}"
            if api_err
            else "No SauceNAO results found (or rate limit reached)."
        )
        return await status_msg.edit_text(err_text)

    user_id = extract_user_id(message)
    cache_key = rand_key()
    SAUCE_CACHE[cache_key] = payload
    await cache_set(f"sauce:{cache_key}", payload)

    caption, thumb, markup = _format_sauce_result(payload, 0, cache_key, user_id)
    with suppress(RPCError):
        await status_msg.delete()

    if thumb:
        try:
            await message.reply_photo(thumb, caption=caption, reply_markup=markup)
            return
        except (WebpageMediaEmpty, WebpageCurlFailed):
            pass
    await message.reply_text(
        caption,
        reply_markup=markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@anibot.on_callback_query(filters.regex(pattern=r"^sauce_(.*)"))
@check_user
async def sauce_cb(client: Client, cq: CallbackQuery):
    """Paginate through cached SauceNAO matches."""
    parts = (cq.data or "").split("_")
    if len(parts) < 4:
        return await cq.answer("Invalid callback data.", show_alert=True)

    _, idx_str, cache_key, user_str = parts[0], parts[1], parts[2], parts[-1]
    payload = SAUCE_CACHE.get(cache_key)
    if not payload:
        payload = await cache_get(f"sauce:{cache_key}")
        if payload:
            SAUCE_CACHE[cache_key] = payload
    if not payload:
        return await cq.answer("Query expired, please search again.", show_alert=True)

    results = payload.get("results") or []
    try:
        index = int(idx_str)
        user_id = int(user_str)
    except ValueError:
        return await cq.answer("Invalid pagination state.", show_alert=True)

    if not (0 <= index < len(results)):
        return await cq.answer("No more results available.", show_alert=True)

    caption, thumb, markup = _format_sauce_result(payload, index, cache_key, user_id)
    with suppress(MessageNotModified):
        if cq.message and cq.message.photo:
            if thumb:
                try:
                    await cq.edit_message_media(
                        InputMediaPhoto(thumb, caption=caption),
                        reply_markup=markup,
                    )
                except (WebpageMediaEmpty, WebpageCurlFailed):
                    await cq.edit_message_caption(caption, reply_markup=markup)
            else:
                await cq.edit_message_caption(caption, reply_markup=markup)
        else:
            await cq.edit_message_text(
                caption,
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
    await cq.answer()
