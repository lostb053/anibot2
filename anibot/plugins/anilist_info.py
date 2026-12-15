"""AniList card-extra callbacks: Description, Related Series, Characters, and Featured-In."""

import re
from typing import Any

from pyrogram import Client
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from ..utils import rich
from ..utils.data_parser import get_additional_info, get_featured_in_lists
from ..utils.helper import callback_text, is_sfw_chat, on_button
from ..utils.tg import page_nav_row
from .anilist_common import (
    _MORE_INFO,
    _bot_username,
    _edit_media_safe,
    _ensure_cached_query,
)

_INFO_HEADINGS = {"desc": "Description", "ls": "Series List", "char": "Characters List"}
_INFO_EMPTY_NOTICES = {
    "desc": "No description available!!!",
    "ls": "No related series available!!!",
    "char": "No characters available!!!",
}


def _parse_info_callback(data: str) -> dict[str, Any]:
    """Split desc_/ls_/char_ callback data (built by helper.get_btns) into named fields.

    Layouts ("[...]" only when the card was opened from a paginated search list):
        desc_<id>_<ANI|CHAR>[_<query>_<page>]_<auth>_<user>
        ls_<id>_ANI[_<query>_<page>]_<auth>_<user>
        char_<id>_ANI[_<query>_<page>]_<auth>_<charPage>_<user>
    Query keys are hex, so "_" never appears inside a field.
    """
    parts = data.split("_")
    action, media_id, category = parts[0], parts[1], parts[2]
    middle = parts[3:-1]
    char_page = int(middle.pop()) if action == "char" else 0
    list_query: str | None
    list_page: str | None
    if len(middle) == 3:
        list_query, list_page, auth_flag = middle
    else:
        list_query = list_page = None
        auth_flag = middle[0]
    return {
        "action": action,
        "media_id": media_id,
        "category": category,
        "list_query": list_query,
        "list_page": list_page,
        "auth_flag": auth_flag,
        "char_page": char_page,
        "user_id": parts[-1],
    }


def _info_request_error(cq: CallbackQuery, action: str, category: str) -> str | None:
    """Return an alert for an extra-info request this handler can't serve, else None."""
    if category == "ANI":
        if cq.message is None or cq.message.chat is None:
            return "Open these details from the original anime message."
        return None
    if category == "CHAR" and action == "desc":
        return None
    return "Invalid detail request."


def _trim_outside_spoiler(text: str, limit: int) -> str:
    """`text[:limit]`, cut before a `||spoiler||` the limit would split open."""
    cut = text[:limit]
    if cut.count("||") % 2:
        cut = cut[: cut.rfind("||")]
    return cut


def _fit_info_text(
    result_text: str, category: str, media_id: str, action: str, *, rich_card: bool = False
) -> tuple[str, list[list[InlineKeyboardButton]]]:
    """Hide spoilers and trim to caption size, adding the matching "open in PM" button.

    A rich card has room for the whole text and tap-to-reveal spoilers, so it only
    trims past 3500 characters.
    """
    buttons: list[list[InlineKeyboardButton]] = []
    if rich_card:
        result_text = re.sub(r"~!(.*?)!~", r"||\1||", result_text, flags=re.DOTALL)
        if len(result_text) > 3500:
            result_text = _trim_outside_spoiler(result_text, 3400) + "..."
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=_MORE_INFO,
                        url=f"https://t.me/{_bot_username()}/?start=des_{category}_{media_id}_{action}",
                    )
                ]
            )
        return result_text, buttons
    has_spoiler = False
    bot_username = _bot_username()
    if "~!" in result_text and "!~" in result_text:
        # AniList marks spoilers as ~!text!~; hide them here and offer the full text in PM.
        result_text = re.sub(r"~!.*?!~", "[Spoiler]", result_text, flags=re.DOTALL)
        has_spoiler = True
        buttons.append(
            [
                InlineKeyboardButton(
                    text="View spoiler",
                    url=f"https://t.me/{bot_username}/?start=des_{category}_{media_id}_desc",
                )
            ]
        )
    # Media captions are capped at 1024 characters; 940 leaves room for heading, footer and hint.
    if len(result_text) > 1000:
        result_text = result_text[:940] + "..."
        if not has_spoiler:
            result_text += "\n\nFor more info click below given button"
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=_MORE_INFO,
                        url=f"https://t.me/{bot_username}/?start=des_{category}_{media_id}_{action}",
                    )
                ]
            )
    return result_text, buttons


