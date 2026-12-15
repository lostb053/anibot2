"""AniList /staff lookup command and tab/pagination callbacks."""

from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from ..utils import rich
from ..utils.data_parser import get_staff
from ..utils.data_parser.catalog import MAX_LIST_PAGE
from ..utils.helper import callback_text, on_button, on_command, resolve_users
from ..utils.tg import edit_caption_safe, edit_text_safe, last_page_cb, page_nav_row, tab_button
from .anilist_common import (
    _MORE_INFO,
    _edit_media_safe,
    _ensure_cached_query,
    _is_user_authorized,
    _reply_photo_safe,
    _resolve_auth_user,
    _store_query,
)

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
