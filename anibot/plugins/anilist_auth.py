"""AniList OAuth authorization, code exchange, confirmation callbacks, and /logout."""

import html
import secrets
from datetime import UTC, datetime
from typing import Any

import aiohttp
from pyrogram import Client, filters
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .. import (
    ANILIST_CLIENT,
    ANILIST_PIN_REDIRECT_URL,
    ANILIST_REDIRECT_URL,
    ANILIST_SECRET,
    TRIGGERS,
    anibot,
    get_session,
)
from ..utils.helper import (
    AUTH_USERS,
    callback_text,
    chat_id_of,
    control_user,
    create_oauth_state,
    on_button,
    on_command,
)
from ..utils.tg import edit_text_safe
from .anilist_common import (
    _JSON_HEADERS,
    OAUTH_PENDING_LINKS,
    _build_start_link_markup,
    _is_user_authorized,
)

_ALREADY_LINKED_TEXT = "Please /logout first to connect a different account with /auth"
_VIEWER_PROFILE_QUERY = "query { Viewer { name siteUrl } }"
_PENDING_LINK_TTL_SECONDS = 600


@on_command("auth")
async def auth_link_cmd(_client: Client, message: Message):
    """Send AniList OAuth authorization link in PM or redirect from groups."""
    user_id = message.from_user.id if message.from_user else 0
    if user_id and await _is_user_authorized(user_id):
        await message.reply_text(_ALREADY_LINKED_TEXT)
        return
    if message.chat.id == user_id and user_id != 0:
        oauth_state = await create_oauth_state(user_id)
        oauth_url = (
            "https://anilist.co/api/v2/oauth/authorize"
            f"?client_id={ANILIST_CLIENT}"
            f"&redirect_uri={ANILIST_REDIRECT_URL}"
            "&response_type=code"
            f"&state={oauth_state}"
        )
        text = "Click the below button to authorize yourself"
        if ANILIST_REDIRECT_URL == ANILIST_PIN_REDIRECT_URL:
            text += (
                "\n\nAniList will then show you a code. Copy it and send it here as "
                f"<code>{html.escape(TRIGGERS[0])}code your-code</code>."
            )
        await message.reply_text(
            text=text,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(text="Authorize", url=oauth_url)]]
            ),
        )
    else:
        await message.reply_text(
            "Go to bot pm to authorize yourself!!!",
            reply_markup=_build_start_link_markup("auth", "Auth"),
        )


# Not `on_command`: /code has never matched the `/code@BotName` form, and the
# pasted AniList code should stay in a private chat anyway.
_CODE_FLT = filters.private & filters.command("code", prefixes=TRIGGERS)


@anibot.on_message(_CODE_FLT)
@anibot.on_edited_message(_CODE_FLT)
@control_user
async def man_code_cmd(_client: Client, message: Message):
    """Exchange manual AniList OAuth authorization code in private chat."""
    raw_text = message.text or message.caption or ""
    parts = raw_text.split(" ", 1)
    if len(parts) == 1 or not parts[1].strip():
        await message.reply_text(
            "Send the code you obtained from website along with the cmd"
        )
        return
    manual_code = parts[1].strip()
    callback_doc = await AUTH_USERS.find_one({"code": manual_code, "id": "pending"})
    if callback_doc and message.from_user and callback_doc.get("owner") != message.from_user.id:
        # A code the callback server received belongs to whoever ran /auth.
        await message.reply_text(
            "This login code was started from a different Telegram account.\n"
            "Send /auth here to link your own AniList account."
        )
        return
    await code_cmd(manual_code, message)


async def code_cmd(code: str, message: Message):
    """Exchange an AniList OAuth authorization `code` for a bearer access token."""
    if not message.from_user:
        return
    clean_code = code.strip()
    try:
        await _exchange_oauth_code(clean_code, message.from_user.id, message)
    finally:
        # OAuth codes are single-use: always drop the pending callback record.
        await AUTH_USERS.find_one_and_delete({"code": clean_code, "id": "pending"})


