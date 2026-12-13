"""Rich messages (Bot API 10.1+): headings, tables, collapsible sections and media blocks.

Rich messages are a separate message kind with their own HTML dialect, sent with
`send_rich_message` and edited with `edit_message_text(rich_message=...)`. Captions
can't be rich, so photo cards are sent as rich messages with the picture as an
image block on top (`card_layouts`), falling back to the photo and caption.

Every send/edit here falls back to the old plain-text message if Telegram refuses
the rich one (an older server or a chat type that doesn't take it), so a rich
layout can never cost the user their reply. Set `RICH_MESSAGES=false` in the
environment to turn rich layouts off entirely.
"""

from __future__ import annotations

import html
import logging
import os
import re
from collections.abc import Iterable, Sequence
from contextlib import suppress
from typing import Any

from pyrogram import raw
from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    InputRichMessage,
    InputRichMessageMedia,
    LinkPreviewOptions,
    Message,
)

logger = logging.getLogger(__name__)

_OFF_VALUES = ("0", "false", "no", "off")
RICH_ENABLED = os.environ.get("RICH_MESSAGES", "true").strip().lower() not in _OFF_VALUES
# Put a rich message's buttons inside it (Bot API 10.3 <tg-button>) instead of under it.
RICH_BUTTONS = os.environ.get("RICH_BUTTONS", "true").strip().lower() not in _OFF_VALUES

# Telegram's documented rich message limit is 32768 characters; leave headroom for markup.
RICH_TEXT_BUDGET = 30000


def esc(value: Any) -> str:
    """HTML-escape any value for rich message text or attributes."""
    return html.escape(str(value), quote=True)


# ---------------------------------------------------------------------------
# Building blocks (all return HTML strings; pass already-escaped HTML as `*_html`)
# ---------------------------------------------------------------------------


def heading(text_html: str, level: int = 3) -> str:
    """`<hN>` section heading."""
    level = min(6, max(1, level))
    return f"<h{level}>{text_html}</h{level}>"


def paragraph(text_html: str) -> str:
    return f"<p>{text_html}</p>"


def footer(text_html: str) -> str:
    """Small, muted closing line."""
    return f"<footer>{text_html}</footer>"


def link(url: str, text_html: str) -> str:
    return f'<a href="{esc(url)}">{text_html}</a>'


def code(value: Any) -> str:
    return f"<code>{esc(value)}</code>"


def table(
    rows: Iterable[Sequence[str]],
    header: Sequence[str] | None = None,
    *,
    caption_html: str | None = None,
    bordered: bool = True,
    striped: bool = True,
    compact: bool = True,
    align: Sequence[str | None] | None = None,
) -> str:
    """A table from rows of cell HTML; `align` gives per-column left/center/right."""
    attrs = " ".join(
        name for name, on in (("bordered", bordered), ("striped", striped), ("compact", compact)) if on
    )
    parts = [f"<table {attrs}>" if attrs else "<table>"]
    if caption_html:
        parts.append(f"<caption>{caption_html}</caption>")

    def _cell(tag: str, idx: int, content: str) -> str:
        col_align = align[idx] if align and idx < len(align) else None
        attr = f' align="{col_align}"' if col_align else ""
        return f"<{tag}{attr}>{content}</{tag}>"

    if header:
        parts.append("<tr>" + "".join(_cell("th", i, c) for i, c in enumerate(header)) + "</tr>")
    for row in rows:
        parts.append("<tr>" + "".join(_cell("td", i, c) for i, c in enumerate(row)) + "</tr>")
    parts.append("</table>")
    return "".join(parts)


def kv_table(pairs: Iterable[tuple[str, str]], *, caption_html: str | None = None) -> str:
    """Two-column key/value table: bold keys on the left, values on the right."""
    return table(
        ((f"<b>{key}</b>", value) for key, value in pairs),
        caption_html=caption_html,
        striped=False,
    )


