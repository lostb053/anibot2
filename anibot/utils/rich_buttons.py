"""Raw MTProto helpers for the buttons inside rich messages.

Used to swap a rich card's buttons in place (pickers) and to keep or restore the
rows it had. Re-exported from `anibot.utils.rich`.
"""

from __future__ import annotations

import logging
from typing import Any

from pyrogram import raw
from pyrogram.enums import ButtonStyle
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import (
    CallbackQuery,
    CopyTextButton,
    DisabledButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)

from . import rich as _rich


def _all_or_none[T](items: list[T | None]) -> list[T] | None:
    """`items` unchanged if none of them is None, else None."""
    present = [item for item in items if item is not None]
    return present if len(present) == len(items) else None

logger = logging.getLogger("anibot.utils.rich")


def _style_name(button: Any) -> str | None:
    """`primary`, `success` or `danger` for a coloured button, else None."""
    style = getattr(button, "style", None)
    name = str(getattr(style, "name", style) or "").lower()
    return name if name in ("primary", "success", "danger") else None


def _raw_style(style_name: str | None) -> Any:
    """The raw RichButtonStyle for a `_style_name` result (None for an uncoloured button)."""
    if style_name == "primary":
        return raw.types.RichButtonStyle(bg_primary=True)
    if style_name == "success":
        return raw.types.RichButtonStyle(bg_success=True)
    if style_name == "danger":
        return raw.types.RichButtonStyle(bg_danger=True)
    return None


def _button_html(button: Any) -> str | None:
    """One inline keyboard button as <tg-button>, or None for a kind rich messages lack."""
    label = _rich.esc(getattr(button, "text", "") or "")
    style_name = _style_name(button)
    style_attr = f' style="{style_name}"' if style_name else ""
    if getattr(button, "callback_data", None) is not None:
        data = button.callback_data
        if isinstance(data, bytes):
            try:
                data = data.decode("utf-8")
            except UnicodeDecodeError:
                return None
        return f'<tg-button type="callback_data"{style_attr} data="{_rich.esc(data)}">{label}</tg-button>'
    if getattr(button, "url", None):
        return f'<tg-button type="url"{style_attr} url="{_rich.esc(button.url)}">{label}</tg-button>'
    web_app = getattr(button, "web_app", None)
    if web_app is not None and getattr(web_app, "url", None):
        return f'<tg-button type="web_app" url="{_rich.esc(web_app.url)}">{label}</tg-button>'
    for kind in ("switch_inline_query", "switch_inline_query_current_chat"):
        query = getattr(button, kind, None)
        if query is not None and not isinstance(query, bool):
            return f'<tg-button type="{kind}" query="{_rich.esc(query)}">{label}</tg-button>'
    copy_text = getattr(button, "copy_text", None)
    if copy_text is not None:
        text = getattr(copy_text, "text", copy_text)
        return f'<tg-button type="copy_text" text="{_rich.esc(text)}">{label}</tg-button>'
    if getattr(button, "disabled", None) is not None:
        return f'<tg-button type="disabled">{label}</tg-button>'
    return None


def markup_to_html(reply_markup: Any) -> str | None:
    """An inline keyboard as rows of in-message buttons; None if any button can't move."""
    rows = getattr(reply_markup, "inline_keyboard", None)
    if not rows:
        return None
    html_rows = []
    for row in rows:
        if not row:
            continue
        buttons = _all_or_none([_button_html(button) for button in row])
        if buttons is None:
            return None
        html_rows.append('<tg-button-row align="center">' + "".join(buttons) + "</tg-button-row>")
    return "".join(html_rows) or None


# ---------------------------------------------------------------------------
# Swapping the buttons of a rich message without rebuilding its content
# ---------------------------------------------------------------------------


def _raw_button_type(button: Any) -> Any:
    """The MTProto button type for an inline keyboard button, or None if unsupported."""
    data = getattr(button, "callback_data", None)
    if data is not None:
        return raw.types.InlineButtonTypeCallback(
            data=data.encode("utf-8") if isinstance(data, str) else data
        )
    if getattr(button, "url", None):
        return raw.types.InlineButtonTypeUrl(url=button.url)
    web_app = getattr(button, "web_app", None)
    if web_app is not None and getattr(web_app, "url", None):
        return raw.types.InlineButtonTypeWebView(url=web_app.url)
    for kind, same_peer in (("switch_inline_query", None), ("switch_inline_query_current_chat", True)):
        query = getattr(button, kind, None)
        if isinstance(query, str):
            return raw.types.InlineButtonTypeSwitchInline(query=query, same_peer=same_peer)
    copy_text = getattr(button, "copy_text", None)
    if copy_text is not None:
        return raw.types.InlineButtonTypeCopy(copy_text=getattr(copy_text, "text", copy_text))
    if getattr(button, "disabled", None) is not None:
        return raw.types.InlineButtonTypeDisabled()
    return None


def markup_to_raw_rows(reply_markup: Any) -> list[Any] | None:
    """An inline keyboard as raw in-message button rows; None if a button can't move."""
    rows = []
    for row in getattr(reply_markup, "inline_keyboard", None) or []:
        buttons = []
        for button in row:
            button_type = _raw_button_type(button)
            if button_type is None:
                return None
            style_name = _style_name(button)
            buttons.append(
                raw.types.PageButton(
                    text=raw.types.TextPlain(text=str(getattr(button, "text", "") or "")),
                    type=button_type,
                    style=_raw_style(style_name),
                )
            )
        if buttons:
            rows.append(raw.types.PageBlockButtonRow(buttons=buttons, align_center=True))
    return rows


