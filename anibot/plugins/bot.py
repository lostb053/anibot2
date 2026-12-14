"""Bot administration, group command toggles, deep-link routing, stats, and owner tools."""

import asyncio
import html
import io
import os
import re
import signal
import sys
import time
import traceback
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import aiohttp
from natsort import natsorted
from pymongo.errors import DuplicateKeyError
from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import (
    ChannelInvalid,
    ChannelPrivate,
    ChatIdInvalid,
    FloodWait,
    MessageNotModified,
    PeerIdInvalid,
    RPCError,
)
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    WebAppInfo,
)

from .. import (
    BOT_NAME,
    HELP_DICT,
    OWNER,
    SUPPORT_CHAT,
    TRIGGERS,
    WEBAPP_URL,
    anibot,
    get_session,
)
from ..utils import rich
from ..utils.data_parser import (
    card_extras_for,
    clear_reference_caches,
    get_additional_info,
    get_anime,
    get_recommendations,
    get_watch_links,
    is_adult_card_image,
)
from ..utils.db import get_collection
from ..utils.helper import (
    AUTH_USERS,
    CONNECTED_CHANNELS,
    DISABLED_CMDS,
    GROUPS,
    IGNORE,
    NOT_PRIVATE,
    NSFW_UNSPOILED_GROUPS,
    OWNER_ONLY,
    PRIVATE_ONLY,
    SFW_GROUPS,
    USER_RATE_LIMITS,
    callback_text,
    chat_id_of,
    chunk_lines,
    clear_guard_caches,
    clog,
    forget_known_group,
    get_btns,
    get_thread_id,
    invalidate_disabled_cmds_cache,
    invalidate_ignored_user_cache,
    invalidate_sfw_cache,
    invalidate_spoiler_cache,
    nsfw_spoiler,
    on_button,
    on_command,
)
from ..utils.tg import reply_chunks, reply_temp, send_photo_or_fallback
from ..webapp import clear_taxonomy_cache
from .anilist import auth_link_cmd, code_cmd, logout_cmd
from .livechartme import (
    AIRING_GROUPS,
    CRUNCHY_GROUPS,
    HEADLINES_GROUPS,
    MAL_HEADLINES_GROUPS,
    TOPIC_GROUPS,
    note_topic_change,
)

USERS = get_collection("USERS")
# One entry per upgraded group (old chat ID), so its settings are moved only once.
GROUP_MIGRATIONS = get_collection("GROUP_MIGRATIONS")

# Per-group documents keyed by {_id: chat_id}. When Telegram upgrades a group to a
# supergroup the chat gets a new ID, so these are moved to it (see `group_migrated`).
# TOPIC_GROUPS is left out: basic groups have no topics to carry over.
_GROUP_KEYED_COLLECTIONS = (
    GROUPS,
    SFW_GROUPS,
    NSFW_UNSPOILED_GROUPS,
    DISABLED_CMDS,
    AIRING_GROUPS,
    CRUNCHY_GROUPS,
    HEADLINES_GROUPS,
    MAL_HEADLINES_GROUPS,
)

# Random, URL-safe token issued by the OAuth callback server (secrets.token_urlsafe).
_LOGIN_LINK_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")

_LOGIN_LINK_TTL_SECONDS = 600


def _is_stale_login(auth_doc: dict) -> bool:
    """Return True if a pending login record is older than the link lifetime."""
    created_at = auth_doc.get("created_at")
    if not isinstance(created_at, datetime):
        return True
    if created_at.tzinfo is None:  # PyMongo returns naive UTC datetimes by default
        created_at = created_at.replace(tzinfo=UTC)
    age_seconds = (datetime.now(UTC) - created_at).total_seconds()
    return age_seconds > _LOGIN_LINK_TTL_SECONDS


CHAT_OWNER = ChatMemberStatus.OWNER
MEMBER = ChatMemberStatus.MEMBER
ADMINISTRATOR = ChatMemberStatus.ADMINISTRATOR

# Canonical allowlist for `/disable` and `/enable` — keep in sync with plugin commands.
CMD = [
    "anime",
    "anilist",
    "character",
    "manga",
    "airing",
    "help",
    "schedule",
    "fillers",
    "top",
    "reverse",
    "sauce",
    "start",
    "ping",
    "flex",
    "me",
    "activity",
    "user",
    "favourites",
    "gettags",
    "quote",
    "getgenres",
    "connect",
    "browse",
    "studio",
    "archive",
    "staff",
    "progress",
    "score",
    "birthdays",
    "app",
]

_HELP_INTRO_TEXT = (
    "I look up anime, manga, characters, staff, and studios on AniList, "
    "and can update your own AniList list.\n\n"
    f"Commands start with {' or '.join(TRIGGERS)} and work in groups too.\n"
    "/ping - Check that I'm online.\n"
    "/feedback - Message the bot owner (in my PM).\n\n"
    "Pick a topic below for its commands."
)

_OWNER_HELP_TEXT = (
    "Owners / Sudos can also use\n\n"
    "- __/term__ `to run a cmd in terminal (60s timeout; /termwait for no timeout; sudo works when ALLOW_SUDO=true, e.g. sudo apt-get install -y htop)`\n"
    "- __/eval__ `to run a python code like `__/eval print('UwU')__` `\n"
    "- __/stats__ `to get stats on bot like no. of users, grps and authorised users`\n"
    "- __/dbcleanup__ `to remove obsolete/useless entries in database`\n"
    "- __/resetcache__ `to clear in-memory caches so they are rebuilt from fresh data`\n\n"
    "Apart from above shown cmds"
)



async def _is_chat_admin(client: Client, chat_id: int, message: Message) -> bool:
    """Check whether the message sender is a bot owner, group admin/owner, or anonymous chat admin."""
    if message.from_user:
        user_id = message.from_user.id
        if user_id in OWNER:
            return True
        try:
            member = await client.get_chat_member(chat_id, user_id)
        except RPCError:  # UserNotParticipant, PeerIdInvalid included
            return False
        return member.status in (ADMINISTRATOR, CHAT_OWNER)

    return bool(message.sender_chat and message.sender_chat.id == chat_id)


async def _is_chat_owner(client: Client, chat_id: int, user_id: int) -> bool:
    """Verify that Telegram identifies this user as the owner of this chat."""
    try:
        member = await client.get_chat_member(chat_id, user_id)
    except FloodWait:
        raise
    except (RPCError, ValueError):
        return False
    return member.status == CHAT_OWNER