def _char_page_nav(
    page_info: dict, cb: dict[str, Any], list_context: str
) -> tuple[list[InlineKeyboardButton], str]:
    """Build Prev/Next buttons for the cast list and its "Total Characters" footer."""
    char_page, last_page = cb["char_page"], int(page_info.get("lastPage") or 1)
    pages_row: list[InlineKeyboardButton] = []
    if last_page > 1:
        page_cb_prefix = (
            f"{cb['action']}_{cb['media_id']}_{cb['category']}{list_context}_{cb['auth_flag']}"
        )
        pages_row = page_nav_row(
            char_page,
            char_page < last_page,
            f"{page_cb_prefix}_{char_page - 1}_{cb['user_id']}",
            f"{page_cb_prefix}_{char_page + 1}_{cb['user_id']}",
            f"{page_cb_prefix}_1_{cb['user_id']}",
            f"{page_cb_prefix}_{last_page}_{cb['user_id']}",
        )
    return pages_row, f"\n\nTotal Characters: {page_info['total']}"


def _info_back_callback(cb: dict[str, Any], list_context: str) -> str:
    """Back returns to the media card, or to the search list it was opened from."""
    if cb["list_query"] is None:
        return f"btn_{cb['media_id']}_{cb['auth_flag']}_{cb['user_id']}"
    list_media = "ANIME" if cb["category"] == "ANI" else "CHARACTER"
    return f"page_{list_media}{list_context}_{cb['auth_flag']}_{cb['user_id']}"


@on_button(r"^(desc|ls|char)_(.*)")
async def additional_info_btn(_client: Client, cq: CallbackQuery):
    """Display Description, Related Series list, or paginated Characters list."""
    cb = _parse_info_callback(callback_text(cq))
    action, media_id, category = cb["action"], cb["media_id"], cb["category"]
    error = _info_request_error(cq, action, category)
    if error:
        await cq.answer(error, show_alert=True)
        return
    # Re-appended to every Prev/Next/Back button so the search list survives the round trip.
    list_context = (
        f"_{cb['list_query']}_{cb['list_page']}" if cb["list_query"] is not None else ""
    )
    if cb["list_query"] is not None:
        await _ensure_cached_query("ANIME" if category == "ANI" else "CHARACTER", cb["list_query"])

    sfw = category == "ANI" and await is_sfw_chat(cq.message.chat.id)
    info_data = await get_additional_info(media_id, category, action, page=cb["char_page"], sfw=sfw)
    if info_data is None:
        await cq.answer("These details are unavailable with the group's 18+ filter on.", show_alert=True)
        return
    photo_url, result_text = info_data[0], info_data[1]
    if not result_text:
        await cq.answer(_INFO_EMPTY_NOTICES.get(action, _INFO_EMPTY_NOTICES["char"]), show_alert=True)
        return

    result_text, buttons = _fit_info_text(
        result_text, category, media_id, action, rich_card=rich.is_rich(cq.message)
    )
    footer = ""
    if action == "char":
        nav_row, footer = _char_page_nav(info_data[2], cb, list_context)
        if nav_row:
            buttons.append(nav_row)

    caption = f"<b>{_INFO_HEADINGS.get(action, _INFO_HEADINGS['char'])}</b>:\n\n{result_text}{footer}"
    buttons.append([InlineKeyboardButton(text="Back", callback_data=_info_back_callback(cb, list_context))])
    await _edit_media_safe(
        cq, photo_url, caption, reply_markup=InlineKeyboardMarkup(buttons), with_extras=False
    )
    await cq.answer()


