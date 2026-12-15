"""Owner-only /generatesession: log in a user account from the bot's private chat.

The session string is saved to MongoDB (BOT_CONFIG) and used on the next start in
place of USER_SESSION from .env. Phone, code and password messages are deleted as
soon as they are read, and none of them, nor the session string, is ever logged.
"""

import asyncio
import logging
import re
import time
from contextlib import suppress
from dataclasses import dataclass, field

from pyrogram import Client, filters
from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import (
    FloodWait,
    PasswordHashInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    PhoneNumberBanned,
    PhoneNumberInvalid,
    RPCError,
    SessionPasswordNeeded,
)
from pyrogram.types import Message

from .. import API_HASH, API_ID, TRIGGERS, anibot
from ..utils.bot_config import USER_SESSION_DOC_ID, get_config, set_config, unset_config
from ..utils.helper import OWNER_ONLY, PRIVATE_ONLY, on_command
from .gitpull import _UPDATE_LOCK

logger = logging.getLogger(__name__)

LOGIN_TIMEOUT = 300  # seconds a login may wait for the next answer

STEP_PHONE = "phone"
STEP_CODE = "code"
STEP_2FA = "two_step"

PROMPTS = {
    STEP_PHONE: (
        "<b>Generate a user session</b>\n\n"
        "Send the account's phone number in international format, like <code>+491701234567</code>.\n"
        "Send /cancel at any time to stop."
    ),
    STEP_CODE: (
        "Telegram sent a login code to that account.\n\n"
        "Send it <b>with spaces between the digits</b>, like <code>1 2 3 4 5</code>. "
        "Telegram cancels a code that is sent unchanged through a chat."
    ),
    STEP_2FA: "This account has two-step verification. Send its password.",
}


@dataclass
class LoginState:
    client: Client
    step: str = STEP_PHONE
    phone: str = ""
    phone_code_hash: str = ""
    expires: float = field(default_factory=lambda: time.monotonic() + LOGIN_TIMEOUT)
    expiry_task: asyncio.Task | None = None
    committing: bool = False  # set once the session is being saved; /cancel can no longer stop it
    # Pyrogram runs handlers concurrently: one answer at a time per login.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_LOGINS: dict[int, LoginState] = {}


def clean_code(text: str) -> str:
    """Keep only the digits, so `1 2 3 4 5` and `1-2-3-4-5` both become `12345`."""
    return re.sub(r"\D", "", text or "")


def clean_phone(text: str) -> str:
    """Strip spaces, dashes and brackets; keep a leading + and digits."""
    digits = re.sub(r"\D", "", text or "")
    return f"+{digits}" if digits else ""


def _is_cancel(text: str) -> bool:
    return any(text.strip().lower().split("@")[0] == f"{prefix}cancel" for prefix in TRIGGERS)


def _make_login_client() -> Client:
    return Client(
        "generatesession",
        api_id=API_ID,
        api_hash=API_HASH,
        in_memory=True,
        no_updates=True,
    )


async def _end_login(user_id: int, expected: LoginState | None = None) -> None:
    """Forget the login and disconnect its temporary client.

    With `expected`, only that login is ended: a newer /generatesession that replaced it
    in the meantime stays untouched.
    """
    state: LoginState | None
    if expected is not None and _LOGINS.get(user_id) is not expected:
        state = expected
    else:
        state = _LOGINS.pop(user_id, None)
    if state is None:
        return
    if state.expiry_task is not None and state.expiry_task is not asyncio.current_task():
        state.expiry_task.cancel()
    with suppress(Exception):
        await state.client.disconnect()


async def _expire_login(user_id: int, state: LoginState) -> None:
    while True:
        remaining = state.expires - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(remaining)
    if _LOGINS.get(user_id) is state and not state.committing:
        await _end_login(user_id)
        with suppress(RPCError):
            await anibot.send_message(user_id, "Session login timed out. Send /generatesession to start again.")


def _in_login(_, __, message: Message) -> bool:
    user = getattr(message, "from_user", None)
    return bool(user and user.id in _LOGINS and message.chat and message.chat.type == ChatType.PRIVATE)


login_reply_filter = filters.create(_in_login)
_START_LOCK = asyncio.Lock()