@on_command("disable", "enable", only=NOT_PRIVATE)
async def toggle_command_cmd(client: Client, message: Message):
    """Enable or disable specific bot commands in a group chat."""
    chat_id = chat_id_of(message)
    if not await _is_chat_admin(client, chat_id, message):
        return

    parts = (message.text or message.caption or "").split(None, 1)
    is_enable = "enable" in parts[0].lower()
    if len(parts) < 2 or not parts[1].strip():
        action_word = "enabled" if is_enable else "disabled"
        await reply_temp(message, f"No command specified to be {action_word}!!!")
        return

    requested_cmds = list(dict.fromkeys(parts[1].lower().split()))
    if not set(requested_cmds).issubset(CMD):
        await message.reply_text("Hee, is that a command?!")
        return

    disabled_doc = await DISABLED_CMDS.find_one({"_id": chat_id})
    if disabled_doc is None:
        if is_enable:
            await reply_temp(message, "Command already enabled!!!")
            return
        await DISABLED_CMDS.insert_one({"_id": chat_id, "cmd_list": " ".join(requested_cmds)})
        invalidate_disabled_cmds_cache(chat_id)
        await reply_temp(message, "Command disabled!!!")
        return

    current_disabled = disabled_doc.get("cmd_list", "").split()
    toggle = _enable_cmds if is_enable else _disable_cmds
    await reply_temp(message, await toggle(chat_id, current_disabled, requested_cmds))


async def _enable_cmds(chat_id: int | None, current_disabled: list[str], requested_cmds: list[str]) -> str:
    """Re-enable `requested_cmds` in a chat that has a disabled list; returns the reply."""
    if not any(cmd in current_disabled for cmd in requested_cmds):
        return "Command already enabled!!!"
    updated_cmds = [cmd for cmd in current_disabled if cmd not in requested_cmds]
    if not updated_cmds:
        await DISABLED_CMDS.delete_one({"_id": chat_id})
    else:
        await DISABLED_CMDS.update_one(
            {"_id": chat_id},
            {"$set": {"cmd_list": " ".join(updated_cmds)}},
        )
    invalidate_disabled_cmds_cache(chat_id)
    return "Command enabled!!!"


async def _disable_cmds(chat_id: int | None, current_disabled: list[str], requested_cmds: list[str]) -> str:
    """Add `requested_cmds` to a chat's existing disabled list; returns the reply."""
    if set(requested_cmds).issubset(current_disabled):
        return "Command already disabled!!!"
    updated_cmds = list(dict.fromkeys(current_disabled + requested_cmds))
    await DISABLED_CMDS.update_one(
        {"_id": chat_id},
        {"$set": {"cmd_list": " ".join(updated_cmds)}},
    )
    invalidate_disabled_cmds_cache(chat_id)
    return "Command disabled!!!"


@on_command("disabled", only=NOT_PRIVATE)
async def list_disabled(_client: Client, message: Message):
    """List all disabled commands in the current group."""
    disabled_doc = await DISABLED_CMDS.find_one({"_id": message.chat.id})
    raw_cmds = (disabled_doc or {}).get("cmd_list", "").strip()
    if not raw_cmds:
        await message.reply_text("No commands disabled in this group!!!")
        return
    chat_title = (
        getattr(message.chat, "title", None)
        or getattr(message.chat, "username", None)
        or str(message.chat.id)
    )
    formatted_cmds = "\n".join(raw_cmds.split())
    await message.reply_text(
        f"List of commands disabled in **{chat_title}**\n\n{formatted_cmds}"
    )


_GONE_CHAT_ERRORS = (ChannelPrivate, ChannelInvalid, PeerIdInvalid, ChatIdInvalid, KeyError, ValueError)
_GONE_USER_ERRORS = (PeerIdInvalid, KeyError, ValueError)


async def _is_gone(fetch, target, gone_errors: tuple) -> bool:
    """True if `fetch(target)` says the chat or user no longer exists; two tries around a FloodWait."""
    for _ in range(2):
        try:
            await fetch(target)
            return False
        except gone_errors:
            return True
        except FloodWait as flood_err:
            await asyncio.sleep(getattr(flood_err, "value", 5) + 5)
    return False


async def _purge_group(group_id) -> None:
    """Delete every record of a group the bot can no longer reach.

    Settings first and the registry entry last, so an interrupted cleanup
    still lists this group on the next run. Cached settings are dropped only
    once every row is gone, so the group keeps its old 18+ filter until then.
    """
    await SFW_GROUPS.delete_one({"_id": int(group_id)})
    await NSFW_UNSPOILED_GROUPS.delete_one({"_id": int(group_id)})
    await DISABLED_CMDS.delete_one({"_id": group_id})
    await AIRING_GROUPS.delete_one({"_id": group_id})
    await HEADLINES_GROUPS.delete_one({"_id": group_id})
    await MAL_HEADLINES_GROUPS.delete_one({"_id": group_id})
    await CRUNCHY_GROUPS.delete_one({"_id": group_id})
    await TOPIC_GROUPS.delete_one({"_id": group_id})
    await GROUPS.delete_one({"_id": group_id})
    invalidate_sfw_cache(group_id)
    invalidate_spoiler_cache(group_id)
    invalidate_disabled_cmds_cache(group_id)
    forget_known_group(group_id)


@on_command("dbcleanup", only=OWNER_ONLY)
async def db_cleanup(client: Client, message: Message):
    """Prune unreachable groups and invalid/pending authorized users from MongoDB."""
    removed_count = 0
    removed_groups: list[str] = []
    start_ts = time.perf_counter()
    status_msg = await message.reply_text("Starting database cleanup in 5 seconds")
    ping_ms = (time.perf_counter() - start_ts) * 1000
    await asyncio.sleep(5)

    await status_msg.edit_text("Checking 1st collection!!!")
    # Read each collection fully before the slow loop below (2s+ per entry):
    # a MongoDB cursor left idle that long times out, and deleting while a
    # cursor is open can skip documents.
    group_docs = [doc async for doc in GROUPS.find()]
    for group_doc in group_docs:
        group_id = group_doc["_id"]
        await asyncio.sleep(2)
        if await _is_gone(client.get_chat, group_id, _GONE_CHAT_ERRORS):
            removed_count += 1
            removed_groups.append(str(group_doc))
            await _purge_group(group_id)

    await asyncio.sleep(5)
    await status_msg.edit_text("Checking 2nd collection!!!")
    # Authorization records contain credentials; report only their removal count.
    # Only `id` is needed here, so AniList tokens and login codes are never loaded.
    auth_docs = [doc async for doc in AUTH_USERS.find({}, {"id": 1})]
    for auth_doc in auth_docs:
        user_id = auth_doc.get("id")
        if user_id == "pending":
            removed_count += 1
            await AUTH_USERS.delete_one({"_id": auth_doc["_id"]})
            continue
        if user_id is None:
            continue
        await asyncio.sleep(2)
        if await _is_gone(client.get_users, user_id, _GONE_USER_ERRORS):
            removed_count += 1
            await AUTH_USERS.delete_one({"_id": auth_doc["_id"]})

    await asyncio.sleep(5)
    total_groups = await GROUPS.estimated_document_count()
    total_sfw_groups = await SFW_GROUPS.estimated_document_count()
    total_auth_users = await AUTH_USERS.estimated_document_count()

    if removed_count == 0:
        summary = (
            "Database seems to be accurate, no changes to be made!!!\n\n"
            f"**Groups:** `{total_groups}`\n"
            f"**SFW Groups:** `{total_sfw_groups}`\n"
            f"**Authorised Users:** `{total_auth_users}`\n"
            f"**Ping:** `{ping_ms:.2f} ms`"
        )
    else:
        summary = (
            f"{removed_count} entries removed from database!!!\n\n"
            "**New Data:**\n"
            f"    __Groups:__ `{total_groups}`\n"
            f"    __SFW Groups:__ `{total_sfw_groups}`\n"
            f"    __Authorised Users:__ `{total_auth_users}`\n\n"
            f"**Ping:** `{ping_ms:.2f} ms`"
        )

    if removed_groups:
        entries_text = "\n\n".join(removed_groups)
        if len(entries_text) > 4095:
            with io.BytesIO(entries_text.encode("utf-8")) as entries_buf:
                entries_buf.name = "entries.txt"
                await status_msg.reply_document(entries_buf)
        else:
            await status_msg.reply_text(entries_text)

    with suppress(MessageNotModified):
        await status_msg.edit_text(summary)



