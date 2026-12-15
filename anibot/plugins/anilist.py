# Base code taken from @DeletedUser420's Userge-Plugins repo
# Originally authored by Phyco-Ninja (https://github.com/Phyco-Ninja) (@PhycoNinja13b)

"""AniList media search commands, browse pagination, and card-extra callbacks.

Callback data is limited to 64 bytes, so buttons use short prefixes. Fields are
joined with "_", and the last field is always the ID of the user (or channel)
who may press the button (see `helper.check_user`). Companion modules hold
OAuth (`anilist_auth`), user profile/list/score/progress (`anilist_user`),
`/archive` / `/staff` / `/settings` (`anilist_extras`), shared helpers
(`anilist_common`), and inline mode (`anilist_inline`).

Search results that paginate store the query text in a cache (in RAM, backed by
MongoDB for 24 hours) and put only its short key in the callback. That is why many
handlers start with `_ensure_cached_query` and answer "Query Expired" once it is gone.
"""

import re
import secrets
from typing import Any

from pyrogram import Client
from pyrogram.enums import ButtonStyle, ChatType
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..utils import rich
from ..utils.buttons import get_btns
from ..utils.data_parser import (
    get_additional_info,
    get_all_genres,
    get_all_tags,
    get_anime,
    get_birthday_characters,
    get_featured_in_lists,
    get_studio_animes,
    get_studios,
    get_taxonomy_rich,
    get_top_animes,
)
from ..utils.helper import (
    callback_chat_id,
    callback_text,
    chat_id_of,
    extract_user_id,
    is_int_text,
    is_sfw_chat,
    matched_command,
    on_button,
    on_command,
    resolve_users,
)
from ..utils.tg import no_pic, normalize_markup, page_nav_row, reply_chunks, reply_temp
from .anilist_common import (
    _BROWSE_TABS,
    _MORE_INFO,
    _NSFW_MEDIA,
    _QUERY_EXPIRED,
    _bot_username,
    _browse_icon,
    _build_browse_buttons,
    _call_browse,
    _edit_media_safe,
    _ensure_cached_query,
    _extract_command_name,
    _extract_media_photo_and_caption,
    _handle_paginated_media_search,
    _hides_adult_result,
    _is_result_adult,
    _is_user_authorized,
    _iter_buttons,
    _reply_photo_safe,
    _resolve_auth_user,
    _search_fetcher,
    _store_query,
    _studio_rich,
)


@on_command("anime")
async def anime_cmd(_client: Client, message: Message):
    """Search single detailed Anime card by title or AniList ID."""
    chat_id = chat_id_of(message)
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await reply_temp(
            message,
            "Please give a query to search about\nexample: /anime Ao Haru Ride",
        )
        return

    search_query = parts[1].strip()
    display_user_id, auth_user_id = await resolve_users(message)
    is_authorized = await _is_user_authorized(auth_user_id)
    variables: dict[str, Any] = (
        {"id": int(search_query)}
        if is_int_text(search_query)
        else {"search": search_query}
    )
    result = await get_anime(
        variables,
        user=auth_user_id,
        auth=is_authorized,
    )
    if len(result) == 1:
        await reply_temp(message, result[0])
        return

    if await is_sfw_chat(chat_id) and _is_result_adult(result):
        await _reply_photo_safe(
            message, secrets.choice(no_pic), _NSFW_MEDIA
        )
        return

    photo_url, caption = result[0], result[1]
    buttons = get_btns("ANIME", result=result, user=display_user_id, auth=is_authorized)
    await _reply_photo_safe(
        message, photo_url, caption, reply_markup=buttons, track_cache=True
    )


@on_command("manga")
async def manga_cmd(_client: Client, message: Message):
    """Search paginated Manga info."""
    await _handle_paginated_media_search(
        message,
        media_type="MANGA",
        usage_text=(
            "Please give a query to search about\n"
            "example: /manga The teasing master Takagi san"
        ),
        sfw_caption=_NSFW_MEDIA,
    )


