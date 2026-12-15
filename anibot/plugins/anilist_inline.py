"""AniList inline search mode (@bot anime|manga|character|staff|flex|user)."""

import html
import inspect
import re
from itertools import islice
from typing import Any

import aiohttp
from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import QueryIdInvalid, RPCError
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputRichMessage,
    InputRichMessageContent,
    InputTextMessageContent,
)

from .. import anibot
from ..utils import rich
from ..utils.data_parser import get_user
from ..utils.helper import (
    country_to_flag,
    format_countdown,
    is_inline_throttled,
    is_int_text,
    is_user_ignored,
    ordinal_suffix,
    query_anilist_graphql,
)
from .anilist import _iter_buttons
from .anilist_common import (
    _bot_username,
    _build_start_link_markup,
    _extract_anilist_uid_from_card_url,
    _is_user_authorized,
)

# ---------------------------------------------------------------------------
# Telegram Inline Search Mode (@bot anime|manga|character|staff|flex|user)
# ---------------------------------------------------------------------------

_INLINE_MEDIA_QUERY = """
query ($id: Int, $search: String, $type: MediaType) {
    Page (page: 1, perPage: 10) {
        media (id: $id, search: $search, type: $type, isAdult: false) {
            id
            idMal
            type
            isAdult
            title {
                romaji
                english
                native
            }
            format
            status
            episodes
            chapters
            volumes
            duration
            averageScore
            genres
            countryOfOrigin
            description (asHtml: false)
            coverImage {
                large
            }
            nextAiringEpisode {
                timeUntilAiring
                episode
            }
            siteUrl
        }
    }
}
"""

_INLINE_CHARACTER_QUERY = """
query ($id: Int, $search: String) {
    Page (page: 1, perPage: 10) {
        characters (id: $id, search: $search) {
            id
            name {
                full
                native
            }
            image {
                large
            }
            description (asHtml: false)
            siteUrl
            media (perPage: 5, sort: POPULARITY_DESC) {
                nodes {
                    title {
                        romaji
                        english
                    }
                    isAdult
                }
            }
        }
    }
}
"""

_INLINE_STAFF_QUERY = """
query ($id: Int, $search: String) {
    Page (page: 1, perPage: 10) {
        staff (id: $id, search: $search) {
            id
            age
            gender
            homeTown
            primaryOccupations
            name {
                full
                native
            }
            image {
                large
            }
            description (asHtml: false)
            siteUrl
            staffMedia (perPage: 5, sort: POPULARITY_DESC) {
                edges {
                    node {
                        title {
                            romaji
                        }
                        isAdult
                    }
                    staffRole
                }
            }
            characters (perPage: 5, sort: FAVOURITES_DESC) {
                edges {
                    node {
                        name {
                            full
                        }
                    }
                }
            }
        }
    }
}
"""

_ARTICLE_INIT_PARAMS = (
    set(inspect.signature(InlineQueryResultArticle.__init__).parameters)
    if InlineQueryResultArticle.__init__ is not object.__init__
    else set()
)


def _make_inline_text_content(html_text: str) -> InputTextMessageContent:
    """Build `InputTextMessageContent` with Kurigram `ParseMode.HTML`."""
    if InputTextMessageContent.__init__ is object.__init__:
        content = InputTextMessageContent.__new__(InputTextMessageContent)
        content.message_text = html_text
        content.parse_mode = ParseMode.HTML
        return content
    return InputTextMessageContent(
        message_text=html_text,
        parse_mode=ParseMode.HTML,
    )