def _has_pic(pic: str | None) -> bool:
    return bool(pic) and str(pic).strip() not in ("", "None")


async def _reply_rich_card(
    message: Message, text: str, pic: str | None = None, reply_markup=None, *, with_extras=False
) -> bool:
    """Reply with `text` as a rich card (picture on top when given); False if refused.

    `with_extras` adds the anime card's External links section.
    """
    extras = card_extras_for(pic) if with_extras else None
    layouts = await rich.card_layouts(
        pic if _has_pic(pic) else None,
        text,
        extra_html=extras,
        drop_links_to="start=watchlinks_" if extras else None,
        spoiler=await nsfw_spoiler(message, is_adult_card_image(pic)),
    )
    if not layouts:
        return False
    return await rich.try_reply_rich(message, layouts, reply_markup=reply_markup) is not None


async def _send_info_result(
    client: Client, message: Message, user_id: int, info_result, empty_text: str
) -> None:
    """Send an extra-info picture (if any) with its text: one rich card, else photo then text."""
    pic = info_result[0] if info_result else None
    result_text = info_result[1] if info_result and len(info_result) > 1 else None
    raw_text = result_text.strip() if isinstance(result_text, str) else ""
    if raw_text:
        # Rich cards keep AniList's spoilers hidden behind a tap.
        spoilered = re.sub(r"~!(.*?)!~", r"||\1||", raw_text, flags=re.DOTALL)
        if await _reply_rich_card(message, spoilered[:20000], pic):
            return
    if _has_pic(pic):
        await send_photo_or_fallback(
            client, user_id, pic, has_spoiler=await nsfw_spoiler(message, is_adult_card_image(pic))
        )
    cleaned = raw_text.replace("~!", "").replace("!~", "").strip()
    await client.send_message(user_id, cleaned[:4096] or empty_text)


async def _start_code_link(message: Message, user_id: int, link_token: str) -> None:
    """Finish an AniList login started with /auth from the callback page's deep link."""
    if not _LOGIN_LINK_TOKEN_RE.fullmatch(link_token):
        await message.reply_text("Invalid authorization link. Please retry /auth.")
        return
    auth_doc = await AUTH_USERS.find_one({"link_token": link_token, "id": "pending"})
    if not auth_doc or not auth_doc.get("code") or _is_stale_login(auth_doc):
        await message.reply_text(
            "Authorization link expired or already used. Please retry /auth."
        )
        return
    if auth_doc.get("owner") != user_id:
        await message.reply_text(
            "This login link was started from a different Telegram account.\n"
            "Send /auth here to link your own AniList account."
        )
        return
    await code_cmd(auth_doc["code"], message)


async def _start_anime(client: Client, message: Message, user_id: int, media_id: str) -> None:
    is_auth = bool(await AUTH_USERS.find_one({"id": user_id}))
    result = await get_anime({"id": int(media_id)}, user=user_id, auth=is_auth)
    if len(result) == 1:
        await client.send_message(user_id, result[0])
        return
    buttons = get_btns("ANIME", result=result, user=user_id, auth=is_auth)
    if await _reply_rich_card(
        message, result[1], result[0], reply_markup=buttons, with_extras=True
    ):
        return
    await send_photo_or_fallback(
        client,
        user_id,
        result[0],
        caption=result[1],
        reply_markup=buttons,
        has_spoiler=await nsfw_spoiler(message, is_adult_card_image(result[0])),
    )


async def _start_char(client: Client, message: Message, user_id: int, char_id: str) -> None:
    info_result = await get_additional_info(char_id, "CHAR")
    await _send_info_result(
        client, message, user_id, info_result, "No character description found."
    )


async def _send_text_card(client: Client, message: Message, user_id: int, text: str) -> None:
    """A bot listing as a rich card, else as plain text without link previews."""
    if await _reply_rich_card(message, text):
        return
    await client.send_message(
        user_id, text[:4096], link_preview_options=LinkPreviewOptions(is_disabled=True)
    )


async def _start_watchlinks(client: Client, message: Message, user_id: int, media_id: str) -> None:
    await _send_text_card(client, message, user_id, await get_watch_links(media_id))


async def _start_anirec(client: Client, message: Message, user_id: int, media_id: str) -> None:
    await _send_text_card(client, message, user_id, await get_recommendations(media_id))


# Deep links of the form "<prefix>_<numeric id>".
_START_ID_HANDLERS = {
    "anime": _start_anime,
    "char": _start_char,
    "watchlinks": _start_watchlinks,
    "anirec": _start_anirec,
}


async def _handle_start_deeplink(
    client: Client, message: Message, user_id: int, payload: str
) -> bool:
    """Process `/start <payload>` deep links in private chats. Returns True if handled."""
    if payload == "help":
        await _send_help(client, message)
        return True
    if payload == "app":
        await _send_webapp_button(message)
        return True
    if payload in ("auth", "logout"):
        USER_RATE_LIMITS.pop(user_id, None)
        await (auth_link_cmd if payload == "auth" else logout_cmd)(client, message)
        return True
    if payload.startswith("code_"):
        await _start_code_link(message, user_id, payload.split("_", 1)[1])
        return True

    parts = payload.split("_")
    if parts[0] == "des" and len(parts) >= 3:
        req_mode = parts[3] if len(parts) > 3 else "desc"
        info_result = await get_additional_info(parts[2], parts[1], req_mode)
        await _send_info_result(
            client, message, user_id, info_result, "No description available!!!"
        )
        return True

    handler = _START_ID_HANDLERS.get(parts[0])
    if handler and len(parts) >= 2 and parts[1].isdigit():
        await handler(client, message, user_id, parts[1])
        return True
    return False