def _button_from_raw(page_button: Any) -> InlineKeyboardButton | None:
    """One raw in-message button back as an inline keyboard button (None if unknown)."""
    text = getattr(getattr(page_button, "text", None), "text", "") or ""
    kind = page_button.type
    kwargs: dict[str, Any]
    if isinstance(kind, raw.types.InlineButtonTypeCallback):
        kwargs = {"callback_data": kind.data.decode("utf-8", "replace")}
    elif isinstance(kind, raw.types.InlineButtonTypeUrl):
        kwargs = {"url": kind.url}
    elif isinstance(kind, raw.types.InlineButtonTypeWebView):
        kwargs = {"web_app": WebAppInfo(url=kind.url)}
    elif isinstance(kind, raw.types.InlineButtonTypeSwitchInline):
        key = "switch_inline_query_current_chat" if kind.same_peer else "switch_inline_query"
        kwargs = {key: kind.query}
    elif isinstance(kind, raw.types.InlineButtonTypeCopy):
        kwargs = {"copy_text": CopyTextButton(text=kind.copy_text)}
    elif isinstance(kind, raw.types.InlineButtonTypeDisabled):
        kwargs = {"disabled": DisabledButton()}
    else:
        return None
    style = getattr(page_button, "style", None)
    for name in ("primary", "success", "danger"):
        if style is not None and getattr(style, f"bg_{name}", False):
            kwargs["style"] = ButtonStyle[name.upper()]
    return InlineKeyboardButton(text, **kwargs)


def raw_rows_to_markup(rows: list[Any]) -> InlineKeyboardMarkup | None:
    """Raw in-message button rows (from `swap_buttons`) back as an inline keyboard,
    so a card can be redrawn with the buttons it had; None if one can't convert."""
    keyboard = []
    for row in rows:
        buttons = _all_or_none([_button_from_raw(button) for button in getattr(row, "buttons", [])])
        if buttons is None:
            return None
        keyboard.append(buttons)
    return InlineKeyboardMarkup(keyboard)


def _input_files(rich_message: Any) -> tuple[list[Any] | None, list[Any] | None]:
    """The photos and documents a received rich message uses, as input references."""
    photos = [
        raw.types.InputPhoto(id=p.id, access_hash=p.access_hash, file_reference=p.file_reference)
        for p in getattr(rich_message, "photos", None) or []
        if isinstance(p, raw.types.Photo)
    ]
    documents = [
        raw.types.InputDocument(id=d.id, access_hash=d.access_hash, file_reference=d.file_reference)
        for d in getattr(rich_message, "documents", None) or []
        if isinstance(d, raw.types.Document)
    ]
    return photos or None, documents or None


async def swap_buttons(
    cq: CallbackQuery,
    reply_markup: Any = None,
    *,
    raw_rows: list[Any] | None = None,
) -> list[Any] | None:
    """Replace a rich message's in-message buttons, keeping its content as it is.

    Sends the message's own blocks back (no new data fetch). Pass the new buttons
    as a keyboard or as raw rows from an earlier swap. Returns the button rows it
    removed (to put back later), or None when this message can't be swapped.
    """
    message = cq.message
    if not _rich.RICH_BUTTONS or message is None or not _rich.is_rich(message):
        return None
    # The client that received this message; kurigram exposes it only as `_client`.
    client = message._client  # skipcq: PYL-W0212
    try:
        # Read it fresh from Telegram (not the client's cache, which may predate an edit).
        fresh = await client.get_messages(chat_id=message.chat.id, message_ids=message.id)
    except FloodWait:
        raise
    except (RPCError, ValueError) as exc:
        logger.warning("Could not reload message for a button swap: %s", exc)
        return None
    rich_message = getattr(getattr(fresh, "raw", None), "rich_message", None)
    if not isinstance(rich_message, raw.types.RichMessage):
        return None
    new_rows = raw_rows if raw_rows is not None else markup_to_raw_rows(reply_markup)
    if new_rows is None:
        return None
    blocks = list(rich_message.blocks)
    old_rows: list[Any] = []
    while blocks and isinstance(blocks[-1], raw.types.PageBlockButtonRow):
        old_rows.insert(0, blocks.pop())
    photos, documents = _input_files(rich_message)
    try:
        await client.invoke(
            raw.functions.messages.EditMessage(
                peer=await _rich.input_peer(client, getattr(message.chat, "id", None)),
                id=message.id,
                rich_message=raw.types.InputRichMessage(
                    blocks=blocks + new_rows,
                    rtl=rich_message.rtl or None,
                    photos=photos,
                    documents=documents,
                ),
            )
        )
    except MessageNotModified:
        pass
    except FloodWait:
        raise
    except (RPCError, ValueError, AttributeError, TypeError) as exc:
        logger.warning("Rich button swap refused: %s", exc)
        return None
    return old_rows


def rows_to_bytes(rows: list[Any]) -> list[bytes]:
    """Serialize raw button rows (e.g. to keep them across a restart)."""
    return [row.write() for row in rows]


def rows_from_bytes(data: list[bytes]) -> list[Any] | None:
    """Raw button rows back from `rows_to_bytes`; None if the data is unreadable."""
    from io import BytesIO

    from pyrogram.raw.core import TLObject

    try:
        return [TLObject.read(BytesIO(bytes(item))) for item in data]
    except (ValueError, KeyError, TypeError, EOFError) as exc:
        logger.warning("Could not read stored button rows: %s", exc)
        return None