def _make_inline_article(
    *,
    article_id: str,
    title: str,
    description: str,
    html_text: str,
    thumb_url: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    rich_html: str | None = None,
) -> InlineQueryResultArticle:
    """Build `InlineQueryResultArticle` compatible with Kurigram, Pyrogram v2, and offline test stubs.

    With `rich_html` (and rich messages on) the shared message is a rich message; the
    plain `html_text` version and its keyboard are kept on the article as `plain_fallback`, so
    `inline_cmd` can answer again without rich content if Telegram refuses it.
    """
    plain_content = _make_inline_text_content(html_text[:4096])
    content: InputTextMessageContent | InputRichMessageContent = plain_content
    plain_markup = reply_markup
    if rich_html and rich.RICH_ENABLED and len(rich_html) <= rich.RICH_TEXT_BUDGET:
        # Buttons go inside the rich message; the plain fallback gets them back as a keyboard.
        (rich_html,), reply_markup = rich.with_buttons([rich_html], reply_markup)
        content = InputRichMessageContent(
            InputRichMessage(html=rich_html, skip_entity_detection=True)
        )
    kwargs: dict[str, Any] = {
        "id": article_id,
        "title": title[:120] or "Result",
        "description": description[:250],
        "input_message_content": content,
    }
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if thumb_url:
        if "thumbnail_url" in _ARTICLE_INIT_PARAMS:
            kwargs["thumbnail_url"] = thumb_url
        elif "thumb_url" in _ARTICLE_INIT_PARAMS or InlineQueryResultArticle.__init__ is object.__init__:
            kwargs["thumb_url"] = thumb_url

    if InlineQueryResultArticle.__init__ is object.__init__:
        article = InlineQueryResultArticle.__new__(InlineQueryResultArticle)
        for key, val in kwargs.items():
            setattr(article, key, val)
    else:
        article = InlineQueryResultArticle(**kwargs)
    if content is not plain_content:
        article.plain_fallback = (plain_content, plain_markup)  # type: ignore[attr-defined]
    return article


def _inline_rich_card(
    image_url: str | None,
    title_html: str,
    subtitle_parts: list[str | None],
    rows: list[tuple[str, str]],
    blurb: str | None,
    blurb_label: str = "Synopsis",
) -> str:
    """Shared inline card layout: picture, title, alt names, details table, collapsible text."""
    subtitle = " · ".join(part for part in subtitle_parts if part)
    return rich.join(
        rich.image(image_url) if image_url else None,
        rich.heading(title_html, 3),
        rich.paragraph(f"<i>{subtitle}</i>") if subtitle else None,
        rich.kv_table(rows) if rows else None,
        rich.details(f"<b>{blurb_label}</b>", rich.paragraph(blurb.replace("\n", "<br>")))
        if blurb
        else None,
    )


def _stats_md_to_rich(stats_md: str) -> str:
    """`get_user` stats ("**Anime Stats**:" then "Label: `value`" lines) as one table per section."""
    blocks: list[str] = []
    rows: list[tuple[str, str]] = []
    section = ""

    def flush() -> None:
        if rows:
            blocks.append(rich.kv_table(list(rows), caption_html=section or None))
            rows.clear()

    for line in (stats_md or "").split("\n"):
        line = line.strip()
        if not line:
            continue
        heading = re.fullmatch(r"\*\*(.+?)\*\*:?", line)
        pair = re.fullmatch(r"(.+?):\s*`(.*)`", line)
        if heading:
            flush()
            section = rich.esc(heading.group(1))
        elif pair:
            rows.append((rich.esc(pair.group(1)), rich.esc(pair.group(2))))
        else:
            flush()
            blocks.append(rich.paragraph(rich.md_to_html(line)))
    flush()
    return rich.join(*blocks)


def _clean_inline_text(raw_text: str | None, max_length: int = 320) -> str:
    """Strip HTML tags, redact AniList spoilers, and escape text for `ParseMode.HTML`."""
    if not raw_text:
        return ""
    text = re.sub(r"<br\s*/?>|</p\s*>", "\n", str(raw_text), flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"~!.*?!~", "[Spoiler]", text, flags=re.DOTALL)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > max_length:
        text = text[: max_length - 3].rstrip() + "..."
    return html.escape(text)


def _markdown_stats_to_html(stats_md: str) -> str:
    """Convert `get_user` Markdown stats card into escaped `ParseMode.HTML`."""
    escaped = html.escape((stats_md or "").strip())
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return escaped


