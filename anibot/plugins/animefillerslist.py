"""Anime filler list lookup plugin."""


import aiohttp
from pyrogram import Client
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..utils import rich
from ..utils.data_parser import parse_filler, search_filler
from ..utils.helper import (
    BoundedDict,
    cache_get,
    cache_set,
    callback_text,
    extract_user_id,
    on_button,
    on_command,
    rand_key,
    truncate_text,
)

FILLERS: BoundedDict = BoundedDict(maxsize=300)
_MAX_FILLER_BUTTONS = 45


def _format_filler_text(title: str, result: dict | None) -> str:
    """Format canon and filler episode ranges within Telegram's 4096-character limit."""
    data = result or {}
    manga_canon = data.get("total_ep") or "None"
    mixed_canon = data.get("mixed_ep") or "None"
    fillers = data.get("filler_ep") or "None"

    lines = [
        f"**Fillers for anime** `{title}`",
        f"\n**Manga Canon episodes:**\n{manga_canon}",
        f"\n**Mixed/Canon fillers:**\n{mixed_canon}",
        f"\n**Fillers:**\n{fillers}",
    ]
    if data.get("ac_ep") is not None:
        lines.append(f"\n**Anime Canon episodes:**\n{data.get('ac_ep') or 'None'}")

    return truncate_text("\n".join(lines))


def _filler_rich_html(title: str, result: dict | None) -> str:
    """Heading plus an Episodes table: canon first, fillers last, so skippers read top-down."""
    data = result or {}
    rows = [
        ("📗 Manga canon", data.get("total_ep")),
        ("📘 Mixed canon/filler", data.get("mixed_ep")),
    ]
    if data.get("ac_ep") is not None:
        rows.append(("📙 Anime canon", data.get("ac_ep")))
    rows.append(("🚫 Filler", data.get("filler_ep")))
    return rich.join(
        rich.heading(f"Fillers · {rich.esc(title)}", 3),
        rich.table(
            [(f"<b>{label}</b>", rich.esc(eps) if eps else "<i>None</i>") for label, eps in rows],
            header=("Type", "Episodes"),
        ),
        rich.footer("Source: animefillerlist.com"),
    )


@on_command("fillers")
async def fillers_cmd(_client: Client, message: Message):
    """Search anime filler episodes from animefillerlist.com."""
    user_id = extract_user_id(message)
    args = (message.text or message.caption or "").split(None, 1)
    if len(args) < 2 or not args[1].strip():
        return await message.reply_text(
            "Give some anime name to search fillers for\n"
            "example: /fillers Detective Conan"
        )

    query = args[1].strip()
    try:
        matches = await search_filler(query)
    except (TimeoutError, aiohttp.ClientError):
        return await message.reply_text(
            "Could not reach filler list service right now. Try again later."
        )

    if not matches:
        return await message.reply_text("No fillers found for the given anime...")

    entries = [[slug, title] for title, slug in list(matches.items())[:_MAX_FILLER_BUTTONS]]
    if len(entries) == 1:
        slug, title = entries[0]
        try:
            result = await parse_filler(slug)
        except (TimeoutError, aiohttp.ClientError):
            return await message.reply_text(
                "Could not fetch filler details right now. Try again later."
            )
        return await rich.reply_rich(
            message, _filler_rich_html(title, result), _format_filler_text(title, result)
        )

    cache_key = rand_key()
    FILLERS[cache_key] = entries
    await cache_set(f"fillers:{cache_key}", entries)

    buttons = [
        [
            InlineKeyboardButton(
                title,
                callback_data=f"fill_{cache_key}_{idx}_{user_id}",
            )
        ]
        for idx, (_, title) in enumerate(entries)
    ]
    await message.reply_text(
        "Pick anime you want to see fillers list for:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


@on_button(r"^fill_(.*)")
async def filler_btn(_client: Client, cq: CallbackQuery):
    """Display filler breakdown for a selected anime from the search list."""
    parts = callback_text(cq).split("_")
    if len(parts) < 3:
        return await cq.answer("Invalid callback data.", show_alert=True)

    cache_key = parts[1]
    cached_value = FILLERS.get(cache_key)
    if not cached_value:
        cached_value = await cache_get(f"fillers:{cache_key}")
        if cached_value:
            FILLERS[cache_key] = cached_value
    if not cached_value:
        return await cq.answer("Query expired, please search again.", show_alert=True)

    # Support both indexed list format `fill_<key>_<idx>_<user>` and legacy `fill_<key>_<user>`
    if len(parts) >= 4 and isinstance(cached_value, list) and cached_value and isinstance(cached_value[0], list):
        try:
            idx = int(parts[2])
            slug, title = cached_value[idx]
        except (ValueError, IndexError):
            return await cq.answer("Invalid selection.", show_alert=True)
    elif isinstance(cached_value, list) and len(cached_value) == 2 and isinstance(cached_value[0], str):
        slug, title = cached_value[0], cached_value[1]
    else:
        return await cq.answer("Query expired, please search again.", show_alert=True)

    try:
        result = await parse_filler(slug)
    except (TimeoutError, aiohttp.ClientError):
        return await cq.answer(
            "Could not fetch filler details right now.", show_alert=True
        )

    await rich.edit_rich(cq, _filler_rich_html(title, result), _format_filler_text(title, result))
    await cq.answer()
