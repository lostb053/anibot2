"""Callback decorator (`check_user`) and handler registration shortcuts (`on_command`, `on_button`)."""

from functools import wraps
from typing import cast

from pyrogram import filters
from pyrogram.types import CallbackQuery

from ... import BOT_NAME, OWNER, TRIGGERS, anibot
from ._commands import control_user
from ._execution import _answer_quietly, _execute_with_retry, _record_spam_and_check_ban
from ._format import callback_text
from ._guards import get_user_from_channel, is_user_ignored


async def _run_callback(
    func, cq: CallbackQuery, log_tag: str, client=None
) -> None:
    """Run a callback handler with retry and error reporting.

    Only the trace.moe button gets the replied-to media attached to error reports,
    because that media is the input the handler failed on.
    """
    active_client = client if client is not None else anibot
    reply_msg = (
        cq.message.reply_to_message
        if func.__name__ == "tracemoe_btn" and cq.message
        else None
    )
    await _execute_with_retry(
        lambda: func(active_client, cq),
        f"Callback:\n{callback_text(cq)}",
        log_tag,
        cq=cq,
        replied=reply_msg,
    )


def _callback_owner(cb_data: str, user_id: int) -> tuple[str, bool, bool]:
    """(owner token, pressed by its owner, token is a chat ID) for a callback_data.

    Every callback_data ends in `_<id of who asked>`. A user ID only lets that
    user press it; a chat ID (negative: channels, supergroups and basic
    groups) lets whoever /connect-ed that chat.
    """
    owner_token = cb_data.rsplit("_", 1)[-1] if "_" in cb_data else ""
    is_numeric_token = bool(owner_token) and owner_token.removeprefix("-").isdigit()
    is_channel_query = is_numeric_token and owner_token.startswith("-")
    is_owner = user_id in OWNER or (is_numeric_token and user_id == int(owner_token))
    return owner_token, is_owner, is_channel_query


async def _non_owner_may_press(
    cq: CallbackQuery, user_id: int, owner_token: str, is_channel_query: bool
) -> bool:
    """A non-owner may press only a chat's buttons, and only if they /connect-ed that chat."""
    if not is_channel_query:
        await _answer_quietly(cq, "Not your query!!!", show_alert=True, what="non-owner")
        return False
    if await get_user_from_channel(owner_token) != user_id:
        await _answer_quietly(
            cq,
            "No one can click buttons on queries made by "
            "channels unless connected with /connect!!!",
            show_alert=True,
            what="channel",
        )
        return False
    return True


async def _callback_spam_blocked(cq: CallbackQuery, user_id: int) -> bool:
    """Count the press toward spam limits; warn, or answer and return True once banned."""
    spam_state = await _record_spam_and_check_ban(user_id)
    if spam_state == "warn":
        await _answer_quietly(
            cq, "Stop spamming bot!!!\nElse you will be blacklisted", show_alert=False, what="spam warning"
        )
    elif spam_state == "ban":
        await _answer_quietly(cq, "You have been blacklisted for spamming!", show_alert=True, what="spam ban")
        return True
    return False


def check_user(func):
    """Enforce callback ownership, connected-channel access, ban/spam checks, and retries."""
    @wraps(func)
    async def wrapper(client, cq: CallbackQuery):
        if not cq.from_user:
            return
        user_id = cq.from_user.id
        if await is_user_ignored(user_id):
            return
        owner_token, is_owner, is_channel_query = _callback_owner(callback_text(cq), user_id)
        if not is_owner and not await _non_owner_may_press(cq, user_id, owner_token, is_channel_query):
            return
        if user_id not in OWNER and await _callback_spam_blocked(cq, user_id):
            return
        await _run_callback(
            func,
            cq,
            "CALLBACK" if is_owner else "CALLBACK_ANON",
            client=client,
        )

    return wrapper


# ---------------------------------------------------------------------------
# Handler registration shortcuts
# ---------------------------------------------------------------------------

# Chat/user restrictions for `on_command(..., only=...)`.
OWNER_ONLY = filters.user(cast(list[int | str], OWNER))
PRIVATE_ONLY = filters.private
NOT_PRIVATE = ~filters.private  # groups, supergroups and channels


def command_filter(*names: str):
    """Match `/name` and `/name@BotName` for every name, under any of TRIGGERS."""
    variants: list[str] = []
    for name in names:
        variants.append(name)
        if BOT_NAME:
            variants.append(f"{name}{BOT_NAME}")
    return filters.command(variants, prefixes=TRIGGERS)


def on_command(*names: str, only=None, edited: bool = True):
    """Register a command handler behind `control_user`.

    Replaces the usual four-line stack::

        @anibot.on_message(flt)
        @anibot.on_edited_message(flt)
        @control_user
        async def handler(client, message): ...

    with ``@on_command("name")``. `only` is ANDed in front of the command filter
    (e.g. OWNER_ONLY, NOT_PRIVATE). Edited messages re-run the command unless
    `edited=False`. Disabled-command, ban and spam checks all live in
    `control_user`, so handlers need not repeat them. The guarded function is
    returned, so `handler.__wrapped__` still reaches the undecorated body.
    """
    flt = command_filter(*names)
    if only is not None:
        flt = only & flt

    def decorator(func):
        guarded = control_user(func)
        anibot.on_message(flt)(guarded)
        if edited:
            anibot.on_edited_message(flt)(guarded)
        return guarded

    return decorator


def on_button(pattern: str):
    """Register a callback-query handler for `pattern` behind `check_user`.

    Shorthand for ``@anibot.on_callback_query(filters.regex(pattern))`` followed
    by ``@check_user`` (button ownership, connected channels, bans, spam).
    """

    def decorator(func):
        guarded = check_user(func)
        anibot.on_callback_query(filters.regex(pattern=pattern))(guarded)
        return guarded

    return decorator