async def _register_new_user(message: Message, user_id: int) -> None:
    """Save a first-time /start user and log them to the log channel."""
    from_user = message.from_user
    user_title = (
        (from_user.username or from_user.first_name)
        if from_user
        else str(user_id)
    ) or str(user_id)
    await USERS.insert_one({"id": user_id, "user": user_title})
    safe_title = html.escape(user_title)
    await clog(
        "ANIBOT",
        (
            "New User started bot\n\n"
            f'<a href="tg://user?id={user_id}">{safe_title}</a>\n'
            f"ID: <code>{user_id}</code>"
        ),
        "NEW_USER",
    )


async def _register_new_group(message: Message, chat_id: int) -> None:
    """Save a group the bot was just started in and log it to the log channel."""
    group_title = (
        getattr(message.chat, "username", None)
        or getattr(message.chat, "title", None)
        or str(chat_id)
    )
    await GROUPS.insert_one({"_id": chat_id, "grp": group_title})
    await clog(
        "ANIBOT",
        f"Bot added to a new group\n\n{group_title}\nID: `{chat_id}`",
        "NEW_GROUP",
    )


@on_command("start")
async def start_(client: Client, message: Message):
    """Handle /start in private chats (including deep links) and groups."""
    chat_id = message.chat.id
    is_private = message.chat.type == ChatType.PRIVATE
    user_id = (message.from_user.id if message.from_user else 0)

    if is_private and user_id:
        if user_id not in OWNER and not await USERS.find_one({"id": user_id}):
            await _register_new_user(message, user_id)

        tokens = (message.text or message.caption or "").split(None, 1)
        if len(tokens) > 1:
            payload = tokens[1].split()[0]
            if await _handle_start_deeplink(client, message, user_id, payload):
                return

        # Kurigram caches the bot's own account as `client.me` at startup, so the
        # greeting needs no extra Telegram API call per /start.
        bot_me = client.me or await client.get_me()
        await message.reply_text(
            f"Kon'nichiwa!!!\n"
            f"I'm {bot_me.first_name} bot and I can help you get info on "
            f"Animes, Mangas, Characters, Airings, Schedules, "
            f"Fillers, etc.\n\n"
            f"For more info send /help in here. "
            f"If you wish to use me in a group start me by "
            f"/start{BOT_NAME} command after adding me in the group."
        )
    else:
        if not await GROUPS.find_one({"_id": chat_id}):
            await _register_new_group(message, chat_id)
        await message.reply_text("Bot seems online!!!")


_HELP_CMD_LINE = re.compile(r"^(?P<cmd>/\S.*?) - (?P<desc>.+)$")
_HELP_TABLE_HEADER = ("Command", "What it does")


def _help_rich_html(help_text: str) -> str:
    """Render a Markdown help topic as a heading plus a Command / What it does table.

    Lines shaped `/cmd args - description` become table rows; other lines stay
    paragraphs, so a topic's notes keep their place above or below its commands.
    """
    blocks: list[str] = []
    rows: list[tuple[str, str]] = []

    def flush_rows() -> None:
        if rows:
            blocks.append(rich.table(list(rows), header=_HELP_TABLE_HEADER))
            rows.clear()

    for idx, line in enumerate(help_text.strip().split("\n")):
        line = line.strip()
        if not line:
            continue
        title = re.fullmatch(r"\*\*(.+?)\*\*(.*)", line)
        if idx == 0 and title:
            blocks.append(rich.heading(rich.md_to_html(title.group(1)), 3))
            if title.group(2).strip():
                blocks.append(rich.paragraph(f"<i>{rich.md_to_html(title.group(2).strip())}</i>"))
            continue
        command = _HELP_CMD_LINE.match(line)
        if command:
            rows.append((rich.md_to_html(command["cmd"]), rich.md_to_html(command["desc"])))
            continue
        flush_rows()
        blocks.append(rich.paragraph(rich.md_to_html(line)))
    flush_rows()
    return rich.join(*blocks)


def _help_intro_rich_html() -> str:
    """The /help landing page: what the bot does, two always-useful commands, and a hint."""
    return rich.join(
        rich.heading("How to use me", 2),
        rich.paragraph(
            "I look up anime, manga, characters, staff, and studios on AniList, "
            "and can update your own AniList list."
        ),
        rich.paragraph(
            "Commands start with "
            + " or ".join(rich.code(trigger) for trigger in TRIGGERS)
            + " and work in groups too."
        ),
        rich.table(
            [
                ("/ping", "Check that I'm online."),
                ("/feedback", "Message the bot owner (in my PM)."),
            ],
            header=_HELP_TABLE_HEADER,
        ),
        rich.footer("Pick a topic below for its commands."),
    )


def _owner_help_rich_html() -> str:
    rows = [
        (
            "/term",
            (
                "Run a shell command (60s timeout; /termwait has none). sudo works when "
                "<code>ALLOW_SUDO=true</code>, e.g. <code>sudo apt-get install -y htop</code>"
            ),
        ),
        ("/eval", "Run Python code, e.g. <code>/eval print('UwU')</code>"),
        ("/stats", "Users, groups and authorised users, repo stats and ping"),
        ("/dbcleanup", "Remove obsolete entries from the database"),
        ("/resetcache", "Clear in-memory caches so they are rebuilt from fresh data"),
    ]
    return rich.join(
        rich.heading("Owner commands", 3),
        rich.table(rows, header=_HELP_TABLE_HEADER),
        rich.footer("On top of everyone's commands."),
    )


async def _send_help(client: Client, message: Message) -> None:
    """Render interactive help menu in PM (or for owners) or a PM redirect link in groups."""
    chat_id = message.chat.id
    bot_username = (await client.get_me()).username
    help_pm_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Help", url=f"https://t.me/{bot_username}?start=help")]]
    )

    user_info = {"id": message.from_user.id} if message.from_user else None
    if not user_info or "id" not in user_info:
        await message.reply_text(
            text="Help opens in my PM. Tap below.",
            reply_markup=help_pm_markup,
        )
        return

    user_id = user_info["id"]
    buttons = help_btns(user_id)
    if user_id in OWNER:
        await rich.reply_rich(message, _help_intro_rich_html(), _HELP_INTRO_TEXT, reply_markup=buttons)
        await rich.reply_rich(message, _owner_help_rich_html(), _OWNER_HELP_TEXT)
    elif message.chat.type == ChatType.PRIVATE or chat_id == user_id:
        await rich.reply_rich(message, _help_intro_rich_html(), _HELP_INTRO_TEXT, reply_markup=buttons)
    else:
        await message.reply_text(
            "Help opens in my PM. Tap below.",
            reply_markup=help_pm_markup,
        )


@on_command("help")
async def help_(client: Client, message: Message):
    """Display interactive help menu."""
    await _send_help(client, message)


