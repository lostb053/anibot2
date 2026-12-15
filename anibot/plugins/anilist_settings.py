"""Group /settings menu and admin toggle callbacks (18+ filter, spoilers, airing, headlines)."""

from pyrogram import Client, filters
from pyrogram.enums import ChatType
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .. import OWNER, anibot
from ..utils.helper import (
    NOT_PRIVATE,
    NSFW_UNSPOILED_GROUPS,
    callback_text,
    chat_id_of,
    extract_user_id,
    is_sfw_chat,
    on_command,
    remember_sfw_state,
    remember_spoiler_state,
    spoiler_nsfw_chat,
)
from .anilist_common import (
    _ADMIN_STATUSES,
    _HEADLINES_RICH,
    _SETTINGS_RICH,
    _SETTINGS_TOGGLE_COLLECTIONS,
    _build_settings_keyboard,
    _mark_group_on,
    _require_callback_admin,
    _show_settings_page,
    _switch_button,
    headlines_text,
    setting_text,
)
from .livechartme import CRUNCHY_GROUPS, HEADLINES_GROUPS, MAL_HEADLINES_GROUPS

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
