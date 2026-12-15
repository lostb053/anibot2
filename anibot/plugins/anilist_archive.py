"""Seasonal anime archive command (/archive) and season/year/page callbacks."""

import re

from pyrogram import Client
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..utils import rich
from ..utils.data_parser import get_archive
from ..utils.helper import (
    callback_chat_id,
    callback_text,
    chat_id_of,
    extract_user_id,
    get_current_season,
    is_int_text,
    is_sfw_chat,
    on_button,
    on_command,
)
from ..utils.tg import last_page_of, page_nav_row, tab_button
from .anilist_common import _SEASONS

_ARCHIVE_MAX_PAGE = 5

_ARCHIVE_LINE_RE = re.compile(
    r"^(?P<num>\d+)\. \[(?P<title>.+)\]\((?P<url>\S+)\) — `(?P<fmt>.+?)` \| `(?P<eps>.+?) eps` \| ⭐ `(?P<score>.+?)`$"
)


def _archive_buttons(
    season_name: str, year: int, page: int, page_info: dict | None, user_id: int
) -> InlineKeyboardMarkup:
    has_next = bool((page_info or {}).get("hasNextPage")) and page < _ARCHIVE_MAX_PAGE
    last_page = min(last_page_of(page_info) or _ARCHIVE_MAX_PAGE, _ARCHIVE_MAX_PAGE)
    pages_row = page_nav_row(
        page,
        has_next,
        f"arch_{season_name}_{year}_{page - 1}_{user_id}",
        f"arch_{season_name}_{year}_{page + 1}_{user_id}",
        f"arch_{season_name}_{year}_1_{user_id}",
        f"arch_{season_name}_{year}_{last_page}_{user_id}",
    )
    seasons_row = [
        tab_button(item.title(), item == season_name, f"arch_{item}_{year}_1_{user_id}")
        for item in _SEASONS
    ]
    years_row = [
        InlineKeyboardButton(
            f"« {year - 1}",
            callback_data=f"arch_{season_name}_{year - 1}_1_{user_id}",
        ),
        InlineKeyboardButton(
            f"{year + 1} »",
            callback_data=f"arch_{season_name}_{year + 1}_1_{user_id}",
        ),
    ]
    rows: list[list[InlineKeyboardButton]] = []
    if pages_row:
        rows.append(pages_row)
    rows.append(seasons_row)
    rows.append(years_row)
    return InlineKeyboardMarkup(rows)


def _archive_rich_html(archive_text: str) -> str | None:
    """The archive page as a table: #, Title, Format, Eps, Score (None if a line won't parse)."""
    lines = [line for line in archive_text.split("\n") if line.strip()]
    header = re.fullmatch(r"\*\*(?P<title>.+?)\*\* \((?P<info>.+)\)", lines[0].strip()) if lines else None
    if not header:
        return None
    rows = []
    for line in lines[1:]:
        match = _ARCHIVE_LINE_RE.match(line.strip())
        if not match:
            return None
        rows.append(
            (
                rich.esc(match["num"]),
                rich.link(match["url"], rich.esc(match["title"])),
                rich.esc(match["fmt"]),
                rich.esc(match["eps"]),
                rich.esc(match["score"]),
            )
        )
    return rich.join(
        rich.heading("🗂 " + rich.esc(header["title"]), 3),
        rich.table(
            rows,
            header=("#", "Title", "Format", "Eps", "Score"),
            align=("right", None, "center", "right", "right"),
        ),
        rich.footer(rich.esc(header["info"])),
    )


async def _send_archive(target: Message | CallbackQuery, archive_text: str, buttons) -> None:
    """Show an archive page as a rich table, or as the plain list if that isn't possible."""
    archive_html = _archive_rich_html(archive_text) or ""
    if isinstance(target, CallbackQuery):
        await rich.edit_rich(target, archive_html, archive_text, reply_markup=buttons, disable_preview=True)
    else:
        await rich.reply_rich(target, archive_html, archive_text, reply_markup=buttons, disable_preview=True)


@on_command("archive")
async def archive_cmd(_client: Client, message: Message):
    """Browse seasonal anime archive by season and year."""
    chat_id = chat_id_of(message)
    user_id = extract_user_id(message)
    tokens = (message.text or message.caption or "").split()[1:]
    season_arg, year_arg = get_current_season()
    for token in tokens:
        upper_token = token.upper()
        if upper_token in _SEASONS:
            season_arg = upper_token
        elif is_int_text(token) and 1940 <= int(token) <= 2100:
            year_arg = int(token)

    is_sfw = await is_sfw_chat(chat_id)
    archive_text, page_info = await get_archive(
        season_arg, year_arg, page=1, sfw=is_sfw
    )
    if not archive_text:
        await message.reply_text(
            f"No anime found for {season_arg.title()} {year_arg}."
        )
        return
    buttons = _archive_buttons(
        season_arg,
        year_arg,
        1,
        page_info,
        user_id,
    )
    await _send_archive(message, archive_text, buttons)


@on_button(r"^arch_(.*)")
async def archive_cb(_client: Client, cq: CallbackQuery):
    """Paginate or switch seasons within `/archive` results."""
    _, season_name, year_str, page_str, user_str = callback_text(cq).split("_")
    chat_id = callback_chat_id(cq)
    year_val = int(year_str)
    page_val = int(page_str)
    is_sfw = await is_sfw_chat(chat_id)

    archive_text, page_info = await get_archive(
        season_name, year_val, page=page_val, sfw=is_sfw
    )
    if not archive_text:
        await cq.answer("No results for that season/page.", show_alert=True)
        return
    buttons = _archive_buttons(
        season_name,
        year_val,
        page_val,
        page_info,
        int(user_str),
    )
    await _send_archive(cq, archive_text, buttons)
    await cq.answer()