@on_command("character")
async def character_cmd(_client: Client, message: Message):
    """Search paginated Character info."""
    await _handle_paginated_media_search(
        message,
        media_type="CHARACTER",
        usage_text="Please give a query to search about\nexample: /character Nezuko",
    )


@on_command("anilist")
async def anilist_cmd(_client: Client, message: Message):
    """Search paginated Anime matches."""
    await _handle_paginated_media_search(
        message,
        media_type="ANIME",
        usage_text="Please give a query to search about\nexample: /anilist rezero",
        sfw_caption=_NSFW_MEDIA,
    )


@on_command("top")
async def top_tags_cmd(_client: Client, message: Message):
    """List top-rated anime overall or filtered by genre/tag."""
    chat_id = chat_id_of(message)
    parts = (message.text or message.caption or "").split(" ", 1)
    genre_or_tag = parts[1].strip() if len(parts) == 2 and parts[1].strip() else "None"
    user_id = extract_user_id(message)

    sfw_group = await is_sfw_chat(chat_id)
    result = await get_top_animes(genre_or_tag, page=1, user=user_id, sfw=sfw_group)
    if len(result) == 1:
        await reply_temp(message, result[0])
        return

    (reply_text, is_nsfw), buttons = result
    # Re-read (a cache hit) in case an admin turned the filter on during the query.
    if str(is_nsfw) == "True" and await is_sfw_chat(chat_id):
        await message.reply_text("No nsfw stuff allowed in this group!!!")
        return

    await rich.reply_rich(
        message,
        rich.listing_to_rich("🏆 " + reply_text),
        reply_text,
        reply_markup=normalize_markup(buttons),
        disable_preview=True,
    )


@on_command("studio")
async def studio_cmd(_client: Client, message: Message):
    """Search anime studios on AniList."""
    parts = (message.text or message.caption or "").split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await reply_temp(
            message,
            "Please give a query to search about!!!\nExample: /studio ufotable",
        )
        return

    search_query = parts[1].strip()
    display_user_id, auth_user_id = await resolve_users(message)
    is_authorized = await _is_user_authorized(auth_user_id)
    query_key = await _store_query("STUDIO", search_query)

    result = await get_studios(
        query_key, 1, user=auth_user_id, display_user=display_user_id, auth=is_authorized
    )
    if len(result) == 1:
        await reply_temp(message, "No results found!!!")
        return

    reply_text, buttons = result[0], result[1]
    await rich.reply_rich(
        message,
        await _studio_rich(reply_text),
        reply_text,
        reply_markup=normalize_markup(buttons),
        disable_preview=True,
    )


@on_command("airing")
async def airing_cmd(_client: Client, message: Message):
    """Check anime airing status and next episode countdown."""
    await _handle_paginated_media_search(
        message,
        media_type="AIRING",
        usage_text=(
            "Please give a query to search about\n"
            "example: /airing Fumetsu no Anata e"
        ),
        sfw_caption=_NSFW_MEDIA,
    )


@on_command("browse")
async def browse_cmd(_client: Client, message: Message):
    """Browse Trending, Popular, and Upcoming seasonal anime."""
    chat_id = chat_id_of(message)
    user_id = extract_user_id(message)
    reply_text = await _call_browse("trending", chat_id)
    await rich.reply_rich(
        message,
        rich.listing_to_rich(_browse_icon("trending") + reply_text),
        reply_text,
        reply_markup=_build_browse_buttons("trending", user_id),
        disable_preview=True,
    )


@on_command("birthdays")
async def birthdays_cmd(_client: Client, message: Message):
    """List the most-favourited characters whose birthday is today."""
    chat_id = chat_id_of(message)
    sfw = message.chat.type != ChatType.PRIVATE and await is_sfw_chat(chat_id)
    birthdays_text = await get_birthday_characters(sfw=sfw)
    await rich.reply_rich(
        message,
        rich.listing_to_rich(birthdays_text, is_html=True),
        birthdays_text,
        disable_preview=True,
    )


