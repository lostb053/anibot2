"""Small Telegram send/edit wrappers and keyboard pieces shared by the plugins.

Each one wraps something every plugin did the same way: replies that delete
themselves, button-press edits where "message not modified" is harmless, photos
that fall back to a placeholder when Telegram cannot fetch the URL, and the
Prev/Next and tab rows of paged keyboards. They make the same API calls as
before; only `reply_chunks` adds a retry, so a FloodWait resumes a multi-message
reply instead of resending it.
"""

import asyncio
from contextlib import suppress
from typing import Any, TypeGuard

from pyrogram.enums import ButtonStyle, ParseMode
from pyrogram.errors import (
    FloodWait,
    MediaEmpty,
    MessageNotModified,
    RPCError,
    WebpageCurlFailed,
    WebpageMediaEmpty,
)
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

# Shown when a cover/preview URL is missing or Telegram cannot fetch it.
failed_pic = "https://telegra.ph/file/09733b49f3a9d5b147d21.png"
# Shown instead of an 18+ result in groups with the 18+ filter on.
no_pic = [
    "https://telegra.ph/file/0d2097f442e816ba3f946.jpg",
    "https://telegra.ph/file/5a152016056308ef63226.jpg",
    "https://telegra.ph/file/d2bf913b18688c59828e9.jpg",
    "https://telegra.ph/file/d53083ea69e84e3b54735.jpg",
    "https://telegra.ph/file/b5eb1e3606b7d2f1b491f.jpg",
]

# Telegram could not use the media at the given URL (unreachable, not media, or
# empty). Every photo/preview send falls back to `failed_pic` on these.
URL_MEDIA_ERRORS = (WebpageMediaEmpty, WebpageCurlFailed, MediaEmpty)


def is_http_url(value: Any) -> TypeGuard[str]:
    """True for an http(s) URL string.

    Pyrogram uploads a string media argument from disk when it names an existing
    file, so a URL from an outside service must pass this check before it reaches
    send_photo, InputMediaPhoto and the like.
    """
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def flood_wait_seconds(exc: FloodWait) -> int:
    """Seconds to sleep for a FloodWait, plus one for margin."""
    return int(getattr(exc, "value", getattr(exc, "x", 5))) + 1


async def reply_chunks(message: Message, chunks: list[str], **kwargs: Any) -> None:
    """Reply with each chunk in order, retrying a FloodWait on the chunk that hit it.

    Handler-level retries rerun the whole handler, which would resend the chunks
    already delivered, so a multi-message reply waits out FloodWait here instead.
    A second FloodWait on the same chunk stops the listing.
    """
    for chunk in chunks:
        try:
            await message.reply_text(chunk, **kwargs)
        except FloodWait as exc:
            await asyncio.sleep(flood_wait_seconds(exc))
            try:
                await message.reply_text(chunk, **kwargs)
            except FloodWait:
                return


def normalize_markup(
    markup: InlineKeyboardMarkup | list | str | None,
) -> InlineKeyboardMarkup | None:
    """Coerce list/empty-string button structures into `InlineKeyboardMarkup | None`."""
    if not markup:
        return None
    if isinstance(markup, InlineKeyboardMarkup):
        return markup
    if isinstance(markup, list):
        return InlineKeyboardMarkup(markup)
    return None


async def reply_temp(message: Message, text: str, delay: float = 5.0) -> None:
    """Reply with `text`, then delete that reply after `delay` seconds."""
    sent = await message.reply_text(text)
    await asyncio.sleep(delay)
    with suppress(RPCError):
        await sent.delete()


async def edit_text_safe(
    callback_query: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | list | str | None = None,
    disable_web_page_preview: bool | None = None,
    parse_mode: ParseMode | None = None,
) -> None:
    """Edit the pressed button's message text, ignoring `MessageNotModified`.

    Pressing a button that would show the same page again is normal, and
    Telegram rejects an edit that changes nothing.
    """
    extra_kwargs: dict[str, Any] = {}
    if disable_web_page_preview is not None:
        extra_kwargs["link_preview_options"] = LinkPreviewOptions(
            is_disabled=disable_web_page_preview
        )
    if parse_mode is not None:
        extra_kwargs["parse_mode"] = parse_mode
    with suppress(MessageNotModified):
        await callback_query.edit_message_text(
            text, reply_markup=normalize_markup(reply_markup), **extra_kwargs
        )