async def _send_webapp_button(message: Message) -> None:
    """Mini App buttons only work in private chats, so groups get a link to the bot's PM."""
    if not WEBAPP_URL:
        await message.reply_text("The web app isn't set up on this bot yet.")
        return
    if message.chat.type == ChatType.PRIVATE:
        button = InlineKeyboardButton("Open AniList app", web_app=WebAppInfo(url=WEBAPP_URL))
        text = "Search, filter by genres and tags, check the schedule and manage your list:"
    else:
        bot_username = BOT_NAME.lstrip("@")
        button = InlineKeyboardButton("Open in PM", url=f"https://t.me/{bot_username}?start=app")
        text = "The AniList app opens in a private chat with me."
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup([[button]]))


@on_command("app")
async def app_cmd(_client: Client, message: Message):
    """Open the Telegram Mini App."""
    await _send_webapp_button(message)


# Supergroups and channels are -100..., basic groups a shorter negative number.
_CONNECT_ID_RE = re.compile(r"-[0-9]{1,16}")
_MAX_IDS_PER_CMD = 10

CONNECT_HELP_TEXT = HELP_DICT["Connect"]

_CONNECT_ANON_TEXT = (
    "Telegram hides who sent this, so I can't tell whose chat to connect.\n"
    "Send the command from your own account, or in my PM with the chat ID."
)


def _parse_chat_ids(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Split command arguments into valid chat IDs and rejected tokens."""
    valid: list[str] = []
    invalid: list[str] = []
    for token in tokens:
        if _CONNECT_ID_RE.fullmatch(token):
            # Canonical form, so "-0100…" and "-100…" are one stored link.
            valid.append(str(int(token)))
        else:
            invalid.append(token)
    return list(dict.fromkeys(valid)), list(dict.fromkeys(invalid))


async def _chat_title(client: Client, chat_id: str, message: Message) -> str | None:
    """Return a chat's title for /connected, or None if Telegram won't say."""
    current_title = getattr(message.chat, "title", None)
    if str(message.chat.id) == chat_id and isinstance(current_title, str):
        return current_title
    try:
        chat = await client.get_chat(int(chat_id))
    except FloodWait:
        raise
    except (RPCError, ValueError):
        return None
    title = getattr(chat, "title", None)
    return title if isinstance(title, str) else None


async def _connect_one(client: Client, message: Message, chat_id: str, user_id: int) -> str:
    """Connect one chat to `user_id` if Telegram confirms they own it."""
    # Look the title up first, so nothing awaits Telegram between the
    # ownership check and the write.
    title = await _chat_title(client, chat_id, message)
    if not await _is_chat_owner(client, int(chat_id), user_id):
        return f"`{chat_id}`: not connected. You must own it, and I must be an admin there."
    fields: dict[str, Any] = {"usr": user_id, "ownership_verified": True}
    if title:
        fields["title"] = title[:64]
    # Telegram confirmed the requester owns the chat now, so their link
    # replaces any earlier one (including a former owner's).
    await CONNECTED_CHANNELS.update_one({"_id": chat_id}, {"$set": fields}, upsert=True)
    return f"`{chat_id}`: connected."


async def _disconnect_one(client: Client, chat_id: str, user_id: int) -> str:
    """Remove a link if the requester made it, owns the chat, or owns the bot."""
    doc = await CONNECTED_CHANNELS.find_one({"_id": chat_id})
    if not doc:
        return f"`{chat_id}`: not connected."
    allowed = (
        user_id in OWNER
        or doc.get("usr") == user_id
        or await _is_chat_owner(client, int(chat_id), user_id)
    )
    if not allowed:
        return f"`{chat_id}`: connected by someone else. Only they or the chat owner can remove it."
    # Delete only the link that was checked, so a reconnect in between survives.
    deleted = await CONNECTED_CHANNELS.delete_one({"_id": chat_id, "usr": doc.get("usr")})
    if not deleted.deleted_count:
        return f"`{chat_id}`: the link changed meanwhile. Check /connected and try again."
    return f"`{chat_id}`: disconnected."


def _current_chat_id(message: Message) -> str | None:
    """Return the current chat's ID, or None in a private chat."""
    if message.chat.type == ChatType.PRIVATE:
        return None
    return str(message.chat.id)


@on_command("connect", "disconnect")
async def connect_(client: Client, message: Message):
    """Connect or disconnect channels and groups to the sender's account."""
    if not message.from_user:
        await message.reply_text(_CONNECT_ANON_TEXT)
        return

    user_id = message.from_user.id
    tokens = (message.text or message.caption or "").split()
    is_disconnect = "disconnect" in tokens[0].lower()
    chat_ids, invalid = _parse_chat_ids(tokens[1:])
    if not chat_ids and not invalid:
        current = _current_chat_id(message)
        if current is None:
            await message.reply_text(CONNECT_HELP_TEXT)
            return
        chat_ids = [current]

    lines = [f"`{token[:20]}`: not a chat ID." for token in invalid]
    for chat_id in chat_ids[:_MAX_IDS_PER_CMD]:
        if is_disconnect:
            lines.append(await _disconnect_one(client, chat_id, user_id))
        else:
            lines.append(await _connect_one(client, message, chat_id, user_id))
    if len(chat_ids) > _MAX_IDS_PER_CMD:
        lines.append(f"Only the first {_MAX_IDS_PER_CMD} IDs were handled.")
    if invalid:
        lines.append("IDs look like `-1001234567890`. See /connect for help.")
    await reply_chunks(message, chunk_lines(lines))


@on_command("connected")
async def connected_cmd(_client: Client, message: Message):
    """List the chats the sender has connected; in a group, say who connected it."""
    if not message.from_user:
        await message.reply_text(_CONNECT_ANON_TEXT)
        return
    user_id = message.from_user.id
    if message.chat.type != ChatType.PRIVATE:
        doc = await CONNECTED_CHANNELS.find_one({"_id": str(message.chat.id)})
        if not doc:
            text = "This chat is not connected. Its owner can connect it with /connect."
        elif doc.get("usr") == user_id:
            text = "This chat is connected to you. Use /connected in my PM to see all of yours."
        else:
            text = "This chat is connected to someone else."
        await message.reply_text(text)
        return

    docs = [doc async for doc in CONNECTED_CHANNELS.find({"usr": user_id})]
    if not docs:
        await message.reply_text(
            "You have no connected chats yet.\n\n" + CONNECT_HELP_TEXT
        )
        return
    connected_html = rich.join(
        rich.heading(f"Your connected chats ({len(docs)})", 3),
        rich.table(
            [
                (rich.esc(doc.get("title") or "Unknown chat"), rich.code(doc["_id"]))
                for doc in docs
            ],
            header=("Chat", "ID"),
        ),
        rich.footer("Remove one with /disconnect <code>id</code>."),
    )
    if await rich.try_reply_rich(message, connected_html):
        return
    entries = [
        f"• {html.escape(doc.get('title') or 'Unknown chat')} "
        f"<code>{html.escape(str(doc['_id']))}</code>"
        for doc in docs
    ]
    entries.insert(0, f"<b>Your connected chats ({len(docs)})</b>")
    entries.append("\nRemove one with /disconnect <code>id</code>.")
    # Every link is listed; long lists go out as several messages under Telegram's limit.
    await reply_chunks(message, chunk_lines(entries), parse_mode=ParseMode.HTML)



@on_button(r"^help_(.*)")
async def help_dicc_parser(_client: Client, cq: CallbackQuery):
    """Show help text for a selected category."""
    parts = callback_text(cq).split("_")
    if len(parts) < 3:
        await cq.answer()
        return
    _, category, user_id = parts[0], parts[1], parts[-1]
    help_text = HELP_DICT.get(category)
    if not help_text:
        await cq.answer("Help topic not found.", show_alert=True)
        return
    await cq.answer()
    back_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Back", callback_data=f"hlplist_{user_id}")]]
    )
    await rich.edit_rich(cq, _help_rich_html(help_text), help_text, reply_markup=back_markup)


