"""Standalone AniList feature plugins: /archive, /staff, and group /settings."""

import re

from pyrogram import Client, filters
from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from .. import OWNER, anibot
from ..utils import rich
from ..utils.data_parser import get_archive, get_staff
from ..utils.data_parser.catalog import MAX_LIST_PAGE
from ..utils.helper import (
    NOT_PRIVATE,
    NSFW_UNSPOILED_GROUPS,
    callback_chat_id,
    callback_text,
    chat_id_of,
    extract_user_id,
    get_current_season,
    is_int_text,
    is_sfw_chat,
    on_button,
    on_command,
    remember_sfw_state,
    remember_spoiler_state,
    resolve_users,
    spoiler_nsfw_chat,
)
from ..utils.tg import (
    edit_caption_safe,
    edit_text_safe,
    last_page_cb,
    last_page_of,
    page_nav_row,
    tab_button,
)
from .anilist_common import (
    _ADMIN_STATUSES,
    _HEADLINES_RICH,
    _MORE_INFO,
    _SEASONS,
    _SETTINGS_RICH,
    _SETTINGS_TOGGLE_COLLECTIONS,
    _build_settings_keyboard,
    _edit_media_safe,
    _ensure_cached_query,
    _is_user_authorized,
    _mark_group_on,
    _reply_photo_safe,
    _require_callback_admin,
    _resolve_auth_user,
    _show_settings_page,
    _store_query,
    _switch_button,
    headlines_text,
    setting_text,
)
from .livechartme import CRUNCHY_GROUPS, HEADLINES_GROUPS, MAL_HEADLINES_GROUPS

# ---------------------------------------------------------------------------
# Seasonal archive (/archive)
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Staff & voice actor lookup (/staff)
# ---------------------------------------------------------------------------

# Which staff_data text each /staff tab shows (any other tab shows the info caption).
_STAFF_VIEW_TEXT = {"media": "media_text", "char": "char_text"}


def _staff_buttons(
    query_key: str,
    active_view: str,
    page: int,
    page_info: dict | None,
    site_url: str | None,
    user_id: int,
    fav: tuple[int, bool] | None = None,
) -> InlineKeyboardMarkup:
    """Tabs, links, then pages for a /staff card; `fav` is (staff id, is favourite) when linked."""
    tab_specs = (
        ("info", "Info"),
        ("media", "Media"),
        ("char", "Characters"),
    )
    tabs_row = [
        tab_button(label, view_key == active_view, f"stf_{view_key}_{query_key}_{page}_{user_id}")
        for view_key, label in tab_specs
    ]
    rows = [tabs_row]
    links_row: list[InlineKeyboardButton] = []
    if fav is not None:
        staff_id, is_fav = fav
        links_row.append(
            InlineKeyboardButton(
                "Remove from Favs" if is_fav else "Add to Favs",
                callback_data=f"fav_STAFF_{staff_id}_{query_key}_{page}_{user_id}",
            )
        )
    if site_url:
        links_row.append(InlineKeyboardButton(_MORE_INFO, url=site_url))
    if links_row:
        rows.append(links_row)
    pages_row = page_nav_row(
        page,
        bool((page_info or {}).get("hasNextPage")) and page < MAX_LIST_PAGE,
        f"stf_info_{query_key}_{page - 1}_{user_id}",
        f"stf_info_{query_key}_{page + 1}_{user_id}",
        f"stf_info_{query_key}_1_{user_id}",
        last_page_cb(page_info, lambda n: f"stf_info_{query_key}_{n}_{user_id}", MAX_LIST_PAGE),
    )
    if pages_row:
        rows.append(pages_row)
    return InlineKeyboardMarkup(rows)


async def _staff_lookup(search_query: str, page: int, display_user_id: int):
    """Fetch a /staff page as the requester (when linked) and build its buttons."""
    auth_user_id = await _resolve_auth_user(display_user_id)
    is_authorized = await _is_user_authorized(auth_user_id)
    staff_data = await get_staff(
        search_query, page=page, auth=is_authorized, user=auth_user_id
    )
    if staff_data is None and is_authorized:
        # A revoked or expired token fails the whole request; staff info is public.
        return await get_staff(search_query, page=page), False
    return staff_data, is_authorized