@on_command("gettags", "getgenres")
async def list_tags_genres_cmd(_client: Client, message: Message):
    """List all AniList tags (`/gettags`) or genres (`/getgenres`)."""
    chat_id = chat_id_of(message)
    raw_text = message.text or message.caption or ""
    command_name = matched_command(message) or _extract_command_name(raw_text)
    if await is_sfw_chat(chat_id) and "nsfw" in raw_text.lower():
        await message.reply_text("No nsfw allowed here!!!")
        return
    is_tags = command_name == "gettags"
    taxonomy_html = await get_taxonomy_rich(
        "tags" if is_tags else "genres", want_nsfw="nsfw" in raw_text.lower()
    )
    if taxonomy_html and await rich.try_reply_rich(message, taxonomy_html):
        return
    replies = await get_all_tags(raw_text) if is_tags else [await get_all_genres()]
    await reply_chunks(message, replies)


@on_button(r"^page_(.*)")
async def page_btn(_client: Client, cq: CallbackQuery):
    """Paginate `/anilist`, `/manga`, `/character`, and `/airing` search results."""
    _, media_type, query_key, page_str, auth_str, user_str = callback_text(cq).split("_")
    chat_id = callback_chat_id(cq)
    if await _ensure_cached_query(media_type, query_key) is None:
        await cq.answer(_QUERY_EXPIRED, show_alert=True)
        return

    page_num = int(page_str)
    is_authorized = auth_str == "True"
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)

    result = await _search_fetcher(media_type)(
        query_key,
        page_num,
        auth=is_authorized,
        user=auth_user_id,
    )

    if len(result) == 1 or "No results Found" in result:
        await cq.answer("No more results available!!!", show_alert=True)
        return

    hide_adult = await _hides_adult_result(media_type != "CHARACTER", chat_id, result)
    buttons = get_btns(
        media_type,
        list_query=query_key,
        list_page=page_num,
        result=result,
        user=display_user_id,
        auth=is_authorized,
        **({"hide_adult": True} if hide_adult else {}),
    )
    if hide_adult:
        await _edit_media_safe(cq, secrets.choice(no_pic), _NSFW_MEDIA, reply_markup=buttons)
    else:
        photo_url, caption = _extract_media_photo_and_caption(media_type, result)
        await _edit_media_safe(
            cq,
            photo_url,
            caption,
            reply_markup=buttons,
            track_cache=(media_type != "CHARACTER"),
        )
    await cq.answer()


@on_button(r"^pgstudio_(.*)")
async def studio_pg_btn(_client: Client, cq: CallbackQuery):
    """Paginate `/studio` search results."""
    _, page_str, query_key, auth_str, user_str = callback_text(cq).split("_")
    if await _ensure_cached_query("STUDIO", query_key) is None:
        await cq.answer(_QUERY_EXPIRED, show_alert=True)
        return

    is_authorized = auth_str == "True"
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    result = await get_studios(
        query_key,
        page=int(page_str),
        user=auth_user_id,
        display_user=display_user_id,
        auth=is_authorized,
    )
    if len(result) == 1:
        await cq.answer("No more results available!!!", show_alert=True)
        return
    await rich.edit_rich(
        cq,
        await _studio_rich(result[0]),
        result[0],
        reply_markup=normalize_markup(result[1]),
        disable_preview=True,
    )
    await cq.answer()


@on_button(r"^stuani_(.*)")
async def studio_ani_btn(_client: Client, cq: CallbackQuery):
    """Paginate anime produced by a selected studio."""
    _, page_str, studio_id_str, studio_page_str, query_key, auth_str, user_str = (
        callback_text(cq).split("_")
    )
    await _ensure_cached_query("STUDIO", query_key)
    is_authorized = auth_str == "True"
    display_user_id = int(user_str)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    result = await get_studio_animes(
        int(studio_id_str),
        int(page_str),
        query_key,
        studio_page_str,
        auth_user_id,
        display_user_id,
        is_authorized,
    )
    if len(result) == 1:
        await cq.answer("No results available!!!", show_alert=True)
        return
    await rich.edit_rich(
        cq,
        await _studio_rich(result[0]),
        result[0],
        reply_markup=normalize_markup(result[1]),
        disable_preview=True,
    )
    await cq.answer()


