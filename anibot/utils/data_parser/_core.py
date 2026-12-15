"""Shared state and helpers for the data parser: caches, collections, AniList calls and text formatting."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from html import escape as html_escape
from typing import Any

import aiohttp
from bs4 import BeautifulSoup

from ... import BOT_NAME, get_session
from ..google_trans_new import GoogleNewTransError, google_translator
from ..helper import BoundedDict, cache_get, query_anilist_graphql
from .catalog_queries import GET_TAGS

translator = google_translator()
ANIME_DB: BoundedDict = BoundedDict(maxsize=500)
MANGA_DB: BoundedDict = BoundedDict(maxsize=500)
CHAR_DB: BoundedDict = BoundedDict(maxsize=500)
STUDIO_DB: BoundedDict = BoundedDict(maxsize=500)
AIRING_DB: BoundedDict = BoundedDict(maxsize=500)
STAFF_DB: BoundedDict = BoundedDict(maxsize=500)
ARCHIVE_DB: BoundedDict = BoundedDict(maxsize=500)
_FALLBACK_IMAGE_URL = "https://telegra.ph/file/09733b49f3a9d5b147d21.png"
_NOT_FOUND = ["No results Found"]
_TAG_CACHE_TTL_SECONDS = 8 * 3600.0
_FILLER_CACHE_TTL_SECONDS = 6 * 3600.0
_SCHEDULE_CACHE_TTL_SECONDS = 30 * 60.0

_TAG_CACHE: dict[str, Any] = {
    "raw": None,  # AniList's {"GenreCollection", "MediaTagCollection"} data
    "sfw": [],
    "nsfw": [],
    "nsfw_lower": set(),
    "expires_at": 0.0,
}

_FILLER_SHOWS_CACHE: dict[str, Any] = {
    "index": {},
    "expires_at": 0.0,
    "fetcher": None,
}

# (text, expiry, fetcher, rich table) keyed by UTC date ordinal. Only successful
# fetches are cached; the rich table sits in the same entry so the two always match.
_SCHEDULE_CACHE: dict[int, tuple[str, float, Any, str | None]] = {}
# Rich-only extras for anime/manga cards (the External links section), by AniList media id.
CARD_EXTRAS: BoundedDict = BoundedDict(maxsize=500)
# AniList media ids whose card shows 18+ material, so its picture is sent as a spoiler.
ADULT_MEDIA: BoundedDict = BoundedDict(maxsize=1000)


def clear_reference_caches() -> None:
    """Drop the cached genre/tag lists, filler show index, schedules and group card styles.

    Each is rebuilt from its source on next use. Used by the owner's /resetcache.
    """
    _TAG_CACHE.update(raw=None, sfw=[], nsfw=[], nsfw_lower=set(), expires_at=0.0)
    _FILLER_SHOWS_CACHE.update(index={}, expires_at=0.0, fetcher=None)
    _SCHEDULE_CACHE.clear()
    CARD_EXTRAS.clear()
    ADULT_MEDIA.clear()

# Field labels and bullet used in anime/manga cards.
CARD_BULLET = "➤ "
_CARD_LABEL_NAMES = {
    "source": "Source",
    "type": "Type",
    "score": "Score",
    "duration": "Duration",
    "user_data": "User Data",
    "adult_rated": "Adult Rated",
    "status": "Status",
    "genres": "Genres",
    "tags": "Tags",
    "sequel": "Sequel",
    "prequel": "Prequel",
    "next_airing": "Next Airing",
    "description": "Description",
    "volumes": "Volumes",
    "chapters": "Chapters",
}
CARD_LABELS = {key: label.upper() for key, label in _CARD_LABEL_NAMES.items()}

_BR_TAG_RE = re.compile(r"<br\s*/?>", flags=re.IGNORECASE)
_CLOSE_P_RE = re.compile(r"</p\s*>", flags=re.IGNORECASE)
_OPEN_LI_RE = re.compile(r"<li(?:\s[^>]*)?>", flags=re.IGNORECASE)
_CLOSE_LI_RE = re.compile(r"</li\s*>", flags=re.IGNORECASE)
_EXCESS_NEWLINES_RE = re.compile(r"\n{3,}")
_SPOILER_BLOCK_RE = re.compile(r"~!.*?!~", flags=re.DOTALL)
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\([^)]+\)")


def _safe_int(value: Any, default: int | None = None) -> int | None:
    """Parse an integer safely, returning `default` on None or invalid input."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _bot_username() -> str:
    """Return BOT_NAME without any leading '@'."""
    return BOT_NAME.replace("@", "")


