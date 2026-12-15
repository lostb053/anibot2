"""Connected channels and groups (`/connect`, `/disconnect`, `/connected`)."""

import html
import re
from typing import Any

from pyrogram import Client
from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import Message

from .. import HELP_DICT, OWNER
from ..utils import rich
from ..utils.helper import (
    CONNECTED_CHANNELS,
    chunk_lines,
    on_command,
)
from ..utils.tg import reply_chunks
from .bot import _is_chat_owner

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