@on_button(r"^lsc_(.*)")
async def featured_in_btn(_client: Client, cq: CallbackQuery):
    """Show Anime (or Manga fallback) appearances for a Character."""
    _, media_id, query_key, page_num, auth_str, user_id = callback_text(cq).split("_")
    await _ensure_cached_query("CHARACTER", query_key)

    result = await get_featured_in_lists(int(media_id), "ANI")
    can_switch_to_manga = True
    if result[0] is False:
        result = await get_featured_in_lists(int(media_id), "MAN")
        can_switch_to_manga = False
        if result[0] is False:
            await cq.answer("No Data Available!!!", show_alert=True)
            return

    (caption, total), photo_url = result
    active_mode = "lsca" if can_switch_to_manga else "lscm"
    buttons: list[list[InlineKeyboardButton]] = []
    if total > 15:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="Next",
                    callback_data=(
                        f"{active_mode}_{media_id}_1_{query_key}_{page_num}_{auth_str}_{user_id}"
                    ),
                )
            ]
        )
    if can_switch_to_manga:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="Manga",
                    callback_data=(
                        f"lscm_{media_id}_0_{query_key}_{page_num}_{auth_str}_{user_id}"
                    ),
                )
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton(
                text="Back",
                callback_data=f"page_CHARACTER_{query_key}_{page_num}_{auth_str}_{user_id}",
            )
        ]
    )
    await _edit_media_safe(
        cq, photo_url, caption, reply_markup=InlineKeyboardMarkup(buttons), with_extras=False
    )
    await cq.answer()


def _featured_in_buttons(
    mode: str, media_id: str, req_page: int, total: int, tail: str
) -> list[list[InlineKeyboardButton]]:
    """Back/Next (15 titles a page), the Anime/Manga switch, and Back to the character.

    `tail` is `<query key>_<page>_<auth>_<user>` of the character search.
    """
    buttons: list[list[InlineKeyboardButton]] = []
    total_pages = -(-total // 15)
    nav_buttons: list[InlineKeyboardButton] = []
    if total > 15 and req_page > 0:
        nav_buttons.append(InlineKeyboardButton(text="Back", callback_data=f"{mode}_{media_id}_{req_page - 1}_{tail}"))
    if total > 15 and req_page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton(text="Next", callback_data=f"{mode}_{media_id}_{req_page + 1}_{tail}"))
    if nav_buttons:
        buttons.append(nav_buttons)

    switch_mode, switch_label = ("lsca", "Anime") if mode == "lscm" else ("lscm", "Manga")
    buttons.append(
        [InlineKeyboardButton(text=switch_label, callback_data=f"{switch_mode}_{media_id}_0_{tail}")]
    )
    buttons.append([InlineKeyboardButton(text="Back", callback_data=f"page_CHARACTER_{tail}")])
    return buttons


@on_button(r"^lsc(a|m)_(.*)")
async def featured_in_switch_btn(
    _client: Client, cq: CallbackQuery
):
    """Paginate or switch between Anime and Manga appearances for a Character."""
    mode, media_id, req_page_str, query_key, page_num, auth_str, user_id = (
        callback_text(cq).split("_")
    )
    await _ensure_cached_query("CHARACTER", query_key)
    req_page = int(req_page_str)

    result = await get_featured_in_lists(
        int(media_id), "MAN" if mode == "lscm" else "ANI", page=req_page
    )
    if result[0] is False:
        await cq.answer("No Data Available!!!", show_alert=True)
        return

    (caption, total), photo_url = result
    tail = f"{query_key}_{page_num}_{auth_str}_{user_id}"
    buttons = _featured_in_buttons(mode, media_id, req_page, total, tail)
    await _edit_media_safe(
        cq, photo_url, caption, reply_markup=InlineKeyboardMarkup(buttons), with_extras=False
    )
    await cq.answer()