def _preferred_language() -> str | None:
    """Read target translation language from environment (supporting legacy typo key)."""
    lang = os.environ.get("PREFERRED_LANGUAGE") or os.environ.get("PREFFERED_LANGUAGE")
    cleaned = (lang or "").strip()
    return cleaned or None


async def _translate_if_configured(text: str | None) -> str | None:
    """Translate non-empty text via google_trans_new if PREFERRED_LANGUAGE is set."""
    if not text:
        return text
    target_lang = _preferred_language()
    if not target_lang:
        return text
    try:
        translated = await asyncio.to_thread(translator.translate, text, lang_tgt=target_lang)
    except (GoogleNewTransError, ValueError, TypeError, KeyError, IndexError, OSError):
        return text
    if isinstance(translated, list):
        joined = " ".join(str(chunk).strip() for chunk in translated if chunk).strip()
        return joined or text
    return str(translated).strip() if translated else text


async def _query_anilist(
    query: str,
    variables: dict[str, Any] | None = None,
    auth: bool = False,
    user: int | None = None,
) -> dict[str, Any]:
    """Execute an AniList GraphQL request and guarantee a dictionary response."""
    try:
        response = await query_anilist_graphql(
            query,
            variables or {},
            auth=auth,
            user=int(user) if (auth and user is not None) else user,
        )
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return {"errors": [{"message": "AniList API is temporarily unreachable."}]}
    return response if isinstance(response, dict) else {}


def _extract_error_message(response: dict[str, Any]) -> str | None:
    """Return the first GraphQL error message from an AniList response, if present."""
    errors = response.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            return str(first.get("message") or "Unknown AniList error")
        return str(first)
    return None


async def _resolve_cached_query(
    cache_dict: BoundedDict,
    cache_key: str,
    media_prefix: str = "",
) -> str | None:
    """Fetch a search string from an in-memory BoundedDict or MongoDB query cache."""
    if cache_key in cache_dict:
        return cache_dict[cache_key]
    candidate_keys = (
        (f"{media_prefix.lower()}:{cache_key}", cache_key)
        if media_prefix
        else (cache_key,)
    )
    for lookup_key in candidate_keys:
        try:
            persisted = await cache_get(lookup_key)
        except (OSError, KeyError, TypeError, ValueError):
            return None
        if isinstance(persisted, str) and persisted:
            cache_dict[cache_key] = persisted
            return persisted
    return None


def _pick_title(title_info: dict[str, Any] | None, prefer_english: bool = False) -> str:
    """Pick a non-empty media title with graceful fallbacks."""
    if not isinstance(title_info, dict):
        return "Unknown"
    order = (
        ("english", "romaji", "native")
        if prefer_english
        else ("romaji", "english", "native")
    )
    for field in order:
        val = title_info.get(field)
        if val:
            return str(val)
    return "Unknown"


def _format_media_heading(
    country_flag: str,
    title_info: dict[str, Any] | None,
    compact: bool = False,
) -> str:
    """Format the multi-line or compact media heading without rendering None placeholders."""
    title_dict = title_info if isinstance(title_info, dict) else {}
    romaji = title_dict.get("romaji") or title_dict.get("english") or title_dict.get("native") or "Unknown"
    english = title_dict.get("english")
    native = title_dict.get("native")

    if compact:
        primary = english or romaji
        native_suffix = f" (`{native}`)" if native else ""
        return f"[{country_flag}]**{primary}**{native_suffix}"

    lines = [f"[{country_flag}]**{romaji}**"]
    if english is not None:
        lines.append(f"        __{english}__")
    if native:
        lines.append(f"        {native}")
    return "\n".join(lines)


