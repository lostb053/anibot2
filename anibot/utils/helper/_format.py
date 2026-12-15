"""Pure text, time, date, ID, and Telegram update-parsing helpers."""

import logging
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from pyrogram.types import Message

from ... import TRIGGERS

logger = logging.getLogger(__name__)

_MAX_TG_TEXT_LEN = 4096
LISTING_CHAR_BUDGET = 3800  # leaves room under Telegram's 4096-character limit
_MAX_CALLBACK_BYTES = 64

_COUNTRY_FLAGS = {
    "JP": "\U0001F1EF\U0001F1F5",
    "CN": "\U0001F1E8\U0001F1F3",
    "KR": "\U0001F1F0\U0001F1F7",
    "TW": "\U0001F1F9\U0001F1FC",
}

_DAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
_SEASONS = ("WINTER", "SPRING", "SUMMER", "FALL")


def truncate_text(text: str, limit: int = _MAX_TG_TEXT_LEN) -> str:
    """Truncate text cleanly to fit Telegram message limits."""
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 3)] + "..."


def chunk_lines(
    lines: list[str], budget: int = LISTING_CHAR_BUDGET, sep: str = "\n"
) -> list[str]:
    """Join `lines` with `sep` into messages of at most `budget` characters each.

    Items are never split, so one item longer than `budget` gets a message of its own.
    """
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        if current and size + len(sep) + len(line) > budget:
            chunks.append(sep.join(current))
            current, size = [], 0
        size += len(line) + (len(sep) if current else 0)
        current.append(line)
    if current:
        chunks.append(sep.join(current))
    return chunks


def is_int_text(text: str, signed: bool = False) -> bool:
    """True when int() takes `text`: ASCII digits, after one leading "-" when `signed`.

    str.isdigit() alone also passes superscripts such as "²", which int() rejects.
    """
    body = text.removeprefix("-") if signed else text
    return body.isascii() and body.isdigit()


def chat_id_of(message: Any) -> int:
    """`message.chat.id`: Telegram always sends it, kurigram only types it as optional."""
    return cast(int, message.chat.id)


def callback_chat_id(cq: Any) -> int:
    """Chat of a callback's message, or the presser's id for inline-message callbacks."""
    return chat_id_of(cq.message) if cq.message else cq.from_user.id


def callback_text(cq: Any) -> str:
    """A callback query's data as text ("" when it has none)."""
    data = getattr(cq, "data", None) or ""
    return data if isinstance(data, str) else data.decode("utf-8", "replace")


def _chat_id_or_none(chat_id: Any) -> int | None:
    try:
        return int(chat_id) if chat_id is not None else None
    except (TypeError, ValueError):
        return None


def _update_chat_id(update: Any) -> int | None:
    """Chat id of a Message or of a CallbackQuery's message (None for inline ones)."""
    chat = getattr(update, "chat", None) or getattr(getattr(update, "message", None), "chat", None)
    return getattr(chat, "id", None)


def _extract_raw_cmd(text: str) -> str:
    """Extract lowercase command name from message text if prefixed by TRIGGERS."""
    stripped = text.lstrip()
    if not stripped:
        return ""
    for prefix in sorted(TRIGGERS, key=len, reverse=True):
        if stripped.startswith(prefix):
            remainder = stripped[len(prefix):]
            if not remainder or remainder[0].isspace():
                return ""
            token = remainder.split(None, 1)[0]
            return token.split("@", 1)[0].lower()
    return ""


def matched_command(message: Message) -> str:
    """Name of the command the handler's filter matched, lowercased, without `@bot`.

    Pyrogram's command filter stores it in `message.command[0]`. That is the name
    to check against /disable: the raw text can differ, e.g. `/animeHanabiBot`
    (the filter accepts the bot mention without `@`) or overlapping TRIGGERS.
    """
    matched = getattr(message, "command", None)
    if isinstance(matched, list) and matched and isinstance(matched[0], str):
        return matched[0].split("@", 1)[0].lower()
    return ""


def get_thread_id(message: Message | None) -> int | None:
    """Return forum topic thread ID only if the message belongs to a forum topic.

    Kurigram flags topic messages with `topic_message` (the Bot API's
    `is_topic_message` is not set). Thread 1 is the General topic, which takes
    no thread ID when sending, so it counts as no topic.
    """
    if message is None or not getattr(message, "topic_message", False):
        return None
    thread_id = getattr(message, "message_thread_id", None)
    if not isinstance(thread_id, int) or thread_id <= 1:
        return None
    return thread_id


###### credits to @deleteduser420 on tg, code from USERGE-X ######


def rand_key() -> str:
    """Return a short collision-resistant hex key safe for 64-byte callback_data."""
    return uuid4().hex[:6]


def _checked_cb(callback_data: str) -> str:
    """Warn if callback_data exceeds Telegram's 64-byte limit."""
    byte_len = len(callback_data.encode("utf-8"))
    if byte_len > _MAX_CALLBACK_BYTES:
        logger.warning(
            "callback_data exceeds %d bytes (%d bytes): %s",
            _MAX_CALLBACK_BYTES,
            byte_len,
            callback_data,
        )
    return callback_data


def extract_user_id(message: Message) -> int:
    """Return user ID from message, falling back to sender_chat or chat ID."""
    if getattr(message, "from_user", None):
        return message.from_user.id
    if getattr(message, "sender_chat", None):
        return cast(int, message.sender_chat.id)
    return chat_id_of(message)


def country_to_flag(country) -> str:
    """Return Unicode regional flag emoji for a 2-letter country code, or ''."""
    return _COUNTRY_FLAGS.get(country, "")


def ordinal_suffix(num) -> str:
    """Return English ordinal suffix ('st', 'nd', 'rd', 'th') for an integer."""
    num_str = str(num).strip()
    if not num_str:
        return "th"
    if len(num_str) >= 2 and num_str[-2] == "1":
        return "th"
    return {"1": "st", "2": "nd", "3": "rd"}.get(num_str[-1], "th")


def format_duration_ms(duration_ms) -> str:
    """Convert a millisecond duration into a human-readable string."""
    total_ms = max(0, int(duration_ms))
    if total_ms == 0:
        return "0 Seconds"
    seconds, milliseconds = divmod(total_ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = []
    if days:
        parts.append(f"{days} Days")
    if hours:
        parts.append(f"{hours} Hours")
    if minutes:
        parts.append(f"{minutes} Minutes")
    if seconds:
        parts.append(f"{seconds} Seconds")
    if milliseconds:
        parts.append(f"{milliseconds} ms")
    return ", ".join(parts)


def format_countdown(seconds_left) -> str:
    """Format an airing countdown in days, hours and minutes, dropping seconds.

    Under a minute (and above zero) reads as "Less than a minute"; zero or less is "".
    """
    total = max(0, int(seconds_left))
    if total == 0:
        return ""
    if total < 60:
        return "Less than a minute"
    return format_duration_ms((total // 60) * 60 * 1000)


def get_weekday_name(day_index: int) -> str:
    """Return weekday name for 0-based index (0=Monday .. 6=Sunday)."""
    return _DAYS[day_index]


def get_current_season(future: bool = False) -> tuple[str, int]:
    """Return the current (or next when `future=True`) AniList season and year."""
    now = datetime.now(UTC)
    month = now.month + (3 if future else 0)
    year = now.year + (1 if month > 12 else 0)
    month = ((month - 1) % 12) + 1
    return _SEASONS[(month - 1) // 3], year