async def _status_text() -> str:
    stored = await get_config(USER_SESSION_DOC_ID)
    if not stored.get("session"):
        return "No stored session. The bot uses USER_SESSION from .env, if set."
    who = stored.get("account") or "unknown account"
    saved = stored.get("updated_at")
    when = f" (saved {saved:%Y-%m-%d %H:%M} UTC)" if saved else ""
    return f"Stored session for {who}{when}. It is used in place of USER_SESSION from .env."


@on_command("generatesession", only=OWNER_ONLY & PRIVATE_ONLY, edited=False)
async def generatesession_cmd(_client: Client, message: Message):
    """Start the login conversation, or show / clear the stored session."""
    user_id = message.from_user.id
    arg = ((message.text or "").split(maxsplit=1) + [""])[1].strip().lower()
    if arg == "status":
        await message.reply_text(await _status_text())
        return
    if arg == "clear":
        await unset_config(USER_SESSION_DOC_ID)
        # The restart is what drops the old client, so a failed reply must not skip it.
        with suppress(RPCError):
            await message.reply_text("Stored session removed. Restarting; the bot now uses USER_SESSION from .env, if set.")
        await _restart()
        return
    # One start at a time, so two quick /generatesession calls can't leave an orphaned client.
    async with _START_LOCK:
        current = _LOGINS.get(user_id)
        if current is not None and current.committing:
            await message.reply_text("A session is being saved right now; try again in a moment.")
            return
        await _end_login(user_id)
        login_client = _make_login_client()
        try:
            await login_client.connect()
        except Exception as exc:
            with suppress(Exception):
                await login_client.disconnect()
            await message.reply_text(f"Could not connect to Telegram: {type(exc).__name__}")
            return
        state = LoginState(client=login_client)
        _LOGINS[user_id] = state
        state.expiry_task = asyncio.create_task(_expire_login(user_id, state))
    await message.reply_text(PROMPTS[STEP_PHONE], parse_mode=ParseMode.HTML)


async def _handle_phone(message: Message, state: LoginState, text: str) -> None:
    phone = clean_phone(text)
    if len(phone) < 8:
        await message.reply_text("That does not look like a phone number. Try again, or /cancel.")
        return
    try:
        sent = await state.client.send_code(phone)
    except PhoneNumberInvalid:
        await message.reply_text("Telegram says that phone number is invalid. Try again, or /cancel.")
        return
    except PhoneNumberBanned:
        await _end_login(message.from_user.id, state)
        await message.reply_text("Telegram says that number is banned. Login stopped.")
        return
    state.phone = phone
    state.phone_code_hash = sent.phone_code_hash
    state.step = STEP_CODE
    await message.reply_text(PROMPTS[STEP_CODE], parse_mode=ParseMode.HTML)


async def _handle_code(message: Message, state: LoginState, text: str) -> bool:
    """Returns True once logged in."""
    code = clean_code(text)
    if not code:
        await message.reply_text("Send the digits of the code, with spaces between them.")
        return False
    try:
        result = await state.client.sign_in(state.phone, state.phone_code_hash, code)
    except SessionPasswordNeeded:
        state.step = STEP_2FA
        await message.reply_text(PROMPTS[STEP_2FA])
        return False
    except PhoneCodeInvalid:
        await message.reply_text("That code is wrong. Send it again with spaces, or /cancel.")
        return False
    except PhoneCodeExpired:
        await _end_login(message.from_user.id, state)
        await message.reply_text(
            "That code expired. If you sent it without spaces, Telegram cancelled it. "
            "Send /generatesession to get a new one."
        )
        return False
    if result is False or not hasattr(result, "id"):
        await _end_login(message.from_user.id, state)
        await message.reply_text("That number has no Telegram account. Login stopped.")
        return False
    return True


async def _handle_password(message: Message, state: LoginState, text: str) -> bool:
    try:
        await state.client.check_password(text)
    except PasswordHashInvalid:
        await message.reply_text("Wrong password. Try again, or /cancel.")
        return False
    return True


