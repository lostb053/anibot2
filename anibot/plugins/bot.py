"""Bot entry commands (/start, deep-link routing, /app, /ping, /feedback) and chat permission helpers."""

import html
import re
import time
from datetime import UTC, datetime

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    WebAppInfo,
)

from .. import BOT_NAME, OWNER, SUPPORT_CHAT, WEBAPP_URL
from ..utils import rich
from ..utils.buttons import get_btns
from ..utils.data_parser import (
    card_extras_for,
    get_additional_info,
    get_anime,
    get_recommendations,
    get_watch_links,
    is_adult_card_image,
)
from ..utils.db import get_collection
from ..utils.helper import (
    AUTH_USERS,
    GROUPS,
    PRIVATE_ONLY,
    chat_id_of,
    clog,
    is_int_text,
    nsfw_spoiler,
    on_command,
)
from ..utils.tg import send_photo_or_fallback
from .anilist_auth import auth_link_cmd, code_cmd, logout_cmd
from .bot_help import _send_help

USERS = get_collection("USERS")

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
ADMINISTRATOR = ChatMemberStatus.ADMINISTRATOR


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


async def _start_auth(client: Client, message: Message) -> None:
    # /start already passed the ban and spam checks: run the body directly so
    # this one message is not counted twice.
    await auth_link_cmd.__wrapped__(client, message)


async def _start_logout(client: Client, message: Message) -> None:
    await logout_cmd.__wrapped__(client, message)


async def _start_webapp(_client: Client, message: Message) -> None:
    await _send_webapp_button(message)


async def _start_help(client: Client, message: Message) -> None:
    await _send_help(client, message)


# `/start <payload>` deep links that take no argument.
_START_PAYLOADS = {
    "help": _start_help,
    "app": _start_webapp,
    "auth": _start_auth,
    "logout": _start_logout,
}


async def _start_description(client: Client, message: Message, user_id: int, parts: list[str]) -> bool:
    """`des_<type>_<id>[_<mode>]`: the description (or another detail) of a media card."""
    if len(parts) < 3 or not is_int_text(parts[2]):
        return False
    req_mode = parts[3] if len(parts) > 3 else "desc"
    info_result = await get_additional_info(parts[2], parts[1], req_mode)
    await _send_info_result(
        client, message, user_id, info_result, "No description available!!!"
    )
    return True


async def _start_by_id(client: Client, message: Message, user_id: int, parts: list[str]) -> bool:
    """`<kind>_<id>` links handled by `_START_ID_HANDLERS`."""
    handler = _START_ID_HANDLERS.get(parts[0])
    if handler and len(parts) >= 2 and is_int_text(parts[1]):
        await handler(client, message, user_id, parts[1])
        return True
    return False


async def _handle_start_deeplink(
    client: Client, message: Message, user_id: int, payload: str
) -> bool:
    """Process `/start <payload>` deep links in private chats. Returns True if handled."""
    simple = _START_PAYLOADS.get(payload)
    if simple:
        await simple(client, message)
        return True
    if payload.startswith("code_"):
        await _start_code_link(message, user_id, payload.split("_", 1)[1])
        return True

    parts = payload.split("_")
    if parts[0] == "des":
        return await _start_description(client, message, user_id, parts)
    return await _start_by_id(client, message, user_id, parts)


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


async def _start_private(client: Client, message: Message, user_id: int) -> None:
    """/start in a private chat: register the user, follow a deep link, or greet."""
    if user_id not in OWNER and not await USERS.find_one({"id": user_id}):
        await _register_new_user(message, user_id)

    tokens = (message.text or message.caption or "").split(None, 1)
    if len(tokens) > 1 and await _handle_start_deeplink(client, message, user_id, tokens[1].split()[0]):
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


@on_command("start")
async def start_(client: Client, message: Message):
    """Handle /start in private chats (including deep links) and groups."""
    chat_id = chat_id_of(message)
    is_private = message.chat.type == ChatType.PRIVATE
    user_id = message.from_user.id if message.from_user else 0

    if is_private and user_id:
        await _start_private(client, message, user_id)
        return
    if not await GROUPS.find_one({"_id": chat_id}):
        await _register_new_group(message, chat_id)
    await message.reply_text("Bot seems online!!!")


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