@on_button(r"^hlplist_(.*)")
async def help_list_parser(_client: Client, cq: CallbackQuery):
    """Return to the main help category keyboard."""
    await cq.answer()
    user_id = callback_text(cq).split("_")[-1]
    buttons = help_btns(user_id)
    await rich.edit_rich(cq, _help_intro_rich_html(), _HELP_INTRO_TEXT, reply_markup=buttons)


def help_btns(user_id: int | str) -> InlineKeyboardMarkup:
    """Build 2-column inline keyboard for HELP_DICT topics."""
    row: list[InlineKeyboardButton] = []
    rows: list[list[InlineKeyboardButton]] = []
    for topic in natsorted(HELP_DICT.keys()):
        row.append(
            InlineKeyboardButton(topic, callback_data=f"help_{topic}_{user_id}")
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


_STATS_REPO = "lostb053/anibot2"


@on_command("stats", only=OWNER_ONLY)
async def stats_(_client: Client, message: Message):
    """Report database collection counts, GitHub repo metrics, and bot latency."""
    start_ts = time.perf_counter()
    status_msg = cast(Message, await message.reply_text("Collecting Stats!!!"))
    ping_ms = (time.perf_counter() - start_ts) * 1000

    (
        users_count,
        auth_users_count,
        groups_count,
        sfw_groups_count,
        lc_headlines_count,
        mal_headlines_count,
        airing_count,
        crunchyroll_count,
        channels_count,
        topic_groups_count,
        banned_count,
    ) = await asyncio.gather(
        USERS.estimated_document_count(),
        AUTH_USERS.estimated_document_count(),
        GROUPS.estimated_document_count(),
        SFW_GROUPS.estimated_document_count(),
        HEADLINES_GROUPS.estimated_document_count(),
        MAL_HEADLINES_GROUPS.estimated_document_count(),
        AIRING_GROUPS.estimated_document_count(),
        CRUNCHY_GROUPS.estimated_document_count(),
        CONNECTED_CHANNELS.estimated_document_count(),
        TOPIC_GROUPS.estimated_document_count(),
        IGNORE.estimated_document_count(),
    )

    repo_data: dict = {}
    try:
        session = await get_session()
        async with session.get(
            f"https://api.github.com/repos/{_STATS_REPO}"
        ) as resp:
            if resp.status == 200:
                payload = await resp.json()
                if isinstance(payload, dict):
                    repo_data = payload
    except (TimeoutError, aiohttp.ClientError, ValueError):
        repo_data = {}

    stars = repo_data.get("stargazers_count", "N/A")
    forks = repo_data.get("forks", "N/A")

    plain_stats = (
        "Stats:-\n\n"
        f"**Users:** {users_count}\n"
        f"**Authorised Users:** {auth_users_count}\n"
        f"**Groups:** {groups_count}\n"
        f"**Airing Groups:** {airing_count}\n"
        f"**Crunchyroll Groups:** {crunchyroll_count}\n"
        f"**LC Headline Groups:** {lc_headlines_count}\n"
        f"**MAL Headline Groups:** {mal_headlines_count}\n"
        f"**SFW Groups:** {sfw_groups_count}\n"
        f"**Feed Topic Groups:** {topic_groups_count}\n"
        f"**Connected Channels:** {channels_count}\n"
        f"**Banned Users:** {banned_count}\n"
        f"**Stargazers:** {stars}\n"
        f"**Forks:** {forks}\n"
        f"**Ping:** `{ping_ms:.2f} ms`"
    )

    def _count(value: object) -> str:
        return f"{value:,}" if isinstance(value, int) else rich.esc(value)

    def _counts_table(title: str, rows: list[tuple[str, object]]) -> str:
        return rich.table(
            [(label, _count(value)) for label, value in rows],
            header=(title, "Count"),
            align=(None, "right"),
        )

    stats_html = rich.join(
        rich.heading("Bot stats", 2),
        _counts_table(
            "People",
            [
                ("Users", users_count),
                ("Authorised users", auth_users_count),
                ("Banned users", banned_count),
            ],
        ),
        _counts_table(
            "Chats",
            [
                ("Groups", groups_count),
                ("18+ filter on", sfw_groups_count),
                ("Airing alerts", airing_count),
                ("Crunchyroll feed", crunchyroll_count),
                ("LiveChart headlines", lc_headlines_count),
                ("MAL headlines", mal_headlines_count),
                ("Feed topics", topic_groups_count),
                ("Connected channels", channels_count),
            ],
        ),
        rich.kv_table(
            [
                ("Repo", rich.link(f"https://github.com/{_STATS_REPO}", rich.esc(_STATS_REPO))),
                ("Stars", _count(stars)),
                ("Forks", _count(forks)),
                ("Ping", rich.code(f"{ping_ms:.2f} ms")),
            ]
        ),
    )
    await rich.edit_rich(status_msg, stats_html, plain_stats)


@on_command("settopic", only=NOT_PRIVATE)
async def set_topic_cmd(client: Client, message: Message):
    """Bind or clear forum topic for scheduled feed notifications."""
    chat_id = chat_id_of(message)
    if not await _is_chat_admin(client, chat_id, message):
        return await message.reply_text("Only group admins can configure feed topics.")

    args = (message.text or message.caption or "").split(None, 1)
    if len(args) > 1 and args[1].strip().lower() == "clear":
        await TOPIC_GROUPS.delete_one({"_id": chat_id})
        note_topic_change(chat_id, None)
        return await message.reply_text(
            "Cleared feed topic binding; notifications will go to General."
        )

    thread_id = get_thread_id(message)
    if not thread_id:
        return await message.reply_text(
            "Run `/settopic` inside a forum topic to bind feed notifications there, "
            "or `/settopic clear` to reset."
        )

    await TOPIC_GROUPS.update_one(
        {"_id": chat_id},
        {"$set": {"thread_id": thread_id}},
        upsert=True,
    )
    note_topic_change(chat_id, thread_id)
    await message.reply_text(
        f"Bound scheduled feed notifications to this topic (`{thread_id}`)."
    )


@on_command("resetcache", only=OWNER_ONLY)
async def reset_cache_cmd(_client: Client, message: Message):
    """Owner-only: clear in-memory reference and guard caches; each refills on next use.

    Caches that hold the state behind buttons already sent (search pages, trace.moe
    and SauceNAO results) are kept, so those buttons keep working.
    """
    clear_reference_caches()
    clear_taxonomy_cache()  # the Mini App's fallback copy, used only without the shared cache
    clear_guard_caches()
    await message.reply_text(
        "Caches cleared. These are rebuilt from fresh data on next use:\n"
        "- AniList genre/tag lists (shared by /top and the Mini App)\n"
        "- Filler show index, airing schedules and group card styles\n"
        "- Ban, disabled-command, 18+ filter and group checks"
    )


@on_command("ping")
async def pong_(_client: Client, message: Message):
    """Check bot responsiveness and round-trip edit latency."""
    start_ts = time.perf_counter()
    ping_msg = await message.reply_text("Ping...")
    ping_ms = (time.perf_counter() - start_ts) * 1000
    await ping_msg.edit_text(f"__Pong!!!__\n`{ping_ms:.2f} ms`")


@on_command("feedback", only=PRIVATE_ONLY)
async def feed_(client: Client, message: Message):
    """Provide contact details for bot feedback and support."""
    owner_mention = None
    if OWNER:
        try:
            owner_user = await client.get_users(OWNER[0])
            if owner_user.username:
                owner_mention = f"@{html.escape(owner_user.username)}"
            elif owner_user.first_name:
                owner_mention = (
                    f'<a href="tg://user?id={OWNER[0]}">{html.escape(owner_user.first_name)}</a>'
                )
        except (RPCError, IndexError):  # PeerIdInvalid is an RPCError
            owner_mention = None

    # HTML with the chat escaped, so Markdown markers in an invite link (e.g. "__") stay intact.
    support_chat = html.escape(SUPPORT_CHAT)
    contact_text = (
        f"For issues or queries please contact {owner_mention} or join {support_chat}"
        if owner_mention
        else f"For issues or queries please join {support_chat}"
    )
    await message.reply_text(contact_text, parse_mode=ParseMode.HTML)


###### credits to @NotThatMF on tg since he gave me the code for it ######

@on_command("eval", only=OWNER_ONLY)
async def eval_(client: Client, message: Message):
    """Execute Python code in an async context (bot owners only)."""
    raw_text = message.text or message.caption or ""
    parts = raw_text.split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("Usage: `/eval print('UwU')`")
        return

    status_message = await message.reply_text("Processing ...")
    code = parts[1]
    reply_target = message.reply_to_message or message

    old_stdout = sys.stdout
    old_stderr = sys.stderr
    redirected_output = io.StringIO()
    redirected_error = io.StringIO()
    sys.stdout = redirected_output
    sys.stderr = redirected_error
    exc_trace = None
    try:
        await aexec(code, client, message)
    except Exception:
        exc_trace = traceback.format_exc()
    finally:
        sys.stdout = old_stdout
        sys.stderr = old_stderr

    stdout_val = redirected_output.getvalue()
    stderr_val = redirected_error.getvalue()
    if exc_trace:
        evaluation = exc_trace
    elif stderr_val:
        evaluation = stderr_val
    elif stdout_val:
        evaluation = stdout_val
    else:
        evaluation = "Success"

    eval_stripped = evaluation.strip() or "Success"
    html_output = (
        f"<b>EVAL</b>: <code>{html.escape(code)}</code>\n\n"
        f"<b>OUTPUT</b>:\n<code>{html.escape(eval_stripped)}</code>"
    )
    if len(html_output) > 4096:
        plain_output = f"EVAL:\n{code}\n\nOUTPUT:\n{eval_stripped}\n"
        with io.BytesIO(plain_output.encode("utf-8")) as out_file:
            out_file.name = "eval.txt"
            await reply_target.reply_document(
                document=out_file,
                caption=code[:1000],
                disable_notification=True,
            )
    else:
        await reply_target.reply_text(html_output, parse_mode=ParseMode.HTML)

    with suppress(RPCError):
        await status_message.delete()


async def aexec(code: str, client: Client, message: Message):
    """Compile and await dynamic async function body for /eval."""
    namespace: dict = {}
    indented = "".join(f"\n    {line}" for line in code.split("\n"))
    exec(
        f"async def __aexec(client, message):{indented}",
        globals(),
        namespace,
    )
    return await namespace["__aexec"](client, message)


_TERM_TIMEOUT_SECONDS = 60
# sudo where a command starts: line start, or after ; & | ( ` $( and optional VAR=value prefixes.
_SUDO_WORD = re.compile(r"(?:^|[;&|(`\n])\s*(?:[A-Za-z_]\w*=\S*\s+)*sudo(?![\w-])")
_TERM_KILL_GRACE_SECONDS = 5


async def _stop_process_group(process) -> bool:
    """SIGTERM the command's process group (sudo relays it), then SIGKILL. True if it is gone."""
    if not hasattr(os, "killpg"):
        with suppress(ProcessLookupError, OSError):
            process.kill()
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with suppress(ProcessLookupError, OSError):
            os.killpg(process.pid, sig)
        # The shell may exit before its children, so wait on the whole group.
        if await _wait_group_gone(process.pid, _TERM_KILL_GRACE_SECONDS):
            break
    with suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=1)
    return not _group_has_live_process(process.pid)