def _balance_markdown_markers(text: str) -> str:
    """Close or strip trailing unmatched Markdown delimiters after truncation."""
    for marker in ("**", "__", "`"):
        if text.count(marker) % 2 != 0:
            last_idx = text.rfind(marker)
            if last_idx >= len(text) - len(marker) - 3:
                text = text[:last_idx] + text[last_idx + len(marker) :]
            else:
                text += marker
    if text.count("~!") > text.count("!~"):
        unmatched_idx = text.rfind("~!")
        if unmatched_idx != -1:
            text = text[:unmatched_idx].rstrip()
    return text


def _truncate_formatted_text(text: str, max_length: int) -> str:
    """Truncate text cleanly without slicing mid-link, mid-spoiler, or leaving dangling markers."""
    if len(text) <= max_length:
        return text
    cutoff = max(1, max_length - 3)

    for pattern in (_MD_LINK_RE, _SPOILER_BLOCK_RE):
        for match in pattern.finditer(text):
            if match.start() < cutoff < match.end():
                if match.start() > 0:
                    cutoff = match.start()
                break

    space_idx = text.rfind(" ", max(0, cutoff - 30), cutoff)
    if space_idx > 0:
        cutoff = space_idx

    truncated = _balance_markdown_markers(text[:cutoff].rstrip())
    return f"{truncated}..."


def _clean_description(
    raw_text: str | None,
    max_length: int | None = None,
    code_safe: bool = False,
    strip_spoilers: bool = False,
) -> tuple[str, bool]:
    """Sanitize AniList HTML/Markdown description text and return (cleaned_text, was_truncated).

    Converts HTML line-break/list tags into readable newlines/bullets, strips unsupported
    HTML tags via BeautifulSoup so truncation never leaves dangling tags, and safely
    truncates when max_length is provided.
    """
    if not raw_text or not raw_text.strip():
        return "", False

    prepared = _BR_TAG_RE.sub("\n", raw_text)
    prepared = _CLOSE_P_RE.sub("\n\n", prepared)
    prepared = _OPEN_LI_RE.sub("• ", prepared)
    prepared = _CLOSE_LI_RE.sub("\n", prepared)

    if strip_spoilers:
        prepared = _SPOILER_BLOCK_RE.sub("[Spoiler]", prepared)

    plain = BeautifulSoup(prepared, "html.parser").get_text()
    plain = _EXCESS_NEWLINES_RE.sub("\n\n", plain).strip()

    if code_safe:
        plain = plain.replace("`", "'")

    if max_length is not None and len(plain) > max_length:
        if code_safe:
            cutoff = max_length
            space_idx = plain.rfind(" ", max(0, cutoff - 30), cutoff)
            if space_idx > 0:
                cutoff = space_idx
            return f"{plain[:cutoff].rstrip()}...", True
        return _truncate_formatted_text(plain, max_length), True

    return plain, False



def _split_tags(tag_entries: Any) -> tuple[list[str], list[str], set[str]]:
    """Split AniList tag entries into (sfw names, nsfw names, lowercased nsfw names)."""
    sfw_tags: list[str] = []
    nsfw_tags: list[str] = []
    for entry in tag_entries or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        (nsfw_tags if entry.get("isAdult") else sfw_tags).append(str(entry["name"]))
    return sfw_tags, nsfw_tags, {name.lower() for name in nsfw_tags}


def _tag_cache_fresh(now: float) -> bool:
    return _TAG_CACHE["raw"] is not None and _TAG_CACHE["expires_at"] > now