async def edit_caption_safe(
    callback_query: CallbackQuery,
    caption: str,
    reply_markup: InlineKeyboardMarkup | list | str | None = None,
) -> None:
    """Edit the pressed button's message caption, ignoring `MessageNotModified`."""
    with suppress(MessageNotModified):
        await callback_query.edit_message_caption(
            caption, reply_markup=normalize_markup(reply_markup)
        )


async def edit_markup_safe(
    callback_query: CallbackQuery,
    reply_markup: InlineKeyboardMarkup | list | None,
) -> None:
    """Edit only the pressed button's keyboard, ignoring `MessageNotModified`."""
    with suppress(MessageNotModified):
        await callback_query.edit_message_reply_markup(
            reply_markup=normalize_markup(reply_markup)
        )


async def send_photo_or_fallback(client, chat_id: int, photo, **kwargs) -> bool:
    """Send `photo`, or `failed_pic` if Telegram cannot fetch it.

    Returns True when the placeholder was sent, so callers can log the bad URL.
    """
    try:
        await client.send_photo(chat_id, photo, **kwargs)
        return False
    except URL_MEDIA_ERRORS:
        await client.send_photo(chat_id, failed_pic, **kwargs)
        return True


# ---------------------------------------------------------------------------
# Keyboard building blocks
# ---------------------------------------------------------------------------


def nav_row(
    prev_cb: str | None,
    next_cb: str | None,
    prev_label: str = "Prev",
    next_label: str = "Next",
    *,
    first_cb: str | None = None,
    last_cb: str | None = None,
) -> list[InlineKeyboardButton]:
    """A [«, Prev, Next, »] button row. A side whose callback is None is left out.

    « (jump to the first page) shows only next to a Prev that doesn't already go
    there, and » (jump to the last page) likewise next to Next.
    Returns [] when both are None, so callers can skip empty rows with `if row:`.
    """
    row: list[InlineKeyboardButton] = []
    if prev_cb is not None:
        if first_cb is not None and first_cb != prev_cb:
            row.append(InlineKeyboardButton("«", callback_data=first_cb))
        row.append(InlineKeyboardButton(prev_label, callback_data=prev_cb))
    if next_cb is not None:
        row.append(InlineKeyboardButton(next_label, callback_data=next_cb))
        if last_cb is not None and last_cb != next_cb:
            row.append(InlineKeyboardButton("»", callback_data=last_cb))
    return row


def page_nav_row(
    page: int,
    has_next: bool | int,
    prev_cb: str,
    next_cb: str,
    first_cb: str | None = None,
    last_cb: str | None = None,
) -> list[InlineKeyboardButton]:
    """[«, Prev, Next, »] for 1-based pages: Prev from page 2 on, Next while `has_next`."""
    return nav_row(
        prev_cb if page > 1 else None,
        next_cb if has_next else None,
        first_cb=first_cb,
        last_cb=last_cb if has_next else None,
    )


def last_page_of(page_info: dict | None) -> int | None:
    """AniList pageInfo.lastPage as an int, or None when missing or nonsensical."""
    try:
        value = int((page_info or {}).get("lastPage") or 0)
    except (TypeError, ValueError):
        return None
    return value if value >= 1 else None


def has_next_value(page_info: dict | None) -> bool | int:
    """Search-result "has next": AniList's lastPage (an int, truthy) when there is a
    next page and it is known, True when only hasNextPage is, else False.

    The search keyboards read it back with `search_last_page` to add a » button.
    """
    if not (page_info or {}).get("hasNextPage"):
        return False
    return last_page_of(page_info) or True


def search_last_page(has_next: bool | int) -> int | None:
    """The lastPage stored by `has_next_value`, or None for a plain bool."""
    if isinstance(has_next, bool) or not isinstance(has_next, int):
        return None
    return has_next


def last_page_cb(page_info: dict | None, make_cb, cap: int | None = None) -> str | None:
    """`make_cb(lastPage)` for the » button, or None when AniList gave no lastPage.

    `cap` is the furthest page the handler will fetch; » then stops there.
    """
    last = last_page_of(page_info)
    if last is None:
        return None
    return make_cb(min(last, cap) if cap is not None else last)


def tab_button(label: str, active: bool, callback_data: str) -> InlineKeyboardButton:
    """A switcher-row button; the selected one is drawn in the accent colour (primary style)."""
    return InlineKeyboardButton(
        label,
        callback_data=callback_data,
        style=ButtonStyle.PRIMARY if active else ButtonStyle.DEFAULT,
    )
