"""Forum feed topic binding (`/settopic`) and supergroup settings migration."""

from contextlib import suppress
from datetime import UTC, datetime

from pymongo.errors import DuplicateKeyError
from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import Message

from .. import anibot
from ..utils.db import get_collection
from ..utils.helper import (
    DISABLED_CMDS,
    GROUPS,
    NOT_PRIVATE,
    NSFW_UNSPOILED_GROUPS,
    SFW_GROUPS,
    chat_id_of,
    clog,
    forget_known_group,
    get_thread_id,
    invalidate_disabled_cmds_cache,
    invalidate_sfw_cache,
    invalidate_spoiler_cache,
    on_command,
)
from .bot import _is_chat_admin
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