@on_command("staff")
async def staff_cmd(_client: Client, message: Message):
    """Lookup anime/manga staff and voice actors via AniList."""
    user_id, _ = await resolve_users(message)
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await message.reply_text(
            "Please provide a staff/VA name or AniList ID.\n"
            "Example: `/staff Kenjiro Tsuda`"
        )
        return

    search_query = parts[1].strip()
    staff_data, is_authorized = await _staff_lookup(search_query, 1, user_id)
    if not staff_data:
        await message.reply_text("No staff member found for that query.")
        return

    query_key = await _store_query("STAFF", search_query)
    buttons = _staff_buttons(
        query_key,
        "info",
        1,
        staff_data.get("page_info"),
        staff_data.get("siteUrl"),
        user_id,
        fav=(staff_data["id"], staff_data["is_fav"]) if is_authorized else None,
    )
    if staff_data.get("image") or rich.RICH_ENABLED:
        await _reply_photo_safe(
            message, staff_data.get("image"), staff_data["caption"][:4096], reply_markup=buttons
        )
    else:
        await message.reply_text(
            staff_data["caption"][:4096],
            reply_markup=buttons,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


@on_button(r"^stf_(.*)")
async def staff_cb(_client: Client, cq: CallbackQuery):
    """Switch tabs (Info / Media / Characters) or paginate `/staff` results."""
    _, view_name, query_key, page_str, user_str = callback_text(cq).split("_")
    if await _show_staff_view(cq, query_key, view_name, int(page_str), int(user_str)):
        await cq.answer()


async def _draw_staff_view(
    cq: CallbackQuery, image: str | None, view_text: str, buttons, parse_mode: ParseMode | None
) -> None:
    """Edit a /staff message: rich card, photo (caption-only when there is no image) or text."""
    if rich.is_rich(cq.message):
        await _edit_media_safe(cq, image, view_text[:4096], reply_markup=buttons, parse_mode=parse_mode)
    elif cq.message and cq.message.photo:
        if image:
            await _edit_media_safe(cq, image, view_text[:1024], reply_markup=buttons, parse_mode=parse_mode)
        else:
            await edit_caption_safe(cq, view_text[:1024], reply_markup=buttons)
    else:
        await edit_text_safe(
            cq,
            view_text[:4096],
            reply_markup=buttons,
            disable_web_page_preview=True,
            parse_mode=parse_mode,
        )


async def _show_staff_view(
    cq: CallbackQuery, query_key: str, view_name: str, page_val: int, user_id: int
) -> bool:
    """Redraw a /staff message on one tab and page; False after answering an error."""
    search_query = await _ensure_cached_query("STAFF", query_key)
    if not search_query:
        await cq.answer("Query expired, please search again.", show_alert=True)
        return False

    staff_data, is_authorized = await _staff_lookup(search_query, page_val, user_id)
    if not staff_data:
        await cq.answer("No data found.", show_alert=True)
        return False

    view_text = staff_data[_STAFF_VIEW_TEXT.get(view_name, "caption")]
    buttons = _staff_buttons(
        query_key,
        view_name,
        page_val,
        staff_data.get("page_info"),
        staff_data.get("siteUrl"),
        user_id,
        fav=(staff_data["id"], staff_data["is_fav"]) if is_authorized else None,
    )
    view_parse_mode = ParseMode.HTML if view_name in _STAFF_VIEW_TEXT else None
    await _draw_staff_view(cq, staff_data.get("image"), view_text, buttons, view_parse_mode)
    return True


# ---------------------------------------------------------------------------
# Group /settings menu and admin toggle callbacks
# ---------------------------------------------------------------------------

# Headlines menu rows: callback action, button label, and the collection whose
# {_id: chat_id} entry means the feed is on for that group.
_HEADLINE_FEEDS = (
    ("lchd", "LiveChart", HEADLINES_GROUPS),
    ("malhd", "MyAnimeList", MAL_HEADLINES_GROUPS),
    ("cr", "Crunchyroll", CRUNCHY_GROUPS),
)


@on_command("settings", only=NOT_PRIVATE)
async def settings_cmd(_client: Client, message: Message):
    """Open group settings menu for admins, owners, and connected channels."""
    chat_id = chat_id_of(message)
    user_id = extract_user_id(message)
    chat_type = message.chat.type

    has_permission = (
        user_id in OWNER
        or chat_type == ChatType.CHANNEL
        or user_id == chat_id
    )
    if not has_permission:
        try:
            member_status = (await anibot.get_chat_member(chat_id, user_id)).status
        except FloodWait:
            raise
        except RPCError:  # not a member, or the bot can no longer see the group
            member_status = None
        has_permission = member_status in _ADMIN_STATUSES

    if not has_permission:
        return

    keyboard = await _build_settings_keyboard(chat_id)
    await _show_settings_page(message, _SETTINGS_RICH, setting_text, keyboard)


# The group settings buttons (settogl_, headlines_) end in the *group* ID, not
# a user ID, so `check_user` would reject them; each one checks for a group admin via
# `_require_callback_admin` instead. That is why they skip `on_button`.
@anibot.on_callback_query(filters.regex(pattern=r"^settogl_(.*)"))
async def nsfw_toggle_btn(client: Client, cq: CallbackQuery):
    """Toggle group NSFW filter or airing alerts (`cr` kept for old Crunchyroll buttons)."""
    parts = callback_text(cq).split("_")
    action = parts[1]
    chat_id = int(parts[2])
    if not await _require_callback_admin(client, cq, chat_id):
        return

    toggle_target = _SETTINGS_TOGGLE_COLLECTIONS.get(action)
    if toggle_target is not None:
        collection, key_field = toggle_target
        filter_doc = {key_field: chat_id}
        now_enabled = not await collection.find_one(filter_doc)
        if now_enabled:
            await _mark_group_on(collection, chat_id)
        else:
            await collection.find_one_and_delete(filter_doc)
        if action == "sfw":
            remember_sfw_state(chat_id, now_enabled)
    elif action == "spoil" and not await is_sfw_chat(chat_id):
        # Spoilers are on by default: an NSFW_UNSPOILED_GROUPS entry turns them off.
        now_spoiling = not await spoiler_nsfw_chat(chat_id)
        if now_spoiling:
            await NSFW_UNSPOILED_GROUPS.find_one_and_delete({"_id": chat_id})
        else:
            await _mark_group_on(NSFW_UNSPOILED_GROUPS, chat_id)
        remember_spoiler_state(chat_id, now_spoiling)

    keyboard = await _build_settings_keyboard(chat_id)
    await cq.answer()
    await _show_settings_page(cq, _SETTINGS_RICH, setting_text, keyboard)


@anibot.on_callback_query(filters.regex(pattern=r"^headlines_(.*)"))
async def headlines_btn(client: Client, cq: CallbackQuery):
    """Toggle the LiveChart, MyAnimeList and Crunchyroll news feeds for a group."""
    _, action, chat_id_str = callback_text(cq).split("_")
    chat_id = int(chat_id_str)
    if not await _require_callback_admin(client, cq, chat_id):
        return

    rows: list[list[InlineKeyboardButton]] = []
    for feed_action, label, collection in _HEADLINE_FEEDS:
        enabled = bool(await collection.find_one({"_id": chat_id}))
        if action == feed_action:
            if enabled:
                await collection.find_one_and_delete({"_id": chat_id})
            else:
                await _mark_group_on(collection, chat_id)
            enabled = not enabled
        rows.append([_switch_button(label, enabled, f"headlines_{feed_action}_{chat_id}")])
    rows.append([InlineKeyboardButton(text="Back", callback_data=f"settogl_call_{chat_id}")])
    await _show_settings_page(cq, _HEADLINES_RICH, headlines_text, InlineKeyboardMarkup(rows))
    await cq.answer()
