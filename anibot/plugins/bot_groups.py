"""Group command enable/disable toggles (`/disable`, `/enable`, `/disabled`)."""

from pyrogram import Client
from pyrogram.types import Message

from ..utils.helper import (
    DISABLED_CMDS,
    NOT_PRIVATE,
    chat_id_of,
    invalidate_disabled_cmds_cache,
    on_command,
)
from ..utils.tg import reply_temp
from .bot import _is_chat_admin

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
