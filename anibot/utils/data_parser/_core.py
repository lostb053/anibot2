"""Shared state and helpers for the data parser: caches, collections, AniList calls and text formatting."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Any

import aiohttp
from bs4 import BeautifulSoup
from pyrogram.types import InlineKeyboardButton

from ... import BOT_NAME, get_session
from ..db import get_collection
from ..google_trans_new import google_new_transError, google_translator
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
GROUP_UI_COLL = get_collection("GROUP_UI")
_DEFAULT_BULLET = "➤ "
_DEFAULT_CASE = "UPPER"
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

_SCHEDULE_CACHE: dict[int, tuple[str, float, Any]] = {}  # keyed by UTC date ordinal


def clear_reference_caches() -> None:
    """Drop the cached genre/tag lists, filler show index, schedules and group card styles.

    Each is rebuilt from its source on next use. Used by the owner's /resetcache.
    """
    _TAG_CACHE.update(raw=None, sfw=[], nsfw=[], nsfw_lower=set(), expires_at=0.0)
    _FILLER_SHOWS_CACHE.update(index={}, expires_at=0.0, fetcher=None)
    _SCHEDULE_CACHE.clear()
    invalidate_group_ui_cache(None)

# Field labels used in media cards; groups can switch them to UPPER case via /settings.
_UI_LABELS = {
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


# Card style per group, read on every anime/manga card. Cached for 60s like the guard
# checks; the /settings style menu and /dbcleanup invalidate an entry when they write.
_GROUP_UI_CACHE_TTL_SECONDS = 60.0
_GROUP_UI_CACHE: BoundedDict = BoundedDict(maxsize=2000)


def invalidate_group_ui_cache(chat_id: int | str | None = None) -> None:
    """Forget one group's cached card style (or every group's when None)."""
    group_id = _safe_int(chat_id)
    if group_id is None:
        _GROUP_UI_CACHE.clear()
    else:
        _GROUP_UI_CACHE.pop(group_id, None)


async def get_group_ui_settings(chat_id: int | str | None) -> tuple[str, str]:
    """Fetch group bullet and label-case settings by integer _id, skipping DB when None."""
    group_id = _safe_int(chat_id)
    if group_id is None:
        return _DEFAULT_BULLET, _DEFAULT_CASE
    now = time.monotonic()
    cached = _GROUP_UI_CACHE.get(group_id)
    if cached is not None and now < cached[1]:
        return cached[0]
    doc = await GROUP_UI_COLL.find_one({"_id": group_id})
    settings = (_DEFAULT_BULLET, _DEFAULT_CASE)
    if doc is not None:
        raw_bullet = doc.get("bl", "➤")
        bullet = "" if raw_bullet in (None, "None", "") else f"{raw_bullet} "
        case_style = doc.get("cs") or _DEFAULT_CASE
        settings = (bullet, str(case_style))
    _GROUP_UI_CACHE[group_id] = (settings, now + _GROUP_UI_CACHE_TTL_SECONDS)
    return settings


async def get_ui_text(case: str) -> dict[str, str]:
    """Return UI field labels by key (see `_UI_LABELS`), in UPPER or Title case."""
    if case == "UPPER":
        return {key: label.upper() for key, label in _UI_LABELS.items()}
    return dict(_UI_LABELS)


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
    except (google_new_transError, ValueError, TypeError, KeyError, IndexError, OSError):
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


def _build_page_nav_row(
    current_page: int,
    has_next_page: bool,
    prev_callback: str,
    next_callback: str,
) -> list[InlineKeyboardButton]:
    """Build a standard [Prev, Next] inline keyboard row."""
    nav_row: list[InlineKeyboardButton] = []
    if current_page > 1:
        nav_row.append(InlineKeyboardButton("Prev", callback_data=prev_callback))
    if has_next_page:
        nav_row.append(InlineKeyboardButton("Next", callback_data=next_callback))
    return nav_row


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
    """Perform an async HTTP GET and return response text, or empty string on failure."""
    try:
        session = await get_session()
        async with session.get(url) as resp:
            if resp.status >= 400:
                return ""
            return await resp.text()
    except (TimeoutError, aiohttp.ClientError):
        return ""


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