def details(summary_html: str, body_html: str, *, is_open: bool = False) -> str:
    """Collapsible section: `summary_html` always shows, `body_html` opens on tap."""
    opened = " open" if is_open else ""
    return f"<details{opened}><summary>{summary_html}</summary>{body_html}</details>"


def blockquote(body_html: str, *, expandable: bool = False) -> str:
    tag = "<blockquote expandable>" if expandable else "<blockquote>"
    return f"{tag}{body_html}</blockquote>"


def pull_quote(body_html: str, cite_html: str | None = None) -> str:
    """Centered pull quote with an optional author line."""
    cite = f"<cite>{cite_html}</cite>" if cite_html else ""
    return f"<aside>{body_html}{cite}</aside>"


def bullet_list(items: Iterable[str], *, ordered: bool = False, start: int | None = None) -> str:
    """`<ul>`/`<ol>` from item HTML; an empty iterable gives an empty string."""
    lis = "".join(f"<li>{item}</li>" for item in items)
    if not lis:
        return ""
    if ordered:
        start_attr = f' start="{start}"' if start and start != 1 else ""
        return f"<ol{start_attr}>{lis}</ol>"
    return f"<ul>{lis}</ul>"


def image(src: str, *, caption_html: str | None = None, spoiler: bool = False) -> str:
    """Photo block from an http(s) URL or a `tg://photo?id=` reference."""
    spoiler_attr = " tg-spoiler" if spoiler else ""
    img = f'<img src="{esc(src)}"{spoiler_attr}/>'
    if caption_html:
        return f"<figure>{img}<figcaption>{caption_html}</figcaption></figure>"
    return img


def video(src: str, *, spoiler: bool = False) -> str:
    """Video block from an http(s) URL (blurred until tapped with `spoiler`)."""
    spoiler_attr = " tg-spoiler" if spoiler else ""
    return f'<video src="{esc(src)}"{spoiler_attr}></video>'


def divider() -> str:
    return "<hr/>"


_MD_TOKEN = re.compile(
    r"\*\*(?P<b>.+?)\*\*"
    r"|__(?P<i>.+?)__"
    r"|~~(?P<s>.+?)~~"
    r"|\|\|(?P<sp>.+?)\|\|"
    r"|`(?P<c>[^`]+?)`"
    r"|\[(?P<lt>[^\]]+?)\]\((?P<lu>[^)\s]+?)\)",
    re.DOTALL,
)


def md_to_html(text: str) -> str:
    """Convert the bot's Pyrogram-style Markdown (`**b**`, `__i__`, `` `c` ``, links) to HTML.

    Everything else is escaped, so the result is safe to drop into a rich message.
    """
    out: list[str] = []
    pos = 0
    for match in _MD_TOKEN.finditer(text):
        out.append(esc(text[pos : match.start()]))
        if match.group("b") is not None:
            out.append(f"<b>{md_to_html(match.group('b'))}</b>")
        elif match.group("i") is not None:
            out.append(f"<i>{md_to_html(match.group('i'))}</i>")
        elif match.group("s") is not None:
            out.append(f"<s>{md_to_html(match.group('s'))}</s>")
        elif match.group("sp") is not None:
            out.append(f"<tg-spoiler>{md_to_html(match.group('sp'))}</tg-spoiler>")
        elif match.group("c") is not None:
            out.append(code(match.group("c")))
        else:
            out.append(link(match.group("lu"), md_to_html(match.group("lt"))))
        pos = match.end()
    out.append(esc(text[pos:]))
    return "".join(out)


def md_lines_to_html(text: str) -> str:
    """`md_to_html` that keeps line breaks (`<br>`) for multi-line plain replies."""
    return "<br>".join(md_to_html(line) for line in text.split("\n"))


def join(*blocks: str | None) -> str:
    """Concatenate non-empty blocks."""
    return "".join(block for block in blocks if block)


# ---------------------------------------------------------------------------
# Sending and editing with a plain-text fallback
# ---------------------------------------------------------------------------


