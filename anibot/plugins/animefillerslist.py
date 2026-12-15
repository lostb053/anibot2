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


def _query_arg(message: Message) -> str:
    """The text after the command, stripped ("" when there is none)."""
    args = (message.text or message.caption or "").split(None, 1)
    return args[1].strip() if len(args) == 2 else ""


async def _reply_single_filler(message: Message, slug: str, title: str):
    """Answer a search with exactly one match with its filler breakdown."""
    try:
        result = await parse_filler(slug)
    except (TimeoutError, aiohttp.ClientError):
        return await message.reply_text(
            "Could not fetch filler details right now. Try again later."
        )
    return await rich.reply_rich(
        message, _filler_rich_html(title, result), _format_filler_text(title, result)
    )


@on_command("fillers")
async def fillers_cmd(_client: Client, message: Message):
    """Search anime filler episodes from animefillerlist.com."""
    user_id = extract_user_id(message)
    query = _query_arg(message)
    if not query:
        return await message.reply_text(
            "Give some anime name to search fillers for\n"
            "example: /fillers Detective Conan"
        )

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
        return await _reply_single_filler(message, *entries[0])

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


_EXPIRED = "Query expired, please search again."


async def _cached_filler_entries(cache_key: str):
    """The search results stored under `cache_key`, from memory or the shared cache."""
    cached_value = FILLERS.get(cache_key)
    if not cached_value:
        cached_value = await cache_get(f"fillers:{cache_key}")
        if cached_value:
            FILLERS[cache_key] = cached_value
    return cached_value


def _is_indexed_entries(cached_value) -> bool:
    """True for the `[[slug, title], ...]` format of `fill_<key>_<idx>_<user>` buttons."""
    return isinstance(cached_value, list) and bool(cached_value) and isinstance(cached_value[0], list)


def _is_legacy_entry(cached_value) -> bool:
    """True for the `[slug, title]` format of legacy `fill_<key>_<user>` buttons."""
    return isinstance(cached_value, list) and len(cached_value) == 2 and isinstance(cached_value[0], str)


def _pick_filler_entry(parts: list[str], cached_value) -> tuple[tuple[str, str] | None, str]:
    """((slug, title), "") for the pressed button, or (None, alert text) when it can't be used."""
    if len(parts) >= 4 and _is_indexed_entries(cached_value):
        try:
            slug, title = cached_value[int(parts[2])]
        except (ValueError, IndexError):
            return None, "Invalid selection."
        return (slug, title), ""
    if _is_legacy_entry(cached_value):
        return (cached_value[0], cached_value[1]), ""
    return None, _EXPIRED


@on_button(r"^fill_(.*)")
async def filler_btn(_client: Client, cq: CallbackQuery):
    """Display filler breakdown for a selected anime from the search list."""
    parts = callback_text(cq).split("_")
    if len(parts) < 3:
        return await cq.answer("Invalid callback data.", show_alert=True)

    cached_value = await _cached_filler_entries(parts[1])
    if not cached_value:
        return await cq.answer(_EXPIRED, show_alert=True)

    entry, alert = _pick_filler_entry(parts, cached_value)
    if entry is None:
        return await cq.answer(alert, show_alert=True)
    slug, title = entry

    try:
        result = await parse_filler(slug)
    except (TimeoutError, aiohttp.ClientError):
        return await cq.answer(
            "Could not fetch filler details right now.", show_alert=True
        )

    await rich.edit_rich(cq, _filler_rich_html(title, result), _format_filler_text(title, result))
    await cq.answer()
