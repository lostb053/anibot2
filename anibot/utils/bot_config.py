"""Owner-managed settings kept in MongoDB (BOT_CONFIG collection).

Holds the git settings used by scripts/self_update.py (`/git`) and the user session
string made by `/generatesession`. Values here are secrets: never log them.
"""

from datetime import UTC, datetime

from .db import get_collection

BOT_CONFIG = get_collection("BOT_CONFIG")

GIT_DOC_ID = "git"  # must match scripts/self_update.py
USER_SESSION_DOC_ID = "user_session"


async def get_config(doc_id: str) -> dict:
    """Return the stored document without its `_id`, or an empty dict."""
    doc = await BOT_CONFIG.find_one({"_id": doc_id}) or {}
    return {key: value for key, value in doc.items() if key != "_id"}


async def set_config(doc_id: str, **fields) -> None:
    """Set fields on a config document, creating it when missing."""
    fields["updated_at"] = datetime.now(UTC)
    await BOT_CONFIG.update_one({"_id": doc_id}, {"$set": fields}, upsert=True)


async def unset_config(doc_id: str, *fields: str) -> None:
    """Remove fields from a config document, or the whole document when none are named."""
    if fields:
        await BOT_CONFIG.update_one({"_id": doc_id}, {"$unset": dict.fromkeys(fields, "")})
    else:
        await BOT_CONFIG.delete_one({"_id": doc_id})


async def get_stored_user_session() -> str:
    """The session string saved by /generatesession, or "" when there is none."""
    return str((await get_config(USER_SESSION_DOC_ID)).get("session") or "").strip()
