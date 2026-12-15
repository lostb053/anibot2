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
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from typing import Any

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


async def input_peer(client: Any, chat_id: int | str | None) -> Any:
    """The raw InputPeer for `chat_id`, for raw API calls; ValueError if it can't resolve."""
    if chat_id is None:
        raise ValueError("no chat to resolve")
    peer = await client.resolve_peer(chat_id)
    if peer is None:
        raise ValueError(f"could not resolve chat {chat_id}")
    return peer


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


def with_buttons(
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
    variants, reply_markup = with_buttons(_variants(html_text), reply_markup)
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
    variants, reply_markup = with_buttons(_variants(html_text), reply_markup)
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


def _list_item(line: str) -> tuple[re.Match | None, int | None]:
    """(match holding the item text, its number for a numbered line) for a list line, else (None, None)."""
    bullet = _BULLET_LINE.match(line)
    if bullet:
        return bullet, None
    numbered = _NUMBERED_LINE.match(line)
    return numbered, int(numbered["num"]) if numbered else None


def _split_listing(
    lines: list[str], convert: Callable[[str], str]
) -> tuple[list[str], list[str], int | None, list[str]]:
    """(lines before the list, list items, first number of a numbered list, lines after it)."""
    items: list[str] = []
    ordered_start: int | None = None
    before: list[str] = []
    after: list[str] = []
    for line in filter(None, lines):
        match, number = _list_item(line)
        if match and not after:
            if ordered_start is None and not items:
                ordered_start = number
            items.append(convert(match["item"]))
        else:
            (after if items else before).append(convert(line))
    return before, items, ordered_start, after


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

    before, items, ordered_start, after = _split_listing(lines[1:], convert)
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
    lead = _LINK_LEAD.match(line)
    pos = lead.end() if lead else 0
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
            # kurigram has no public parser for raw entities.
            await MessageEntity._parse(None, raw_entity, {})  # skipcq: PYL-W0212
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


def _caption_heading(lines: list[str]) -> tuple[str | None, list[str]]:
    """(heading block or None, remaining lines): the first line heads the card when it is
    plain text or a bold label."""
    first_kind, first_item = _classify_line(lines[0])
    if first_kind not in ("text", "subhead"):
        return None, lines
    title = first_item if first_kind == "subhead" else lines[0]
    return heading(title.replace("<b>", "").replace("</b>", "").rstrip(":"), 3), lines[1:]


def _caption_runs(lines: list[str]) -> list[str]:
    """Group consecutive lines of the same kind into one block each; blank lines end a run."""
    blocks: list[str] = []
    run_kind = ""
    run_items: list[Any] = []
    for line in [*lines, ""]:
        kind, item = _classify_line(line) if line else ("", None)
        if run_items and kind != run_kind:
            blocks.append(_run_to_block(run_kind, run_items))
            run_items = []
        if kind:
            run_kind = kind
            run_items.append(item)
    return blocks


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
    title_block, lines = _caption_heading(lines)
    return join(title_block, *_caption_runs(lines)).replace(_BREAK, "<br>")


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


# Buttons inside rich messages (as HTML, and the raw swap) live in `rich_buttons`;
# re-exported here so callers keep using `rich.swap_buttons` and friends.
from .rich_buttons import (
    markup_to_html,
    markup_to_raw_rows,
    raw_rows_to_markup,
    rows_from_bytes,
    rows_to_bytes,
    swap_buttons,
)

_REEXPORTED = (markup_to_html, markup_to_raw_rows, raw_rows_to_markup, rows_from_bytes, rows_to_bytes, swap_buttons)