def _parse_inline_query(raw_query: str) -> tuple[str, str]:
    """Parse inline query into `(mode, argument)`; unprefixed queries default to `anime`."""
    stripped = (raw_query or "").strip()
    if not stripped:
        return "empty", ""
    parts = stripped.split(None, 1)
    head = parts[0].lower()
    tail = parts[1].strip() if len(parts) > 1 else ""
    if head in ("anime", "manga", "staff", "flex", "user"):
        return head, tail
    if head in ("character", "char"):
        return "character", tail
    return "anime", stripped


def _inline_usage_articles() -> list[InlineQueryResultArticle]:
    """Build inline usage hint cards when the query is empty."""
    handle = _bot_username()
    prefix = f"@{handle} " if handle else ""
    hints = (
        ("hint_anime", "anime <title or ID>", f"Search SFW anime (e.g. {prefix}anime Frieren)"),
        ("hint_manga", "manga <title or ID>", f"Search SFW manga (e.g. {prefix}manga Berserk)"),
        ("hint_character", "character <name>", f"Search characters (e.g. {prefix}character Nezuko)"),
        ("hint_staff", "staff <name>", f"Search voice actors & staff (e.g. {prefix}staff Kenjiro Tsuda)"),
        ("hint_flex", "flex", f"Share your linked AniList stats ({prefix}flex)"),
        ("hint_user", "user <username>", f"View an AniList user profile (e.g. {prefix}user Lostb053)"),
    )
    summary_html = (
        "<b>AniList Inline Search Guide</b>\n\n"
        f"• <code>{html.escape(prefix)}anime &lt;query&gt;</code> — Search anime\n"
        f"• <code>{html.escape(prefix)}manga &lt;query&gt;</code> — Search manga\n"
        f"• <code>{html.escape(prefix)}character &lt;query&gt;</code> — Search characters\n"
        f"• <code>{html.escape(prefix)}staff &lt;query&gt;</code> — Search staff &amp; VAs\n"
        f"• <code>{html.escape(prefix)}flex</code> — Share your linked AniList stats\n"
        f"• <code>{html.escape(prefix)}user &lt;username&gt;</code> — View an AniList user"
    )
    return [
        _make_inline_article(
            article_id=item_id,
            title=title,
            description=desc,
            html_text=summary_html,
        )
        for item_id, title, desc in hints
    ]