def _rich(html_text: str, media: list[InputRichMessageMedia] | None) -> InputRichMessage:
    return InputRichMessage(html=html_text, media=media or None, skip_entity_detection=True)


def _fallback_kwargs(
    parse_mode: ParseMode | None, disable_preview: bool
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    if disable_preview:
        kwargs["link_preview_options"] = LinkPreviewOptions(is_disabled=True)
    return kwargs


def _style_name(button: Any) -> str | None:
    """`primary`, `success` or `danger` for a coloured button, else None."""
    style = getattr(button, "style", None)
    name = str(getattr(style, "name", style) or "").lower()
    return name if name in ("primary", "success", "danger") else None


def _button_html(button: Any) -> str | None:
    """One inline keyboard button as <tg-button>, or None for a kind rich messages lack."""
    label = esc(getattr(button, "text", "") or "")
    style_name = _style_name(button)
    style_attr = f' style="{style_name}"' if style_name else ""
    if getattr(button, "callback_data", None) is not None:
        data = button.callback_data
        if isinstance(data, bytes):
            try:
                data = data.decode("utf-8")
            except UnicodeDecodeError:
                return None
        return f'<tg-button type="callback_data"{style_attr} data="{esc(data)}">{label}</tg-button>'
    if getattr(button, "url", None):
        return f'<tg-button type="url"{style_attr} url="{esc(button.url)}">{label}</tg-button>'
    web_app = getattr(button, "web_app", None)
    if web_app is not None and getattr(web_app, "url", None):
        return f'<tg-button type="web_app" url="{esc(web_app.url)}">{label}</tg-button>'
    for kind in ("switch_inline_query", "switch_inline_query_current_chat"):
        query = getattr(button, kind, None)
        if query is not None and not isinstance(query, bool):
            return f'<tg-button type="{kind}" query="{esc(query)}">{label}</tg-button>'
    copy_text = getattr(button, "copy_text", None)
    if copy_text is not None:
        text = getattr(copy_text, "text", copy_text)
        return f'<tg-button type="copy_text" text="{esc(text)}">{label}</tg-button>'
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
        buttons = [_button_html(button) for button in row]
        if not buttons:
            continue
        if any(button is None for button in buttons):
            return None
        html_rows.append('<tg-button-row align="center">' + "".join(buttons) + "</tg-button-row>")
    return "".join(html_rows) or None


def _with_buttons(
    variants: list[str], reply_markup: Any
) -> tuple[list[str], InlineKeyboardMarkup | None]:
    """Move the keyboard into each layout when possible, else keep it under the message."""
    buttons_html = markup_to_html(reply_markup) if RICH_BUTTONS else None
    if not buttons_html:
        return variants, reply_markup
    return [variant + buttons_html for variant in variants], None


def _variants(html_text: str | Sequence[str]) -> list[str]:
    """Rich layouts to try in order (e.g. with a video block, then without it)."""
    candidates = [html_text] if isinstance(html_text, str) else list(html_text)
    if not RICH_ENABLED:
        return []
    return [text for text in candidates if text and len(text) <= RICH_TEXT_BUDGET]


async def try_reply_rich(
    message: Message,
    html_text: str | Sequence[str],
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    media: list[InputRichMessageMedia] | None = None,
) -> Message | None:
    """Reply with the first rich layout Telegram accepts; None if all are refused or rich is off.

    `html_text` may list several layouts (e.g. with a video block, then without it).
    """
    variants, reply_markup = _with_buttons(_variants(html_text), reply_markup)
    for variant in variants:
        try:
            sent = await message.reply_rich(_rich(variant, media), reply_markup=reply_markup)
        except FloodWait:
            raise
        except (RPCError, ValueError) as exc:
            logger.warning("Rich reply refused: %s", exc)
            continue
        if sent is not None:
            return sent
    return None


async def try_edit_rich(
    target: Message | CallbackQuery,
    html_text: str | Sequence[str],
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    media: list[InputRichMessageMedia] | None = None,
) -> bool:
    """Edit into the first rich layout Telegram accepts; False if all are refused or rich is off.

    `target` is the bot's own message, or the callback query whose message to edit.
    An edit that changes nothing counts as done.
    """
    edit = target.edit_message_text if isinstance(target, CallbackQuery) else target.edit_text
    variants, reply_markup = _with_buttons(_variants(html_text), reply_markup)
    for variant in variants:
        try:
            await edit(rich_message=_rich(variant, media), reply_markup=reply_markup)
        except MessageNotModified:
            return True
        except FloodWait:
            raise
        except (RPCError, ValueError) as exc:
            logger.warning("Rich edit refused: %s", exc)
            continue
        return True
    return False


async def reply_rich(
    message: Message,
    html_text: str | Sequence[str],
    fallback_text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    media: list[InputRichMessageMedia] | None = None,
    fallback_parse_mode: ParseMode | None = None,
    disable_preview: bool = False,
) -> Message | None:
    """Reply with a rich message, or with `fallback_text` if rich messages are off or refused."""
    sent = await try_reply_rich(message, html_text, reply_markup=reply_markup, media=media)
    if sent is not None:
        return sent
    return await message.reply_text(
        fallback_text,
        reply_markup=reply_markup,
        **_fallback_kwargs(fallback_parse_mode, disable_preview),
    )


async def edit_rich(
    target: Message | CallbackQuery,
    html_text: str | Sequence[str],
    fallback_text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    media: list[InputRichMessageMedia] | None = None,
    fallback_parse_mode: ParseMode | None = None,
    disable_preview: bool = False,
) -> None:
    """Edit a text or rich message into a rich one (or `fallback_text`), ignoring no-op edits."""
    if await try_edit_rich(target, html_text, reply_markup=reply_markup, media=media):
        return
    edit = target.edit_message_text if isinstance(target, CallbackQuery) else target.edit_text
    with suppress(MessageNotModified):
        await edit(
            fallback_text,
            reply_markup=reply_markup,
            **_fallback_kwargs(fallback_parse_mode, disable_preview),
        )


def is_rich(message: Message | None) -> bool:
    """True when `message` was sent as a rich message."""
    return bool(message is not None and getattr(message, "rich_message", None))


def first_photo_file_id(message: Message | None) -> str | None:
    """file_id of the first photo inside a sent rich message (searches nested blocks)."""
    rich = getattr(message, "rich_message", None) if message is not None else None
    stack = list(getattr(rich, "blocks", None) or [])
    while stack:
        block = stack.pop(0)
        photo = getattr(block, "photo", None)
        file_id = getattr(photo, "file_id", None)
        if file_id:
            return file_id
        stack.extend(getattr(block, "blocks", None) or [])
    return None


# ---------------------------------------------------------------------------
# Listing replies: "Heading:\n\n• item\n• item\n\nFooter" -> heading, list, footer
# ---------------------------------------------------------------------------

_BULLET_LINE = re.compile(r"^[•⚬▸➤]\s*(?P<item>.+)$")
_NUMBERED_LINE = re.compile(r"^(?P<num>\d+)\.\s+(?P<item>.+)$")


def listing_to_rich(text: str, *, is_html: bool = False, level: int = 3) -> str:
    """Turn a bot listing into a heading, a bullet/numbered list and a footer.

    The first line becomes the heading (a trailing colon is dropped), bullet or
    numbered lines become list items, and lines after the list become the footer.
    `is_html` says the text is already HTML; otherwise it is the bot's Markdown.
    """
    convert = (lambda line: line) if is_html else md_to_html
    lines = [line.strip() for line in text.strip().split("\n")]
    if not lines or not lines[0]:
        return ""
    title = lines[0].rstrip(":").strip()
    title_html = convert(title)
    for tag in ("<b>", "</b>"):
        title_html = title_html.replace(tag, "")

    items: list[str] = []
    ordered_start: int | None = None
    before: list[str] = []
    after: list[str] = []
    for line in lines[1:]:
        if not line:
            continue
        bullet = _BULLET_LINE.match(line)
        numbered = _NUMBERED_LINE.match(line)
        if (bullet or numbered) and not after:
            match = bullet or numbered
            if numbered and ordered_start is None and not items:
                ordered_start = int(numbered["num"])
            items.append(convert(match["item"]))
        elif items:
            after.append(convert(line))
        else:
            before.append(convert(line))
    return join(
        heading(title_html, level),
        *(paragraph(line) for line in before),
        bullet_list(items, ordered=ordered_start is not None, start=ordered_start),
        footer(" · ".join(after)) if after else None,
    )


# ---------------------------------------------------------------------------
# Photo cards as rich messages: the cover on top, then the caption laid out
# ---------------------------------------------------------------------------

_TAG = re.compile(r"<[^>]+>")
# `➤ <b>Label:</b> value` (any short bullet, or none). The colon sits inside or right after </b>.
_KV_LINE = re.compile(
    r"^(?:[^\w<\s]{1,3}\s*)?<b>(?P<key>[^<]{1,40}?)(?::\s*</b>|\s*</b>\s*:)\s*(?P<val>.*)$"
)
_LINK_LEAD = re.compile(r"[^\w<]{0,4}")


def _is_link_line(line: str) -> bool:
    """True for a line made only of `<a ...>...</a>` links, after an optional short bullet.

    Scanned with plain string searches: a regex with a repeated group of links can
    backtrack badly on a long line that almost matches.
    """
    pos = _LINK_LEAD.match(line).end()
    pos = len(line) - len(line[pos:].lstrip())
    if pos == len(line):
        return False
    while pos < len(line):
        if not (line.startswith("<a", pos) and line[pos + 2 : pos + 3].isspace()):
            return False
        open_end = line.find(">", pos)
        close = line.find("</a>", open_end) if open_end != -1 else -1
        if close == -1:
            return False
        rest = line[close + 4 :]
        pos = len(line) - len(rest.lstrip())
    return True


async def caption_to_html(caption: str, parse_mode: ParseMode | None = None) -> str:
    """The bot's caption (Markdown and HTML mixed, as the client parses it) as plain HTML."""
    from pyrogram.parser import Parser
    from pyrogram.types import MessageEntity

    parsed = await Parser(None).parse(caption, parse_mode or ParseMode.DEFAULT)
    entities = [
        entity
        for entity in [
            await MessageEntity._parse(None, raw_entity, {})
            for raw_entity in parsed.get("entities") or []
        ]
        if entity is not None
    ]
    unparsed = Parser.unparse(parsed["message"], entities, True)
    # pyrogram writes Bot API HTML; rich messages spell spoilers as <tg-spoiler>.
    return unparsed.replace("<spoiler>", "<tg-spoiler>").replace("</spoiler>", "</tg-spoiler>")


def _kv_value(value_html: str) -> str:
    """Table cells read better without the caption's `code` styling."""
    return value_html.replace("<code>", "").replace("</code>", "").strip() or "–"


_PLAIN_KV_LINE = re.compile(r"^(?P<key>[^<:]{1,40}):\s*<code>(?P<val>.*)</code>\s*$")
_MULTILINE_CODE = re.compile(r"<code>.*?</code>", re.DOTALL)
_BREAK = "\x00"
_LONG_VALUE = 120
_LIST_LINE = re.compile(r"^[⚬•▸▪◦]\s*(?P<item>.+)$")


def _classify_line(line: str) -> tuple[str, Any]:
    """Kind and payload of one caption line: kv, subhead, list, link or text."""
    kv = _KV_LINE.match(line)
    if kv and not _TAG.sub("", kv["key"]).strip().endswith(("!", "?")):
        key = kv["key"].strip().rstrip(":")
        value = _kv_value(kv["val"])
        if not _TAG.sub("", kv["val"]).strip():
            return "subhead", key
        if _BREAK in value or len(_TAG.sub("", value)) > _LONG_VALUE:
            # A description or other long text reads as its own section, not a cramped cell.
            return "section", (key, value.replace(_BREAK, "<br>"))
        return "kv", (key, value)
    plain_kv = _PLAIN_KV_LINE.match(line)
    if plain_kv:
        return "kv", (plain_kv["key"].strip(), _kv_value(plain_kv["val"]))
    listed = _LIST_LINE.match(line)
    if listed:
        return "list", listed["item"]
    if _is_link_line(line):
        return "link", line
    return "text", line


def _run_to_block(kind: str, items: list[Any]) -> str:
    if kind == "section":
        return "".join(heading(key, 4) + paragraph(value) for key, value in items)
    if kind == "kv":
        return kv_table(items)
    if kind == "subhead":
        return "".join(heading(item, 4) for item in items)
    if kind == "list":
        return bullet_list(items)
    if kind == "link":
        return paragraph(" · ".join(items))
    return paragraph("<br>".join(items))


def caption_html_to_blocks(caption_html: str) -> str:
    """Lay out a card caption: title heading, `Label: value` runs as tables, lists, links, text.

    The first line becomes the heading when it is plain text or a bold label.
    Blank lines end a run, so the caption's own grouping is kept.
    """
    # A code span may run over several lines (e.g. a manga description); keep it on one
    # line so it stays one value, and break it again when rendering.
    caption_html = _MULTILINE_CODE.sub(
        lambda match: match[0].replace("\n", _BREAK), caption_html.strip()
    )
    lines = [line.strip() for line in caption_html.split("\n")]
    if not lines or not lines[0]:
        return ""
    blocks: list[str] = []
    first_kind, first_item = _classify_line(lines[0])
    if first_kind in ("text", "subhead"):
        title = first_item if first_kind == "subhead" else lines[0]
        blocks.append(heading(title.replace("<b>", "").replace("</b>", "").rstrip(":"), 3))
        lines = lines[1:]
    run_kind, run_items = "", []
    for line in [*lines, ""]:
        kind, item = _classify_line(line) if line else ("", None)
        if run_items and kind != run_kind:
            blocks.append(_run_to_block(run_kind, run_items))
            run_items = []
        if kind:
            run_kind = kind
            run_items.append(item)
    return join(*blocks).replace(_BREAK, "<br>")


async def card_layouts(
    photo_url: str | None,
    caption: str,
    *,
    parse_mode: ParseMode | None = None,
    fallback_photo: str | None = None,
    extra_html: str | None = None,
    drop_links_to: str | None = None,
    spoiler: bool = False,
) -> list[str]:
    """Rich layouts for a photo card: with its picture, with `fallback_photo`, then text only.

    `extra_html` is appended (e.g. a collapsible External links section), and links
    whose href contains `drop_links_to` are left out (the section already has them).
    """
    if not RICH_ENABLED:
        return []
    try:
        caption_html = await caption_to_html(caption, parse_mode)
        if drop_links_to:
            caption_html = "\n".join(
                line for line in caption_html.split("\n") if drop_links_to not in line
            )
        body = caption_html_to_blocks(caption_html) + (extra_html or "")
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        logger.warning("Could not lay out card caption: %s", exc)
        return []
    layouts = []
    for src in (photo_url, fallback_photo):
        if isinstance(src, str) and src.startswith(("http://", "https://", "tg://")):
            layouts.append(image(src, spoiler=spoiler) + body)
    layouts.append(body)
    return list(dict.fromkeys(layouts))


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
                    style=raw.types.RichButtonStyle(**{f"bg_{style_name}": True}) if style_name else None,
                )
            )
        if buttons:
            rows.append(raw.types.PageBlockButtonRow(buttons=buttons, align_center=True))
    return rows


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
    if not RICH_BUTTONS or message is None or not is_rich(message):
        return None
    client = message._client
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
                peer=await client.resolve_peer(message.chat.id),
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