async def _exchange_oauth_code(clean_code: str, user_id: int, message: Message) -> None:
    """Swap an AniList authorization code for a token and store it for user_id."""
    if await _is_user_authorized(user_id):
        await message.reply_text(_ALREADY_LINKED_TEXT)
        return

    headers = dict(_JSON_HEADERS)
    payload = {
        "grant_type": "authorization_code",
        "client_id": ANILIST_CLIENT,
        "client_secret": ANILIST_SECRET,
        "redirect_uri": ANILIST_REDIRECT_URL,
        "code": clean_code,
    }
    response_data: dict[str, Any] = {}
    try:
        http_session = await get_session()
        async with http_session.post(
            "https://anilist.co/api/v2/oauth/token",
            headers=headers,
            json=payload,
        ) as resp:
            response_data = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError, TypeError):
        response_data = {}

    access_token = response_data.get("access_token") if isinstance(response_data, dict) else None
    profile = await _fetch_viewer_profile(access_token) if access_token else None
    if not profile:
        await message.reply_text(
            "Please retry authorization process!!!\n"
            "Something unexpected happened"
        )
        return

    # Ask before saving: whoever approved on AniList might not be this Telegram user.
    # Drop any earlier unconfirmed prompt for this user so only one stays active.
    await OAUTH_PENDING_LINKS.delete_many({"user": user_id})
    link_key = secrets.token_hex(6)
    await OAUTH_PENDING_LINKS.insert_one(
        {
            "_id": link_key,
            "user": user_id,
            "token": access_token,
            "name": profile["name"],
            "created_at": datetime.now(UTC),
        }
    )
    await message.reply_text(
        f"Link AniList account **{profile['name']}** to this Telegram account?\n"
        f"{profile.get('siteUrl') or ''}\n\n"
        "If this isn't your AniList account, tap Cancel.",
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("Confirm", callback_data=f"authok_{link_key}_{user_id}"),
                InlineKeyboardButton("Cancel", callback_data=f"authno_{link_key}_{user_id}"),
            ]]
        ),
    )


async def _fetch_viewer_profile(access_token: str) -> dict | None:
    """Return the AniList Viewer's {name, siteUrl} for access_token, or None on failure."""
    try:
        http_session = await get_session()
        async with http_session.post(
            "https://graphql.anilist.co",
            json={"query": _VIEWER_PROFILE_QUERY},
            headers={
                "Authorization": f"Bearer {access_token}",
                **_JSON_HEADERS,
            },
        ) as resp:
            data = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError, TypeError):
        return None
    viewer = ((data or {}).get("data") or {}).get("Viewer") if isinstance(data, dict) else None
    if isinstance(viewer, dict) and viewer.get("name"):
        return viewer
    return None


@on_button(r"^auth(ok|no)_(.*)")
async def auth_confirm_btn(_client: Client, cq: CallbackQuery):
    """Save (Confirm) or discard (Cancel) a pending AniList account link."""
    parts = callback_text(cq).split("_")
    if len(parts) != 3:
        return await cq.answer("Invalid callback data.", show_alert=True)
    action, link_key = parts[0], parts[1]
    # Bind to the clicker too: bot owners pass check_user for any button.
    pending = await OAUTH_PENDING_LINKS.find_one_and_delete(
        {"_id": link_key, "user": cq.from_user.id}
    )
    if not pending or _is_pending_link_stale(pending):
        await edit_text_safe(cq, "This link request expired. Send /auth to start again.")
        return await cq.answer()
    if action == "authno":
        await edit_text_safe(cq, "Cancelled. No AniList account was linked.")
        return await cq.answer()
    # Atomically insert only if no account is linked yet, so concurrent or older
    # confirmation prompts cannot silently overwrite an existing link.
    result = await AUTH_USERS.update_one(
        {"id": pending["user"]},
        {"$setOnInsert": {"id": pending["user"], "token": pending["token"]}},
        upsert=True,
    )
    if getattr(result, "upserted_id", None) is None:
        await edit_text_safe(cq, _ALREADY_LINKED_TEXT)
        return await cq.answer()
    await edit_text_safe(cq, f"Linked AniList account **{pending.get('name', '')}**.")
    await cq.answer("Authorization successful!")


def _is_pending_link_stale(pending: dict) -> bool:
    """Return True if a pending AniList link is older than its 10-minute lifetime."""
    created_at = pending.get("created_at")
    if not isinstance(created_at, datetime):
        return True
    if created_at.tzinfo is None:  # PyMongo returns naive UTC datetimes by default
        created_at = created_at.replace(tzinfo=UTC)
    return (datetime.now(UTC) - created_at).total_seconds() > _PENDING_LINK_TTL_SECONDS


@on_command("logout")
async def logout_cmd(_client: Client, message: Message):
    """Unlink the user's AniList OAuth token in PM."""
    user_id = message.from_user.id if message.from_user else 0
    chat_id = chat_id_of(message)
    if chat_id == user_id and user_id != 0:
        if await _is_user_authorized(user_id):
            await AUTH_USERS.find_one_and_delete({"id": user_id})
            await message.reply_text("Logged out!!!")
        else:
            await message.reply_text("You are not authorized to begin with!!!")
    else:
        await message.reply_text(
            "Send this cmd in pm!!!",
            reply_markup=_build_start_link_markup("logout", "Logout"),
        )