async def _save_session(message: Message, state: LoginState) -> None:
    # /cancel may have run while Telegram was checking the code or password. No await
    # between this check and `committing`, so cancel and save cannot both win.
    if _LOGINS.get(message.from_user.id) is not state:
        with suppress(Exception):
            await state.client.disconnect()
        return
    state.committing = True
    if state.expiry_task is not None:
        state.expiry_task.cancel()
    me = await state.client.get_me()
    session_string = await state.client.export_session_string()
    account = f"@{me.username}" if getattr(me, "username", None) else f"id {me.id}"
    await set_config(USER_SESSION_DOC_ID, session=session_string, account=account, user_id=me.id)
    await _end_login(message.from_user.id, state)
    logger.info("Stored a new user session from /generatesession.")
    # The session is saved: a failed reply must not skip the restart that starts using it.
    with suppress(RPCError):
        await message.reply_text(
            f"Logged in as {account} and saved the session. Restarting now to start using it...\n"
            "/generatesession status shows it, /generatesession clear removes it."
        )
    await _restart()


async def _restart() -> None:
    """Restart so the user client and the jobs that need it start with the new session."""
    # Share the update lock so a session restart never races /restart or a self-update.
    async with _UPDATE_LOCK:
        try:
            await anibot.restart_hanabi()
        except Exception:
            logger.exception("Restart after a session change failed")


async def _cancel_login(message: Message, user_id: int, state: LoginState) -> None:
    """Answer /cancel: end the login, unless the session is already being saved."""
    if state.committing:
        await message.reply_text("Too late to cancel: the session is already being saved.")
        return
    await _end_login(user_id, state)
    await message.reply_text("Session login cancelled.")


async def _delete_answer(message: Message, user_id: int, state: LoginState) -> bool:
    """Delete the owner's answer; if that fails, stop the login and say so. True if deleted."""
    try:
        await message.delete()
    except Exception:
        await _end_login(user_id, state)
        await message.reply_text(
            "I could not delete your last message, so I stopped the login. Delete it yourself, "
            "and if it was the password, consider changing it."
        )
        return False
    return True


async def _advance_login(message: Message, state: LoginState, text: str) -> None:
    """Handle the answer for the current step, saving the session once logged in."""
    if state.step == STEP_PHONE:
        await _handle_phone(message, state, text)
    elif state.step == STEP_CODE:
        if await _handle_code(message, state, text):
            await _save_session(message, state)
    elif state.step == STEP_2FA and await _handle_password(message, state, message.text or ""):
        await _save_session(message, state)


async def _run_login_step(message: Message, user_id: int, state: LoginState, text: str) -> None:
    """Run one login step; any Telegram, network or database error stops the login."""
    try:
        await _advance_login(message, state, text)
    except FloodWait as exc:
        await _end_login(user_id, state)
        await message.reply_text(f"Telegram asks to wait {exc.value} seconds before trying again. Login stopped.")
    except RPCError as exc:
        await _end_login(user_id, state)
        await message.reply_text(f"Login failed: {type(exc).__name__}. Send /generatesession to try again.")
    except Exception as exc:
        # Network or database trouble: never log the message text, only the error type.
        logger.warning("Session login failed: %s", type(exc).__name__)
        await _end_login(user_id, state)
        await message.reply_text("Login failed. Send /generatesession to try again.")


def _lets_other_handler_run(text: str, state: LoginState) -> bool:
    """Another command was sent: let its own handler run. A password may start with / or !."""
    return text.startswith(tuple(TRIGGERS)) and state.step != STEP_2FA


async def _take_answer(message: Message, user_id: int, state: LoginState, text: str) -> None:
    """Delete the secret answer, then run the login step it answers (if the login still waits)."""
    # Secrets: delete the answer before doing anything else with it.
    if not await _delete_answer(message, user_id, state):
        return
    state.expires = time.monotonic() + LOGIN_TIMEOUT
    async with state.lock:
        # The login may have been cancelled, replaced or saved while this answer waited.
        if _LOGINS.get(user_id) is state and not state.committing:
            await _run_login_step(message, user_id, state, text)


@anibot.on_message(login_reply_filter & OWNER_ONLY & filters.text, group=-1)
async def login_reply(_client: Client, message: Message):
    """Read the owner's answers while a /generatesession login is running."""
    user_id = message.from_user.id
    state = _LOGINS.get(user_id)
    text = (message.text or "").strip()
    if state is None:
        return
    if _is_cancel(text):
        await _cancel_login(message, user_id, state)
    elif _lets_other_handler_run(text, state):
        return
    else:
        await _take_answer(message, user_id, state, text)
    message.stop_propagation()