def _inline_notice_article(
    article_id: str,
    title: str,
    description: str,
    html_body: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> list[InlineQueryResultArticle]:
    """Return a single informational inline result card."""
    return [
        _make_inline_article(
            article_id=article_id,
            title=title,
            description=description,
            html_text=html_body,
            reply_markup=reply_markup,
        )
    ]


def _id_or_search_variables(search_arg: str) -> dict[str, Any]:
    """AniList lookup variables: a numeric argument is an exact ID, anything else a search."""
    return {"id": int(search_arg)} if is_int_text(search_arg) else {"search": search_arg}


def _page_items(response: dict, key: str) -> list:
    """Return `data.Page.<key>` from an AniList response, or [] when any level is missing."""
    return ((response.get("data") or {}).get("Page") or {}).get(key) or []


def _inline_heading(image_url: str | None, name: str) -> str:
    """Bold name line, prefixed by a zero-width link so Telegram shows image_url as the preview."""
    if image_url:
        return f'<a href="{html.escape(image_url, quote=True)}">&#8203;</a><b>{html.escape(name)}</b>'
    return f"<b>{html.escape(name)}</b>"


def _media_status_lines(item: dict, media_type: str, media_id: Any, fmt: str, status: str, score: str) -> list[str]:
    """ID/type/score/status lines; anime adds MAL ID, duration and next-airing, manga adds chapters/volumes."""
    if media_type != "ANIME":
        return [
            f"<b>ID:</b> <code>{media_id}</code>",
            f"<b>Type:</b> <code>{html.escape(str(fmt))}</code> | <b>Score:</b> <code>{html.escape(score)}</code>",
            f"<b>Status:</b> <code>{html.escape(str(status))}</code>",
            f"<b>Chapters:</b> <code>{item.get('chapters') or '?'}</code> | <b>Volumes:</b> <code>{item.get('volumes') or '?'}</code>",
        ]
    mal_id = item.get("idMal") or "N/A"
    lines = [
        f"<b>ID | MAL ID:</b> <code>{media_id}</code> | <code>{mal_id}</code>",
        f"<b>Type:</b> <code>{html.escape(str(fmt))}</code> | <b>Score:</b> <code>{html.escape(score)}</code>",
    ]
    if item.get("duration"):
        lines.append(f"<b>Duration:</b> <code>{item['duration']} min/ep</code>")
    next_air = item.get("nextAiringEpisode")
    if next_air and next_air.get("timeUntilAiring") is not None:
        countdown = format_countdown(next_air["timeUntilAiring"]) or "Airing now"
        ep_no = next_air.get("episode") or "?"
        lines.append(
            f"<b>Status:</b> <code>{html.escape(str(status))}</code>\n"
            f"<b>Next Airing:</b> <code>{html.escape(countdown)} ({ep_no}{ordinal_suffix(ep_no)} ep)</code>"
        )
    else:
        eps = item.get("episodes")
        ep_suffix = f" ({eps} eps)" if eps else ""
        lines.append(f"<b>Status:</b> <code>{html.escape(str(status))}{html.escape(ep_suffix)}</code>")
    return lines


def _inline_link_row(
    deep_link: str | None, deep_label: str, site_url: str | None
) -> list[InlineKeyboardButton]:
    """Buttons for an inline card: an optional bot deep link, then the AniList page."""
    btn_row: list[InlineKeyboardButton] = []
    if deep_link:
        btn_row.append(InlineKeyboardButton(deep_label, url=deep_link))
    if site_url:
        btn_row.append(InlineKeyboardButton("Official Site", url=site_url))
    return btn_row


def _media_deep_link(bot_handle: str, media_id, media_type: str) -> str | None:
    """Anime has its own /start handler; manga opens via the shared description deep link."""
    if not (bot_handle and media_id):
        return None
    if media_type == "ANIME":
        return f"https://t.me/{bot_handle}?start=anime_{media_id}"
    return f"https://t.me/{bot_handle}?start=des_ANI_{media_id}_desc"


def _alt_title_lines(romaji: str, english: str | None, native: str | None) -> list[str]:
    """English (if it differs) and native titles under an inline card heading."""
    lines: list[str] = []
    if english and english != romaji:
        lines.append(f"<i>{html.escape(english)}</i>")
    if native:
        lines.append(f"<code>{html.escape(native)}</code>")
    return lines


def _featured_sfw_titles(char_item: dict) -> list[str]:
    """Up to three non-adult titles a character appears in, English first."""
    titles = []
    for node in ((char_item.get("media") or {}).get("nodes")) or []:
        if node and not node.get("isAdult"):
            title = node.get("title") or {}
            titles.append(title.get("english") or title.get("romaji"))
    return [title for title in titles if title][:3]


def _inline_progress_rows(item: dict, media_type: str) -> list[tuple[str, str]]:
    """Duration and next episode (or episode count) for anime; chapters and volumes for manga."""
    if media_type != "ANIME":
        return [
            ("Chapters", rich.esc(item.get("chapters") or "?")),
            ("Volumes", rich.esc(item.get("volumes") or "?")),
        ]
    rows = []
    if item.get("duration"):
        rows.append(("Duration", rich.esc(f"{item['duration']} min/ep")))
    next_air = item.get("nextAiringEpisode")
    if next_air and next_air.get("timeUntilAiring") is not None:
        countdown = format_countdown(next_air["timeUntilAiring"]) or "Airing now"
        ep_no = next_air.get("episode") or "?"
        rows.append(("Next episode", rich.esc(f"{ep_no}{ordinal_suffix(ep_no)} in {countdown}")))
    elif item.get("episodes"):
        rows.append(("Episodes", rich.esc(item["episodes"])))
    return rows


def _media_inline_rows(
    item: dict, media_type: str, summary: tuple[str, str, str], genres: str
) -> list[tuple[str, str]]:
    """Details table of an inline media card; `summary` is (format, score, status)."""
    fmt, score, status = summary
    rows = [("AniList ID", rich.code(item.get("id")))]
    if media_type == "ANIME" and item.get("idMal"):
        rows.append(("MAL ID", rich.code(item["idMal"])))
    rows += [("Type", rich.esc(fmt)), ("Score", rich.esc(score)), ("Status", rich.esc(status))]
    rows += _inline_progress_rows(item, media_type)
    if genres:
        rows.append(("Genres", rich.esc(genres)))
    return rows


def _inline_titles(titles: dict) -> tuple[str, str | None, str | None]:
    """(main title, English title, native title) of an inline search hit."""
    romaji = titles.get("romaji") or titles.get("english") or "Unknown"
    return romaji, titles.get("english"), titles.get("native")


def _inline_format_status_score(item: dict) -> tuple[str, str, str]:
    """Format, status and "NN%" score of an inline search hit, "N/A" when missing."""
    fmt = item.get("format") or "N/A"
    status = item.get("status") or "N/A"
    score = f"{item['averageScore']}%" if item.get("averageScore") is not None else "N/A"
    return fmt, status, score


def _media_inline_article(item: dict, media_type: str, bot_handle: str) -> InlineQueryResultArticle:
    """Build one inline result card for an anime or manga search hit."""
    media_id = item.get("id")
    romaji, english, native = _inline_titles(item.get("title") or {})
    flag = country_to_flag(item.get("countryOfOrigin"))
    fmt, status, score = _inline_format_status_score(item)
    genres = ", ".join(islice(item.get("genres") or (), 5))
    synopsis = _clean_inline_text(item.get("description"), max_length=350)
    banner_url = f"https://img.anili.st/media/{media_id}"
    thumb_url = (item.get("coverImage") or {}).get("large") or banner_url

    lines = [_inline_heading(banner_url, f"{flag} {romaji}")]
    lines.extend(_alt_title_lines(romaji, english, native))
    lines.append("")
    lines.extend(_media_status_lines(item, media_type, media_id, fmt, status, score))
    if genres:
        lines.append(f"<b>Genres:</b> <code>{html.escape(genres)}</code>")
    if synopsis:
        lines.append(f"\n<i>{synopsis}</i>")

    rich_html = _inline_rich_card(
        banner_url,
        rich.esc(f"{flag} {romaji}".strip()),
        [rich.esc(english) if english and english != romaji else None, rich.esc(native) if native else None],
        _media_inline_rows(item, media_type, (fmt, score, status), genres),
        synopsis,
    )

    btn_row = _inline_link_row(
        _media_deep_link(bot_handle, media_id, media_type), "View in Bot", item.get("siteUrl")
    )
    return _make_inline_article(
        rich_html=rich_html,
        article_id=f"{media_type.lower()}_{media_id}",
        title=english or romaji,
        description=f"{fmt} • {status} • Score: {score}" + (f" • {genres}" if genres else ""),
        html_text="\n".join(lines),
        thumb_url=thumb_url,
        reply_markup=InlineKeyboardMarkup([btn_row]) if btn_row else None,
    )


async def _inline_search_media(
    search_arg: str, media_type: str
) -> list[InlineQueryResultArticle]:
    """Search SFW Anime or Manga on AniList and format inline cards."""
    variables: dict[str, Any] = {"type": media_type, **_id_or_search_variables(search_arg)}
    response = await query_anilist_graphql(_INLINE_MEDIA_QUERY, variables, auth=False)
    media_items = [
        item for item in _page_items(response, "media") if item and not item.get("isAdult")
    ]
    if not media_items:
        label = media_type.title()
        return _inline_notice_article(
            f"empty_{media_type.lower()}",
            f"No {label} found",
            f"No SFW {label.lower()} matched '{search_arg}'.",
            f"No SFW {html.escape(label.lower())} results found for <code>{html.escape(search_arg)}</code>.",
        )
    bot_handle = _bot_username()
    return [_media_inline_article(item, media_type, bot_handle) for item in media_items]


def _character_inline_article(char_item: dict, bot_handle: str) -> InlineQueryResultArticle:
    """Build one inline result card for a character search hit (adult media hidden)."""
    char_id = char_item.get("id")
    names = char_item.get("name") or {}
    full_name = names.get("full") or "Unknown"
    native_name = names.get("native")
    image_url = (char_item.get("image") or {}).get("large")
    bio = _clean_inline_text(char_item.get("description"), max_length=400)
    featured = _featured_sfw_titles(char_item)

    lines = [_inline_heading(image_url, full_name)]
    if native_name:
        lines.append(f"<code>{html.escape(native_name)}</code>")
    lines.append(f"<b>ID:</b> <code>{char_id}</code>")
    if featured:
        lines.append(f"<b>Featured in:</b> <code>{html.escape(', '.join(featured))}</code>")
    if bio:
        lines.append(f"\n<i>{bio}</i>")

    char_rows = [("ID", rich.code(char_id))]
    if featured:
        char_rows.append(("Featured in", rich.esc(", ".join(featured))))
    rich_html = _inline_rich_card(
        image_url, rich.esc(full_name), [rich.esc(native_name) if native_name else None],
        char_rows, bio, "About",
    )
    btn_row = _inline_link_row(
        f"https://t.me/{bot_handle}?start=des_CHAR_{char_id}_desc" if bot_handle and char_id else None,
        "Description",
        char_item.get("siteUrl"),
    )

    return _make_inline_article(
        rich_html=rich_html,
        article_id=f"char_{char_id}",
        title=full_name,
        description=", ".join(featured) if featured else (native_name or f"Character ID: {char_id}"),
        html_text="\n".join(lines),
        thumb_url=image_url,
        reply_markup=InlineKeyboardMarkup([btn_row]) if btn_row else None,
    )


async def _inline_search_character(search_arg: str) -> list[InlineQueryResultArticle]:
    """Search AniList characters and format SFW-safe inline cards."""
    response = await query_anilist_graphql(
        _INLINE_CHARACTER_QUERY, _id_or_search_variables(search_arg), auth=False
    )
    characters = _page_items(response, "characters")
    if not characters:
        return _inline_notice_article(
            "empty_character",
            "No Character found",
            f"No character matched '{search_arg}'.",
            f"No character results found for <code>{html.escape(search_arg)}</code>.",
        )
    bot_handle = _bot_username()
    return [_character_inline_article(item, bot_handle) for item in characters if item]


def _staff_credits_and_roles(person: dict) -> tuple[list[str], list[str]]:
    """Return ("Title (role)" credit_lines without adult media, voiced character names)."""
    credit_lines = [
        line for edge in ((person.get("staffMedia") or {}).get("edges")) or []
        if (line := _staff_credit_line(edge))
    ]
    voiced = [
        char_name
        for edge in ((person.get("characters") or {}).get("edges")) or []
        if (char_name := (((edge or {}).get("node") or {}).get("name") or {}).get("full"))
    ]
    return credit_lines, voiced


def _staff_credit_line(edge: Any) -> str | None:
    """The "Title (role)" line for one staffMedia edge; None for adult media or no title."""
    node = (edge or {}).get("node") or {}
    if node.get("isAdult"):
        return None
    romaji = (node.get("title") or {}).get("romaji")
    if not romaji:
        return None
    return f"{romaji} ({edge.get('staffRole') or 'Staff'})"


def _staff_inline_fields(
    person: dict, occupations: list[str], credit_lines: list[str], voiced: list[str]
) -> list[tuple[str, str]]:
    """The (label, plain value) rows an inline staff card shows, in order."""
    candidates = (
        ("Occupations", ", ".join(occupations[:4])),
        ("Age", person.get("age")),
        ("Gender", person.get("gender")),
        ("Hometown", person.get("homeTown")),
        ("Credits", ", ".join(credit_lines[:3])),
        ("Roles", ", ".join(voiced[:4])),
    )
    return [(label, str(value)) for label, value in candidates if value]


def _staff_inline_article(person: dict) -> InlineQueryResultArticle:
    """Build one inline result card for a staff / voice actor search hit."""
    staff_id = person.get("id")
    names = person.get("name") or {}
    full_name = names.get("full") or "Unknown"
    native_name = names.get("native")
    image_url = (person.get("image") or {}).get("large")
    occupations = [occ for occ in (person.get("primaryOccupations") or []) if occ]
    bio = _clean_inline_text(person.get("description"), max_length=320)
    credit_lines, voiced = _staff_credits_and_roles(person)

    fields = _staff_inline_fields(person, occupations, credit_lines, voiced)
    lines = [_inline_heading(image_url, full_name)]
    if native_name:
        lines.append(f"<code>{html.escape(native_name)}</code>")
    lines.append(f"<b>ID:</b> <code>{staff_id}</code>")
    lines += [f"<b>{label}:</b> <code>{html.escape(value)}</code>" for label, value in fields]
    if bio:
        lines.append(f"\n<i>{bio}</i>")

    staff_rows = [("ID", rich.code(staff_id))]
    staff_rows += [(label, rich.esc(value)) for label, value in fields]
    rich_html = _inline_rich_card(
        image_url, rich.esc(full_name), [rich.esc(native_name) if native_name else None],
        staff_rows, bio, "About",
    )

    if occupations:
        popup_desc = ", ".join(occupations)
    elif voiced:
        popup_desc = ", ".join(voiced[:3])
    else:
        popup_desc = f"Staff ID: {staff_id}"
    return _make_inline_article(
        rich_html=rich_html,
        article_id=f"staff_{staff_id}",
        title=full_name,
        description=popup_desc,
        html_text="\n".join(lines),
        thumb_url=image_url,
        reply_markup=(
            InlineKeyboardMarkup([[InlineKeyboardButton("Official Site", url=person["siteUrl"])]])
            if person.get("siteUrl")
            else None
        ),
    )


async def _inline_search_staff(search_arg: str) -> list[InlineQueryResultArticle]:
    """Search AniList staff/voice actors and format SFW-safe inline cards."""
    response = await query_anilist_graphql(
        _INLINE_STAFF_QUERY, _id_or_search_variables(search_arg), auth=False
    )
    staff_items = _page_items(response, "staff")
    if not staff_items:
        return _inline_notice_article(
            "empty_staff",
            "No Staff/VA found",
            f"No staff member matched '{search_arg}'.",
            f"No staff/VA results found for <code>{html.escape(search_arg)}</code>.",
        )
    return [_staff_inline_article(person) for person in staff_items if person]


def _user_profile_url(markup, anilist_uid: int | None, username: str) -> str:
    """The card's last URL button, else a profile link built from the ID or name."""
    if isinstance(markup, InlineKeyboardMarkup):
        urls = [btn.url for btn in _iter_buttons(markup) if getattr(btn, "url", None)]
        if urls:
            return urls[-1]
    return f"https://anilist.co/user/{anilist_uid if anilist_uid is not None else username}"


async def _inline_user_card(
    mode: str, username: str, caller_id: int
) -> list[InlineQueryResultArticle]:
    """Build inline user stats card for `flex` (linked account) or `user <username>`."""
    if mode == "flex":
        if not await _is_user_authorized(caller_id):
            return _inline_notice_article(
                "flex_unauth",
                "Connect your AniList account first",
                "Tap to authorize your AniList account in bot PM.",
                "Please link your AniList account with /auth in bot PM before using inline <code>flex</code>.",
                reply_markup=_build_start_link_markup("auth", "Auth"),
            )
        result = await get_user(None, "flex", caller_id, caller_id)
        heading_label = "My AniList Stats"
    else:
        result = await get_user({"search": username}, "user", caller_id, caller_id)
        heading_label = f"AniList Stats: {username}"

    if len(result) == 1:
        return _inline_notice_article(
            f"{mode}_err",
            "AniList user not found",
            str(result[0]),
            f"<code>{html.escape(str(result[0]))}</code>",
        )

    card_url, stats_md, orig_markup = result
    anilist_uid = _extract_anilist_uid_from_card_url(card_url)
    profile_url = _user_profile_url(orig_markup, anilist_uid, username)

    html_body = (
        f'<a href="{html.escape(card_url, quote=True)}">&#8203;</a>'
        f"<b>{html.escape(heading_label)}</b>\n\n"
        f"{_markdown_stats_to_html(stats_md)}"
    )
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Profile", url=profile_url)]])
    rich_html = rich.join(
        rich.image(card_url),
        rich.heading(rich.esc(heading_label), 3),
        _stats_md_to_rich(stats_md),
    )
    return [
        _make_inline_article(
            rich_html=rich_html,
            article_id=f"{mode}_{anilist_uid or 'card'}",
            title=heading_label,
            description="Share AniList Anime & Manga statistics card",
            html_text=html_body,
            thumb_url=card_url,
            reply_markup=markup,
        )
    ]


@anibot.on_inline_query()
async def inline_cmd(_client: Client, inline_query: InlineQuery):
    """Handle Telegram inline search across anime, manga, character, staff, flex, and user."""
    caller_id = inline_query.from_user.id if inline_query.from_user else 0
    if caller_id and (is_inline_throttled(caller_id) or await is_user_ignored(caller_id)):
        try:
            await inline_query.answer(results=[], cache_time=5, is_personal=True)
        except RPCError:  # QueryIdInvalid included
            pass
        return

    mode, search_arg = _parse_inline_query(inline_query.query or "")
    is_personal = mode == "flex"
    try:
        articles, cache_time = await _inline_articles(mode, search_arg, caller_id)
    except (TimeoutError, aiohttp.ClientError, ValueError, KeyError, TypeError):
        articles = _inline_notice_article(
            "inline_error",
            "AniList temporarily unavailable",
            "Could not fetch results from AniList. Please try again.",
            "AniList API is temporarily unreachable. Please retry in a moment.",
        )
        cache_time = 2
    await _answer_inline(inline_query, articles, cache_time, is_personal)


_INLINE_EXAMPLES = {
    "anime": "anime Frieren",
    "manga": "manga Berserk",
    "character": "character Nezuko",
    "staff": "staff Kenjiro Tsuda",
    "user": "user Lostb053",
}


async def _inline_articles(mode: str, search_arg: str, caller_id: int) -> tuple[list, int]:
    """Inline results for a parsed query, and how long Telegram may cache them."""
    if mode == "empty":
        return _inline_usage_articles(), 5
    if mode in _INLINE_EXAMPLES and not search_arg:
        example = _INLINE_EXAMPLES[mode]
        return _inline_notice_article(
            f"usage_{mode}",
            f"Type a query after '{mode}'",
            f"Example: {example}",
            f"Usage: <code>{html.escape(example)}</code>",
        ), 5
    if mode in ("anime", "manga"):
        articles = await _inline_search_media(search_arg, mode.upper())
    elif mode == "character":
        articles = await _inline_search_character(search_arg)
    elif mode == "staff":
        articles = await _inline_search_staff(search_arg)
    else:
        articles = await _inline_user_card(mode, search_arg, caller_id)
    return articles, 0 if mode == "flex" else 15


async def _answer_inline(
    inline_query: InlineQuery, articles: list, cache_time: int, is_personal: bool
) -> None:
    """Answer with the rich results, or with their plain versions if Telegram refuses them."""
    try:
        await inline_query.answer(
            results=articles,
            cache_time=cache_time,
            is_personal=is_personal,
        )
    except QueryIdInvalid:
        pass
    except RPCError:
        # Telegram may refuse rich results (older server, bad block): answer with the plain cards.
        if not any(getattr(article, "plain_fallback", None) for article in articles):
            return
        for article in articles:
            fallback = getattr(article, "plain_fallback", None)
            if fallback is not None:
                plain, plain_markup = fallback
                article.input_message_content = plain
                if plain_markup is not None:
                    article.reply_markup = plain_markup
        try:
            await inline_query.answer(
                results=articles,
                cache_time=cache_time,
                is_personal=is_personal,
            )
        except RPCError:  # QueryIdInvalid included
            pass