async def _wait_group_gone(pgid: int, timeout: float) -> bool:
    """Poll until no live process is left in the group, or the timeout passes."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _group_has_live_process(pgid):
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.1)
    return True


def _group_has_live_process(pgid: int) -> bool:
    """True if a non-zombie process is still in the group (orphans may never be reaped here)."""
    try:
        stats = list(Path("/proc").glob("[0-9]*/stat"))
    except OSError:
        stats = []
    if not stats:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True  # EPERM: a root process from sudo is still in the group
        return True
    for stat in stats:
        with suppress(OSError, ValueError, IndexError):
            fields = stat.read_text().rsplit(")", 1)[1].split()
            if int(fields[2]) == pgid and fields[0] not in ("Z", "X"):
                return True
    return False


def _sudo_allowed() -> bool:
    """sudo in /term is opt-in; the Docker image sets ALLOW_SUDO=true."""
    return os.environ.get("ALLOW_SUDO", "").strip().lower() in ("1", "true", "yes", "on")


async def _send_term_output(message: Message, stdout_bytes: bytes, stderr_bytes: bytes) -> None:
    """Reply with a command's combined output: inline, as a file when too long, or "No Output"."""
    stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    combined_parts = [chunk for chunk in (stdout_text, stderr_text) if chunk]
    output = "\n".join(combined_parts)

    if not output:
        await message.reply_text("**Output:**\n`No Output`")
        return

    formatted_html = f"<b>Output:</b>\n<pre>{html.escape(output)}</pre>"
    if len(formatted_html) > 4096:
        with io.BytesIO(output.encode("utf-8")) as out_buf:
            out_buf.name = "output.txt"
            await message.reply_document(
                document=out_buf,
                caption="`Output file`",
            )
        return

    await message.reply_text(formatted_html, parse_mode=ParseMode.HTML)