async def get_taxonomy_response() -> dict[str, Any]:
    """AniList's genre and tag lists as a GraphQL response, cached for 8 hours.

    The one shared copy behind /top, /gettags and the Mini App filter pickers.
    A failed or empty response is returned as-is and not cached, so the next
    call retries. /resetcache empties it via `clear_reference_caches`.
    """
    now = time.monotonic()
    if _tag_cache_fresh(now):
        return {"data": _TAG_CACHE["raw"]}
    response = await _query_anilist(GET_TAGS, auth=False, user=None)
    data = response.get("data") or {}
    tag_entries = data.get("MediaTagCollection") or []
    if tag_entries and not response.get("errors"):
        sfw_tags, nsfw_tags, nsfw_lower = _split_tags(tag_entries)
        _TAG_CACHE.update(
            raw=data, sfw=sfw_tags, nsfw=nsfw_tags, nsfw_lower=nsfw_lower,
            expires_at=now + _TAG_CACHE_TTL_SECONDS,
        )
    return response


async def _fetch_tag_catalog() -> tuple[list[str], list[str], set[str]]:
    """(sfw tag names, nsfw tag names, lowercased nsfw names) from the shared taxonomy cache."""
    response = await get_taxonomy_response()
    if _tag_cache_fresh(time.monotonic()):
        return _TAG_CACHE["sfw"], _TAG_CACHE["nsfw"], _TAG_CACHE["nsfw_lower"]
    # Not cacheable (e.g. a partial error): still use whatever tags came back.
    return _split_tags((response.get("data") or {}).get("MediaTagCollection"))


async def _fetch_json(url: str, params: dict[str, Any] | None = None) -> Any:
    """Perform an async HTTP GET and return parsed JSON on HTTP 200, or None on failure."""
    try:
        session = await get_session()
        async with session.get(url, params=params) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return None


async def _fetch_text(url: str) -> str:
    """Perform an async HTTP GET and return the response text, or "" for a 4xx reply.

    An unreachable site or a 5xx reply raises (TimeoutError or aiohttp.ClientError),
    so callers can tell "nothing there" from "the site is down".
    """
    session = await get_session()
    async with session.get(url) as resp:
        if resp.status >= 500:
            raise aiohttp.ClientError(f"HTTP {resp.status} from {url}")
        if resp.status >= 400:
            return ""
        return await resp.text()


_LOG = logging.getLogger("anibot.utils.data_parser")  # same logger name as before the split


def _join_lines_within_limit(lines: list[str], fallback: str, max_chars: int = 950) -> str:
    """Join lines without splitting HTML/Markdown links past `max_chars`."""
    text = ""
    for line in lines:
        candidate = f"{text}\n{line}" if text else line
        if len(candidate) > max_chars:
            break
        text = candidate
    return text or fallback


def _format_fuzzy_date(fuzzy_date: dict[str, Any] | None) -> str:
    """Format an AniList FuzzyDate dict {year, month, day} into YYYY-M-D or 'Unknown'."""
    if not isinstance(fuzzy_date, dict) or not any(fuzzy_date.values()):
        return "Unknown"
    parts = [str(fuzzy_date[field]) for field in ("year", "month", "day") if fuzzy_date.get(field)]
    return "-".join(parts) if parts else "Unknown"


def _bot_or_anilist_url(bot_username: str, start_param: str, entity_id: Any, fallback_url: str) -> str:
    """Prefer a bot deep link (?start=<param>_<id>); fall back to AniList when either is missing."""
    if bot_username and entity_id:
        return f"https://t.me/{bot_username}?start={start_param}_{entity_id}"
    return fallback_url


def _linked_title_md(item: dict[str, Any]) -> str:
    """Markdown `[Title](bot deep link)` for an anime, AniList when the bot name is unknown."""
    title = _pick_title(item.get("title")).replace("[", "(").replace("]", ")")
    url = _bot_or_anilist_url(
        _bot_username(), "anime", item.get("id"), f"https://anilist.co/anime/{item.get('id')}"
    )
    return f"[{title}]({url})" if item.get("id") else f"`{title}`"


_CARD_BANNER_RE = re.compile(r"^https://img\.anili\.st/media/(\d+)")


def is_adult_card_image(photo_url: str | None) -> bool:
    """True when `photo_url` is the banner of an anime/manga card marked 18+."""
    match = _CARD_BANNER_RE.match(str(photo_url or ""))
    return bool(match and ADULT_MEDIA.get(match[1]))


