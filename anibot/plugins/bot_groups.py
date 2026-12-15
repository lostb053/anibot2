"""Group command toggles, connected channels, forum feed topics, and supergroup migration."""

import html
import re
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from pymongo.errors import DuplicateKeyError
from pyrogram import Client, filters
from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import Message

from .. import HELP_DICT, OWNER, anibot
from ..utils import rich
from ..utils.db import get_collection
from ..utils.helper import (
    CONNECTED_CHANNELS,
    DISABLED_CMDS,
    GROUPS,
    NOT_PRIVATE,
    NSFW_UNSPOILED_GROUPS,
    SFW_GROUPS,
    chat_id_of,
    chunk_lines,
    clog,
    forget_known_group,
    get_thread_id,
    invalidate_disabled_cmds_cache,
    invalidate_sfw_cache,
    invalidate_spoiler_cache,
    on_command,
)
from ..utils.tg import reply_chunks, reply_temp
from .bot import _is_chat_admin, _is_chat_owner
from .livechartme import (
    AIRING_GROUPS,
    CRUNCHY_GROUPS,
    HEADLINES_GROUPS,
    MAL_HEADLINES_GROUPS,
    TOPIC_GROUPS,
    note_topic_change,
)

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


def _toggle_request(message: Message) -> tuple[bool, list[str]]:
    """(is /enable, the commands named after it, de-duplicated and lower-cased)."""
    parts = (message.text or message.caption or "").split(None, 1)
    is_enable = "enable" in parts[0].lower()
    requested = parts[1].lower().split() if len(parts) == 2 else []
    return is_enable, list(dict.fromkeys(requested))


async def _first_toggle(
    message: Message, chat_id: int | None, is_enable: bool, requested_cmds: list[str]
) -> None:
    """Handle /enable or /disable in a chat that has no disabled commands yet."""
    if is_enable:
        await reply_temp(message, "Command already enabled!!!")
        return
    await DISABLED_CMDS.insert_one({"_id": chat_id, "cmd_list": " ".join(requested_cmds)})
    invalidate_disabled_cmds_cache(chat_id)
    await reply_temp(message, "Command disabled!!!")


@on_command("disable", "enable", only=NOT_PRIVATE)
async def toggle_command_cmd(client: Client, message: Message):
    """Enable or disable specific bot commands in a group chat."""
    chat_id = chat_id_of(message)
    if not await _is_chat_admin(client, chat_id, message):
        return

    is_enable, requested_cmds = _toggle_request(message)
    if not requested_cmds:
        action_word = "enabled" if is_enable else "disabled"
        await reply_temp(message, f"No command specified to be {action_word}!!!")
        return
    if not set(requested_cmds).issubset(CMD):
        await message.reply_text("Hee, is that a command?!")
        return

    disabled_doc = await DISABLED_CMDS.find_one({"_id": chat_id})
    if disabled_doc is None:
        await _first_toggle(message, chat_id, is_enable, requested_cmds)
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
            # Marker collections hold `{"_id": chat_id}` only; an empty $setOnInsert
            # is rejected by MongoDB before 5.0, so fall back to setting the ID.
            fields = {key: value for key, value in doc.items() if key != "_id"}
            await collection.update_one(
                {"_id": new_id},
                {"$setOnInsert": fields or {"_id": new_id}},
                upsert=True,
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
        forget_known_group(old_id)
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
