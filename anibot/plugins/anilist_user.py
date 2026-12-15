"""AniList user profile, activity, and favourites browsing handlers."""

import time

from pyrogram import Client
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..utils.data_parser import (
    get_user,
    get_user_activity,
    get_user_favourites,
)
from ..utils.helper import (
    callback_text,
    matched_command,
    on_button,
    on_command,
    resolve_users,
)
from ..utils.tg import reply_temp
from .anilist_common import (
    _edit_media_safe,
    _extract_anilist_uid_from_card_url,
    _extract_command_name,
    _is_user_authorized,
    _reply_auth_required,
    _reply_photo_safe,
    _resolve_auth_user,
)


@on_command("flex", "user")
async def flex_cmd(_client: Client, message: Message):
    """Display AniList user stats for a username (`/user`) or linked account (`/flex`)."""
    parts = (message.text or message.caption or "").split(" ", 1)
    # Pick the branch from the command the filter matched, the same name /disable
    # was checked against (the raw text can differ, e.g. `/userHanabiBot`).
    command_name = matched_command(message) or _extract_command_name(parts[0])
    is_user_lookup = command_name == "user"

    if is_user_lookup:
        if len(parts) < 2 or not parts[1].strip():
            await reply_temp(
                message,
                "Please give an anilist username to search about\nexample: /user Lostb053",
            )
            return
        variables: dict[str, str] | None = {"search": parts[1].strip()}
    else:
        variables = None

    display_user_id, auth_user_id = await resolve_users(message)
    if not is_user_lookup and not await _is_user_authorized(auth_user_id):
        await _reply_auth_required(message)
        return

    request_mode = "user" if is_user_lookup else "flex"
    result = await get_user(variables, request_mode, auth_user_id, display_user_id)
    if len(result) == 1:
        await reply_temp(message, result[0])
        return

    photo_url, caption, buttons = result
    await _reply_photo_safe(message, photo_url, caption, reply_markup=buttons)


@on_command("me", "activity")
async def activity_cmd(_client: Client, message: Message):
    """Show recent AniList media list activity for the linked user."""
    display_user_id, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await _reply_auth_required(message)
        return

    user_result = await get_user(None, "flex", auth_user_id, display_user_id)
    if len(user_result) == 1:
        await reply_temp(message, user_result[0])
        return

    anilist_uid = _extract_anilist_uid_from_card_url(user_result[0])
    if anilist_uid is None:
        await reply_temp(message, "Could not resolve AniList user profile.")
        return

    photo_url, activity_text, _ = await get_user_activity(
        anilist_uid, user=int(auth_user_id), display_user=int(display_user_id)
    )
    buttons = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Profile", url=f"https://anilist.co/user/{anilist_uid}")]]
    )
    await _reply_photo_safe(
        message,
        photo_url,
        activity_text or "No recent activity found.",
        reply_markup=buttons,
    )


_FAV_CATEGORY_ROWS = (
    (("ANIME", "Anime"), ("MANGA", "Manga"), ("CHAR", "Characters")),
    (("STAFF", "Staff"), ("STUDIO", "Studios")),
)


def _fav_category_rows(
    anilist_uid: int | str, has_back: str, display_user: int | str
) -> list[list[InlineKeyboardButton]]:
    """Category buttons for /favourites: each opens page 1 of that favourites list."""
    return [
        [
            InlineKeyboardButton(
                label,
                callback_data=f"myfavqry_{key}_{anilist_uid}_1_{has_back}_{display_user}",
            )
            for key, label in row
        ]
        for row in _FAV_CATEGORY_ROWS
    ]


@on_command("favourites")
async def favourites_cmd(_client: Client, message: Message):
    """Browse the linked user's favourite anime, manga, characters, staff and studios."""
    display_user_id, auth_user_id = await resolve_users(message)
    if not await _is_user_authorized(auth_user_id):
        await _reply_auth_required(message)
        return

    user_result = await get_user(None, "flex", auth_user_id, display_user_id)
    if len(user_result) == 1:
        await reply_temp(message, user_result[0])
        return

    anilist_uid = _extract_anilist_uid_from_card_url(user_result[0])
    if anilist_uid is None:
        await reply_temp(message, "Could not resolve AniList user profile.")
        return

    rows = _fav_category_rows(anilist_uid, "no", display_user_id)
    rows.append([InlineKeyboardButton("Profile", url=f"https://anilist.co/user/{anilist_uid}")])
    buttons = InlineKeyboardMarkup(rows)
    await _reply_photo_safe(
        message,
        user_result[0],
        "Choose one of the below options",
        reply_markup=buttons,
    )


@on_button(r"^myacc_(.*)")
async def flex_btn(_client: Client, cq: CallbackQuery):
    """Switch from `/flex` profile stats to recent user activity."""
    await cq.answer()
    parts = callback_text(cq).split("_")
    anilist_uid = int(parts[1])
    display_user_id = int(parts[-1])
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)

    photo_url, caption, buttons = await get_user_activity(
        anilist_uid, user=auth_user_id, display_user=display_user_id
    )
    await _edit_media_safe(
        cq, photo_url, caption or "No recent activity found.", reply_markup=buttons
    )


@on_button(r"^myfavs_(.*)")
async def list_favourites_btn(_client: Client, cq: CallbackQuery):
    """Display the favourites category menu."""
    await cq.answer()
    _, anilist_uid, has_back, display_user_str = callback_text(cq).split("_")
    rows = _fav_category_rows(anilist_uid, has_back, display_user_str)
    if has_back == "yes":
        rows.append(
            [InlineKeyboardButton("Back", callback_data=f"getusrbc_{display_user_str}")]
        )
    else:
        rows.append(
            [InlineKeyboardButton("Profile", url=f"https://anilist.co/user/{anilist_uid}")]
        )
    card_url = f"https://img.anili.st/user/{anilist_uid}?a={time.time()}"
    await _edit_media_safe(
        cq,
        card_url,
        "Choose one of the below options",
        reply_markup=InlineKeyboardMarkup(rows),
    )


@on_button(r"^myfavqry_(.*)")
async def favourites_btn(_client: Client, cq: CallbackQuery):
    """Paginate user favourites within a chosen category (ANIME / MANGA / CHAR / STAFF / STUDIO)."""
    await cq.answer()
    _, category, anilist_uid, page_str, has_back, display_user_str = (
        callback_text(cq).split("_")
    )
    display_user_id = int(display_user_str)
    auth_user_id = await _resolve_auth_user(display_user_id, cq.from_user.id)
    photo_url, caption, buttons = await get_user_favourites(
        anilist_uid,
        auth_user_id,
        category,
        page_str,
        has_back,
        display_user=display_user_id,
    )
    await _edit_media_safe(cq, photo_url, caption, reply_markup=buttons)


@on_button(r"^getusrbc_(.*)")
async def get_user_back_btn(_client: Client, cq: CallbackQuery):
    """Return to `/flex` user stats card from Favourites or Activity views."""
    await cq.answer()
    display_user_str = callback_text(cq).split("_")[1]
    auth_user_id = await _resolve_auth_user(display_user_str, cq.from_user.id)
    result = await get_user(
        None, "flex", user=auth_user_id, display_user=display_user_str
    )
    if len(result) == 1:
        return
    photo_url, caption, buttons = result
    await _edit_media_safe(cq, photo_url, caption, reply_markup=buttons)