def card_extras_for(photo_url: str | None) -> str | None:
    """Rich extras stored for the anime/manga card whose banner is `photo_url`."""
    match = _CARD_BANNER_RE.match(str(photo_url or ""))
    return CARD_EXTRAS.get(match[1]) if match else None


def _link_cell(url: str, label: str) -> str:
    return f'<a href="{html_escape(url, quote=True)}">{html_escape(label)}</a>'


def remember_adult_media(media_id: Any, is_adult: Any) -> None:
    """Note whether the card whose banner is `img.anili.st/media/<id>` is 18+ (see
    `is_adult_card_image`). Every parser that hands out such a banner calls this."""
    if not media_id:
        return
    if is_adult:
        ADULT_MEDIA[str(media_id)] = True
    else:
        ADULT_MEDIA.pop(str(media_id), None)


def store_card_extras(media_data: dict[str, Any], kind: str) -> None:
    """Remember the External links section (and 18+ flag) for this card's rich layout."""
    media_id = media_data.get("id")
    if not media_id:
        return
    remember_adult_media(media_id, media_data.get("isAdult"))
    extras = _external_links_rich(media_data, kind)
    if extras:
        CARD_EXTRAS[str(media_id)] = extras
    else:
        CARD_EXTRAS.pop(str(media_id), None)


def _usable_link_url(link: Any, seen: set[str]) -> str | None:
    """An enabled external link's http(s) URL not listed yet, else None."""
    if not isinstance(link, dict) or link.get("isDisabled"):
        return None
    url = str(link.get("url") or "")
    if not url.startswith(("http://", "https://")) or url in seen:
        return None
    return url


def _streaming_button(url: str, site_name: str, language: Any) -> str:
    """A "Where to watch" link button: the site, plus its language when AniList gives one."""
    label = site_name + (f" · {language}" if language else "")
    return f'<tg-button type="url" url="{html_escape(url, quote=True)}">{html_escape(label)}</tg-button>'


def _external_links_rich(media_data: dict[str, Any], kind: str = "anime") -> str | None:
    """Collapsible External links: Where to watch as link buttons, then an Other links table."""
    streaming: list[str] = []
    others: list[tuple[str, str]] = []
    seen: set[str] = set()
    media_id, mal_id = media_data.get("id"), media_data.get("idMal")
    if media_id:
        anilist_url = media_data.get("siteUrl") or f"https://anilist.co/{kind}/{media_id}"
        others.append((_link_cell(anilist_url, "AniList"), "Info"))
    if mal_id:
        others.append((_link_cell(f"https://myanimelist.net/{kind}/{mal_id}", "MyAnimeList"), "Info"))
    for link in media_data.get("externalLinks") or []:
        url = _usable_link_url(link, seen)
        if url is None:
            continue
        seen.add(url)
        site_name = str(link.get("site") or "Link")
        if link.get("type") == "STREAMING":
            streaming.append(_streaming_button(url, site_name, link.get("language")))
        else:
            type_label = html_escape(str(link.get("type") or "").title() or "–")
            others.append((_link_cell(url, site_name), type_label))
    if not seen:  # only the AniList/MAL pair: not worth a section
        return None

    body = _external_links_body(streaming, others)
    count = len(streaming) + len(others)
    return f"<details><summary><b>🔗 External links</b> · {count}</summary>{body}</details>"


def _external_links_body(streaming: list[str], others: list[tuple[str, str]]) -> str:
    """Where to watch button rows and the Other links table of the External links section."""

    def _table(header: tuple[str, str], rows: list[tuple[str, str]]) -> str:
        cells = "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in rows)
        head = f"<tr><th>{header[0]}</th><th>{header[1]}</th></tr>"
        return f"<table bordered striped compact>{head}{cells}</table>"

    body = ""
    if streaming:
        # Rows of three chip-like link buttons.
        rows = "".join(
            '<tg-button-row align="left">' + "".join(streaming[i : i + 3]) + "</tg-button-row>"
            for i in range(0, len(streaming), 3)
        )
        body += "<h4>📺 Where to watch</h4>" + rows
    if others:
        body += "<h4>🌐 Other links</h4>" + _table(("Site", "Type"), others)
    return body