@on_button(r"^btn_(.*)")
async def anime_btn(_client: Client, cq: CallbackQuery):
    """Navigate directly to an anime card by ID (Prequel / Sequel / Back)."""
    parts = callback_text(cq).split("_")
    media_id = int(parts[1])
    is_authorized = parts[2] == "True"
    display_user_id = int(parts[-1])
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    chat_id = callback_chat_id(cq)

    result = await get_anime(
        {"id": media_id},
        auth=is_authorized,
        user=auth_user_id,
    )
    if len(result) == 1:
        await cq.answer(result[0][:200], show_alert=True)
        return
    if await is_sfw_chat(chat_id) and _is_result_adult(result):
        await cq.answer(
            _NSFW_MEDIA,
            show_alert=True,
        )
        return

    photo_url, caption = result[0], result[1]
    buttons = get_btns(
        "ANIME", result=result, user=display_user_id, auth=is_authorized
    )
    await _edit_media_safe(
        cq, photo_url, caption, reply_markup=buttons, track_cache=True
    )
    await cq.answer()


@on_button(r"^topanimu_(.*)")
async def top_tags_btn(_client: Client, cq: CallbackQuery):
    """Paginate `/top` genre/tag rankings."""
    _, payload = callback_text(cq).split("_", 1)
    genre_or_tag, page_str, user_str = payload.rsplit("_", 2)
    chat_id = callback_chat_id(cq)

    sfw_group = await is_sfw_chat(chat_id)
    result = await get_top_animes(
        genre_or_tag, page=int(page_str), user=int(user_str), sfw=sfw_group
    )
    if len(result) == 1:
        await cq.answer(result[0], show_alert=True)
        return
    (reply_text, is_nsfw), buttons = result
    # Re-read (a cache hit) in case an admin turned the filter on during the query.
    if str(is_nsfw) == "True" and await is_sfw_chat(chat_id):
        await cq.answer("No nsfw stuff allowed in this group!!!", show_alert=True)
        return

    await rich.edit_rich(
        cq,
        rich.listing_to_rich("🏆 " + reply_text),
        reply_text,
        reply_markup=normalize_markup(buttons),
        disable_preview=True,
    )
    await cq.answer()


@on_button(r"^browse_(.*)")
async def browse_btn(_client: Client, cq: CallbackQuery):
    """Switch `/browse` view between Trending, Popular, and Upcoming."""
    parts = callback_text(cq).split("_")
    selected_tab = parts[1].strip("• ").lower()
    user_str = parts[-1]
    if selected_tab not in _BROWSE_TABS:
        await cq.answer()
        return

    # Skip redundant GraphQL fetch when clicking the already-active tab.
    existing_markup = cq.message.reply_markup if cq.message else None
    if existing_markup and existing_markup.inline_keyboard:
        active_label = selected_tab.capitalize()
        if any(
            btn.text == active_label and btn.style == ButtonStyle.PRIMARY
            for btn in _iter_buttons(existing_markup)
        ):
            await cq.answer()
            return

    chat_id = callback_chat_id(cq)
    reply_text = await _call_browse(selected_tab, chat_id)
    await rich.edit_rich(
        cq,
        rich.listing_to_rich(_browse_icon(selected_tab) + reply_text),
        reply_text,
        reply_markup=_build_browse_buttons(selected_tab, user_str),
        disable_preview=True,
    )
    await cq.answer()


# ---------------------------------------------------------------------------
# Card-extra callbacks: Description, Related Series, Characters, Featured-In
# ---------------------------------------------------------------------------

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