@on_command("term", "termwait", only=OWNER_ONLY)
async def terminal(_client: Client, message: Message):
    """Execute shell command asynchronously (60s timeout for /term; unbounded for /termwait)."""
    raw_text = message.text or message.caption or ""
    parts = raw_text.split(None, 1)
    cmd_head = parts[0].split("@", 1)[0].lower() if parts else ""
    is_termwait = cmd_head.endswith("termwait")
    if len(parts) < 2 or not parts[1].strip():
        usage_cmd = "termwait" if is_termwait else "term"
        await message.reply_text(f"Usage: `/{usage_cmd} echo owo`")
        return

    command_str = parts[1].strip()
    if _SUDO_WORD.search(command_str) and not _sudo_allowed():
        await message.reply_text("sudo is off. Set `ALLOW_SUDO=true` in `.env` and restart to allow it.")
        return
    try:
        process = await asyncio.create_subprocess_shell(
            command_str,
            # No terminal to answer prompts: apt/dpkg must not ask, and sudo keeps this var.
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Own process group, so a timeout can stop the commands the shell started too.
            start_new_session=True,
        )
        try:
            if is_termwait:
                stdout_bytes, stderr_bytes = await process.communicate()
            else:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    process.communicate(), timeout=_TERM_TIMEOUT_SECONDS
                )
        except TimeoutError:
            stopped = await _stop_process_group(process)
            outcome = (
                "was terminated"
                if stopped
                else "was signalled, but part of it may still be running (check with <code>ps -ef</code>)"
            )
            await message.reply_text(
                f"<b>Timeout:</b> Command exceeded {_TERM_TIMEOUT_SECONDS}s and {outcome}. "
                "Use <code>/termwait</code> for commands without a timeout.",
                parse_mode=ParseMode.HTML,
            )
            return
    except Exception:
        error_trace = traceback.format_exc()
        await message.reply_text(
            f"<b>Error:</b>\n<pre>{html.escape(error_trace[:3900])}</pre>",
            parse_mode=ParseMode.HTML,
        )
        return

    await _send_term_output(message, stdout_bytes, stderr_bytes)


def _resolve_target_user_id(message: Message) -> int | None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1:
        token = parts[1].strip().split()[0]
        if token.lstrip("-").isdigit():
            return int(token)
    replied = message.reply_to_message
    if replied and replied.from_user:
        return replied.from_user.id
    return None


@on_command("ban", only=OWNER_ONLY, edited=False)
async def ban_user_cmd(_client: Client, message: Message):
    """Blacklist a user from using the bot by reply or user ID."""
    target_id = _resolve_target_user_id(message)
    if target_id is None:
        await message.reply_text("Reply to a user or provide a numeric user ID.")
        return
    if target_id in OWNER:
        await message.reply_text("Cannot ban an owner.")
        return
    await IGNORE.update_one(
        {"_id": target_id}, {"$setOnInsert": {"_id": target_id}}, upsert=True
    )
    invalidate_ignored_user_cache(target_id)
    await clog("ANIBOT", f"UserID: {target_id}", "BAN")
    await message.reply_text(f"Banned user `{target_id}`.")


@on_command("unban", only=OWNER_ONLY, edited=False)
async def unban_user_cmd(_client: Client, message: Message):
    """Remove a user from the bot blacklist by reply or user ID."""
    target_id = _resolve_target_user_id(message)
    if target_id is None:
        await message.reply_text("Reply to a user or provide a numeric user ID.")
        return
    res = await IGNORE.delete_one({"_id": target_id})
    invalidate_ignored_user_cache(target_id)
    if res.deleted_count:
        await clog("ANIBOT", f"UserID: {target_id}", "UNBAN")
        await message.reply_text(f"Unbanned user `{target_id}`.")
    else:
        await message.reply_text(f"User `{target_id}` was not banned.")


async def migrate_group_settings(old_id: int, new_id: int) -> int:
    """Move a group's stored settings from its old chat ID to its new one.

    The move is claimed first with a GROUP_MIGRATIONS entry keyed by the old ID, so
    when Telegram's two migrate messages arrive together only one handler moves the
    settings, and a later delivery can't bring back one an admin changed since.
    Each document is written under the new ID before the old one is deleted, so a
    failure part-way leaves a copy behind instead of losing it, and releases the
    claim so the next delivery finishes the move. A document already
    stored under the new ID wins. Returns how many documents were moved.
    """
    if old_id == new_id:
        return 0
    try:
        await GROUP_MIGRATIONS.insert_one(
            {"_id": old_id, "new_id": new_id, "created_at": datetime.now(UTC)}
        )
    except DuplicateKeyError:
        return 0
    moved = 0
    try:
        for collection in _GROUP_KEYED_COLLECTIONS:
            doc = await collection.find_one({"_id": old_id})
            if doc is None:
                continue
            fields = {key: value for key, value in doc.items() if key != "_id"}
            await collection.update_one(
                {"_id": new_id}, {"$setOnInsert": fields}, upsert=True
            )
            await collection.delete_one({"_id": old_id})
            moved += 1
    except Exception:
        # Release the claim so the other migrate message can finish the move. Only
        # documents not moved yet are still under the old ID, so nothing comes back.
        with suppress(Exception):
            await GROUP_MIGRATIONS.delete_one({"_id": old_id})
        raise
    finally:
        for chat_id in (old_id, new_id):
            invalidate_sfw_cache(chat_id)
            invalidate_spoiler_cache(chat_id)
            invalidate_disabled_cmds_cache(chat_id)
    return moved


# Telegram posts one service message in the old group (migrate_to_chat_id) and one
# in the new supergroup (migrate_from_chat_id). Either one is enough; the second
# finds nothing left to move, so the group is told about its new ID only once.
@anibot.on_message(filters.migrate_to_chat_id | filters.migrate_from_chat_id, group=-1)
async def group_migrated(client: Client, message: Message):
    """Carry /settings, disabled commands and feeds over when a group becomes a supergroup."""
    chat_id = chat_id_of(message)
    if message.migrate_to_chat_id:
        old_id, new_id = chat_id, message.migrate_to_chat_id
    else:
        old_id, new_id = message.migrate_from_chat_id or 0, chat_id
    moved = await migrate_group_settings(int(old_id), int(new_id))
    if moved:
        with suppress(RPCError):
            await client.send_message(
                int(new_id),
                f"This group was upgraded, so its ID changed from `{old_id}` to "
                f"`{new_id}`.\nIts /settings, disabled commands and feeds were moved over.",
            )
        await clog(
            "ANIBOT",
            f"Group upgraded to a supergroup\n\nOld ID: `{old_id}`\nNew ID: `{new_id}`\n"
            f"Moved {moved} settings entries",
            "GROUP_MIGRATED",
        )
