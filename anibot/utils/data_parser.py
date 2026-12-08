"""AniList GraphQL, Jikan, Chiaki, and AnimeFillerList parsing & formatting utilities."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
from bs4 import BeautifulSoup
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import BOT_NAME, get_session
from .db import get_collection
from .google_trans_new import google_new_transError, google_translator
from .helper import (
    BoundedDict,
    cache_get,
    country_to_flag,
    format_duration_ms,
    get_current_season,
    ordinal_suffix,
    query_anilist_graphql,
    truncate_text,
)

translator = google_translator()
ANIME_DB: BoundedDict = BoundedDict(maxsize=500)
MANGA_DB: BoundedDict = BoundedDict(maxsize=500)
CHAR_DB: BoundedDict = BoundedDict(maxsize=500)
STUDIO_DB: BoundedDict = BoundedDict(maxsize=500)
AIRING_DB: BoundedDict = BoundedDict(maxsize=500)
STAFF_DB: BoundedDict = BoundedDict(maxsize=500)
ARCHIVE_DB: BoundedDict = BoundedDict(maxsize=500)
GROUP_UI_COLL = get_collection("GROUP_UI")
SFW_GROUPS = get_collection("SFW_GROUPS")

_DEFAULT_BULLET = "➤ "
_DEFAULT_CASE = "UPPER"
_FALLBACK_IMAGE_URL = "https://telegra.ph/file/09733b49f3a9d5b147d21.png"
_NOT_FOUND = ["No results Found"]
_TAG_CACHE_TTL_SECONDS = 3600.0
_FILLER_CACHE_TTL_SECONDS = 6 * 3600.0
_SCHEDULE_CACHE_TTL_SECONDS = 30 * 60.0
_TAG_CACHE: dict[str, Any] = {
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


async def _is_sfw_chat(chat_id: int | str | None) -> bool:
    """Return True if chat_id is registered in SFW_GROUPS (keyed by integer _id)."""
    group_id = _safe_int(chat_id)
    if group_id is None:
        return False
    return (await SFW_GROUPS.find_one({"_id": group_id})) is not None


async def get_group_ui_settings(chat_id: int | str | None) -> tuple[str, str]:
    """Fetch group bullet and label-case settings by integer _id, skipping DB when None."""
    group_id = _safe_int(chat_id)
    if group_id is None:
        return _DEFAULT_BULLET, _DEFAULT_CASE
    doc = await GROUP_UI_COLL.find_one({"_id": group_id})
    if doc is not None:
        raw_bullet = doc.get("bl", "➤")
        bullet = "" if raw_bullet in (None, "None", "") else f"{raw_bullet} "
        case_style = doc.get("cs") or _DEFAULT_CASE
        return bullet, str(case_style)
    return _DEFAULT_BULLET, _DEFAULT_CASE


async def get_ui_text(case: str) -> dict[str, str]:
    """Return UI field labels by key (see `_UI_LABELS`), in UPPER or Title case."""
    if case == "UPPER":
        return {key: label.upper() for key, label in _UI_LABELS.items()}
    return dict(_UI_LABELS)


#### Anilist part ####

ANIME_TEMPLATE = """{name}

**ID | MAL ID:** `{media_id}` | `{mal_id}`
{bullet}**{source_label}:** `{source}`
{bullet}**{type_label}:** `{media_format}`{score_line}{duration_line}{user_data}
{status_air}{genres_line}{tags_line}

🎬 {trailer_link}
📖 <a href="{synopsis_url}">Synopsis</a>
📺 <a href="https://t.me/{bot_username}?start=watchlinks_{media_id}">Where to watch</a>
📖 <a href="{site_url}">Official Site</a>
<a href="https://t.me/{bot_username}?start=anirec_{media_id}">Recommendations</a>

{relation_lines}"""


# GraphQL Queries.
ANIME_QUERY = """
query ($id: Int, $idMal:Int, $search: String) {
    Media (id: $id, idMal: $idMal, search: $search, type: ANIME) {
        id
        idMal
        title {
            romaji
            english
            native
        }
        format
        status
        episodes
        duration
        countryOfOrigin
        source (version: 2)
        trailer {
            id
            site
        }
        genres
        tags {
            name
        }
        averageScore
        relations {
            edges {
                node {
                    title {
                        romaji
                        english
                    }
                    id
                    type
                }
                relationType
            }
        }
        nextAiringEpisode {
            timeUntilAiring
            episode
        }
        isAdult
        isFavourite
        mediaListEntry {
            status
            score
            progress
            id
        }
        siteUrl
    }
}
"""

ISADULT = """
query ($id: Int) {
    Media (id: $id) {
        isAdult
    }
}
"""

BROWSE_QUERY = """
query ($s: MediaSeason, $y: Int, $sort: [MediaSort], $isAdult: Boolean) {
    Page {
        media (season: $s, seasonYear: $y, sort: $sort, isAdult: $isAdult) {
            title {
                romaji
            }
            format
        }
    }
}
"""

FAV_ANI_QUERY = """
query ($id: Int, $page: Int) {
    User (id: $id) {
        favourites {
            anime (page: $page, perPage: 10) {
                pageInfo {
                    lastPage
                    hasNextPage
                }
                edges {
                    node {
                        title {
                            romaji
                        }
                        siteUrl
                    }
                }
            }
        }
    }
}
"""

FAV_MANGA_QUERY = """
query ($id: Int, $page: Int) {
    User (id: $id) {
        favourites {
            manga (page: $page, perPage: 10) {
                pageInfo {
                    lastPage
                    hasNextPage
                }
                edges {
                    node {
                        title {
                            romaji
                        }
                        siteUrl
                    }
                }
            }
        }
    }
}
"""

FAV_CHAR_QUERY = """
query ($id: Int, $page: Int) {
    User (id: $id) {
        favourites {
            characters (page: $page, perPage: 10) {
                pageInfo {
                    lastPage
                    hasNextPage
                }
                edges {
                    node {
                        name {
                            full
                        }
                        siteUrl
                    }
                }
            }
        }
    }
}
"""

VIEWER_QUERY = """
query {
    Viewer {
        id
        name
        siteUrl
        statistics {
            anime {
                count
                minutesWatched
                episodesWatched
                meanScore
            }
            manga {
                count
                chaptersRead
                volumesRead
                meanScore
            }
        }
    }
}
"""

USER_QUERY = """
query ($search: String) {
    User (name: $search) {
        id
        name
        siteUrl
        statistics {
            anime {
                count
                minutesWatched
                episodesWatched
                meanScore
            }
            manga {
                count
                chaptersRead
                volumesRead
                meanScore
            }
        }
    }
}
"""

ANIME_MUTATION = """
mutation ($id: Int) {
    ToggleFavourite (animeId: $id) {
        anime {
            pageInfo {
                total
            }
        }
    }
}
"""

MANGA_MUTATION = """
mutation ($id: Int) {
    ToggleFavourite (mangaId: $id) {
        manga {
            pageInfo {
                total
            }
        }
    }
}
"""

STUDIO_MUTATION = """
mutation ($id: Int) {
    ToggleFavourite (studioId: $id) {
        studios {
            pageInfo {
                total
            }
        }
    }
}
"""

CHAR_MUTATION = """
mutation ($id: Int) {
    ToggleFavourite (characterId: $id) {
        characters {
            pageInfo {
                total
            }
        }
    }
}
"""

ANILIST_MUTATION = """
mutation ($id: Int, $status: MediaListStatus) {
    SaveMediaListEntry (mediaId: $id, status: $status) {
        media {
            title {
                romaji
            }
        }
    }
}
"""

ANILIST_MUTATION_UP = """
mutation ($id: [Int], $status: MediaListStatus) {
    UpdateMediaListEntries (ids: $id, status: $status) {
        media {
            title {
                romaji
            }
        }
    }
}
"""

ANILIST_MUTATION_DEL = """
mutation ($id: Int) {
    DeleteMediaListEntry (id: $id) {
        deleted
    }
}
"""

AIR_QUERY = """
query ($search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
        }
        media (search: $search, type: ANIME) {
            id
            title {
                romaji
                english
            }
            status
            countryOfOrigin
            nextAiringEpisode {
                timeUntilAiring
                episode
            }
            siteUrl
            isFavourite
            isAdult
            mediaListEntry {
                status
                id
            }
        }
    }
}
"""

DES_INFO_QUERY = """
query ($id: Int) {
    Media (id: $id) {
        id
        description (asHtml: false)
    }
}
"""

CHA_INFO_QUERY = """
query ($id: Int, $page: Int) {
    Media (id: $id, type: ANIME) {
        id
        characters (page: $page, perPage: 25, sort: ROLE) {
            pageInfo {
                hasNextPage
                lastPage
                total
            }
            edges {
                node {
                    name {
                        full
                    }
                }
                role
            }
        }
    }
}
"""

REL_INFO_QUERY = """
query ($id: Int) {
    Media (id: $id, type: ANIME) {
        id
        relations {
            edges {
                node {
                    title {
                        romaji
                    }
                    type
                }
                relationType
            }
        }
    }
}
"""

PAGE_QUERY = """
query ($search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
        }
        media (search: $search, type: ANIME) {
            id
            idMal
            title {
                romaji
                english
                native
            }
            format
            status
            episodes
            duration
            countryOfOrigin
            source (version: 2)
            trailer {
                id
                site
            }
            genres
            tags {
                name
            }
            averageScore
            relations {
                edges {
                    node {
                        title {
                            romaji
                            english
                        }
                        id
                        type
                    }
                    relationType
                }
            }
            nextAiringEpisode {
                timeUntilAiring
                episode
            }
            isAdult
            isFavourite
            mediaListEntry {
                status
                score
                id
            }
            siteUrl
        }
    }
}
"""

CHARACTER_QUERY = """
query ($id: Int, $search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
        }
        characters (id: $id, search: $search) {
            id
            name {
                full
                native
            }
            image {
                large
            }
            media (type: ANIME) {
                edges {
                    node {
                        title {
                            romaji
                        }
                        type
                    }
                    voiceActors (language: JAPANESE) {
                        name {
                            full
                        }
                        siteUrl
                    }
                }
            }
            isFavourite
            siteUrl
        }
    }
}
"""

MANGA_QUERY = """
query ($search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
        }
        media (search: $search, type: MANGA) {
            id
            title {
                romaji
                english
                native
            }
            format
            countryOfOrigin
            source (version: 2)
            status
            description(asHtml: true)
            chapters
            isFavourite
            mediaListEntry {
                status
                score
                id
            }
            volumes
            averageScore
            siteUrl
            isAdult
        }
    }
}
"""

DESC_INFO_QUERY = """
query ($id: Int) {
    Character (id: $id) {
        image {
            large
        }
        description(asHtml: false)
    }
}
"""

LS_INFO_QUERY = """
query ($id: Int) {
    Character (id: $id) {
        image {
            large
        }
        media (page: 1, perPage: 25) {
            nodes {
                title {
                    romaji
                    english
                }
                type
            }
        }
    }
}
"""

ACTIVITY_QUERY = """
query ($id: Int) {
    Page (perPage: 12) {
        activities (userId: $id, type: MEDIA_LIST, sort: ID_DESC) {
            ...kek
        }
    }
}
fragment kek on ListActivity {
    type
    media {
        title {
            romaji
        }
        siteUrl
    }
    progress
    status
}
"""

TOP_QUERY = """
query ($gnr: String, $page: Int, $isAdult: Boolean) {
    Page (perPage: 15, page: $page) {
        pageInfo {
            lastPage
            total
            hasNextPage
        }
        media (genre: $gnr, sort: SCORE_DESC, type: ANIME, isAdult: $isAdult) {
            title {
                romaji
            }
        }
    }
}
"""

TOPT_QUERY = """
query ($gnr: String, $page: Int, $isAdult: Boolean) {
    Page (perPage: 15, page: $page) {
        pageInfo {
            lastPage
            total
            hasNextPage
        }
        media (tag: $gnr, sort: SCORE_DESC, type: ANIME, isAdult: $isAdult) {
            title {
                romaji
            }
        }
    }
}
"""

ALLTOP_QUERY = """
query ($page: Int, $isAdult: Boolean) {
    Page (perPage: 15, page: $page) {
        pageInfo {
            lastPage
            total
            hasNextPage
        }
        media (sort: SCORE_DESC, type: ANIME, isAdult: $isAdult) {
            title {
                romaji
            }
        }
    }
}
"""

GET_GENRES = """
query {
    GenreCollection
}
"""

GET_TAGS = """
query {
    MediaTagCollection {
        name
        isAdult
    }
}
"""

WATCH_LINKS_QUERY = """
query ($id: Int) {
    Media (id: $id) {
        id
        title {
            romaji
            english
        }
        siteUrl
        externalLinks {
            site
            url
            type
            language
            isDisabled
        }
    }
}
"""

BIRTHDAY_CHARACTERS_QUERY = """
query {
    Page (page: 1, perPage: 25) {
        characters (isBirthday: true, sort: FAVOURITES_DESC) {
            id
            name {
                full
            }
            favourites
            media (perPage: 1, sort: POPULARITY_DESC) {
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

SCORE_MUTATION = """
mutation ($id: Int, $scoreRaw: Int) {
    SaveMediaListEntry (mediaId: $id, scoreRaw: $scoreRaw) {
        id
        status
        score (format: POINT_10_DECIMAL)
    }
}
"""

RECOMMENDATIONS_QUERY = """
query ($id: Int) {
    Media (id: $id) {
        recommendations (perPage: 25) {
            edges {
                node {
                    mediaRecommendation {
                        title {
                            romaji
                        }
                        id
                        siteUrl
                    }
                }
            }
        }
    }
}
"""

STUDIO_QUERY = """
query ($search: String, $page: Int) {
    Page (page: $page, perPage: 1) {
        pageInfo {
            total
            hasNextPage
        }
        studios (search: $search) {
            id
            name
            siteUrl
            isFavourite
        }
    }
}
"""

STUDIO_ANI_QUERY = """
query ($id: Int, $page: Int) {
    Studio (id: $id) {
        name
        media (page: $page, sort: SCORE_DESC) {
            pageInfo {
                total
                lastPage
                hasNextPage
            }
            edges {
                node {
                    title {
                        romaji
                    }
                    seasonYear
                }
            }
        }
    }
}
"""

PROGRESS_QUERY = """
query ($id: Int, $type: MediaType) {
    Media (id: $id, type: $type) {
        id
        type
        title {
            romaji
            english
        }
        episodes
        chapters
        mediaListEntry {
            id
            status
            progress
        }
    }
}
"""

PROGRESS_MUTATION = """
mutation ($id: Int, $progress: Int, $status: MediaListStatus) {
    SaveMediaListEntry (mediaId: $id, progress: $progress, status: $status) {
        id
        status
        progress
    }
}
"""

ARCHIVE_QUERY = """
query ($page: Int, $season: MediaSeason, $seasonYear: Int, $isAdult: Boolean) {
    Page (page: $page, perPage: 10) {
        pageInfo {
            total
            currentPage
            lastPage
            hasNextPage
        }
        media (type: ANIME, seasonYear: $seasonYear, season: $season, sort: POPULARITY_DESC, isAdult: $isAdult) {
            id
            title {
                romaji
                english
            }
            format
            episodes
            averageScore
            isAdult
            siteUrl
        }
    }
}
"""

STAFF_QUERY = """
query ($id: Int, $search: String, $page: Int) {
    Page (page: $page, perPage: 1) {
        pageInfo {
            total
            currentPage
            lastPage
            hasNextPage
        }
        staff (id: $id, search: $search) {
            id
            age
            name {
                full
                native
                alternative
            }
            image {
                large
            }
            gender
            siteUrl
            homeTown
            bloodType
            description
            dateOfBirth {
                year
                month
                day
            }
            dateOfDeath {
                year
                month
                day
            }
            staffMedia (perPage: 10, sort: POPULARITY_DESC) {
                pageInfo {
                    total
                }
                edges {
                    node {
                        id
                        title {
                            romaji
                        }
                        siteUrl
                    }
                    staffRole
                }
            }
            characters (perPage: 10, sort: FAVOURITES_DESC) {
                pageInfo {
                    total
                }
                edges {
                    node {
                        id
                        name {
                            full
                        }
                        siteUrl
                    }
                    role
                    media {
                        title {
                            romaji
                        }
                    }
                }
            }
        }
    }
}
"""


#### Internal Helpers ####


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
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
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


async def _fetch_tag_catalog() -> tuple[list[str], list[str], set[str]]:
    """Fetch and cache AniList SFW/NSFW tag lists for 1 hour to avoid repetitive full-catalog calls."""
    now = time.monotonic()
    if _TAG_CACHE["expires_at"] > now and (_TAG_CACHE["sfw"] or _TAG_CACHE["nsfw"]):
        return _TAG_CACHE["sfw"], _TAG_CACHE["nsfw"], _TAG_CACHE["nsfw_lower"]

    response = await _query_anilist(GET_TAGS, auth=False, user=None)
    tag_entries = ((response.get("data") or {}).get("MediaTagCollection")) or []

    sfw_tags: list[str] = []
    nsfw_tags: list[str] = []
    for entry in tag_entries:
        if not isinstance(entry, dict):
            continue
        tag_name = entry.get("name")
        if not tag_name:
            continue
        if bool(entry.get("isAdult")):
            nsfw_tags.append(str(tag_name))
        else:
            sfw_tags.append(str(tag_name))

    nsfw_lower = {name.lower() for name in nsfw_tags}
    if sfw_tags or nsfw_tags:
        _TAG_CACHE["sfw"] = sfw_tags
        _TAG_CACHE["nsfw"] = nsfw_tags
        _TAG_CACHE["nsfw_lower"] = nsfw_lower
        _TAG_CACHE["expires_at"] = now + _TAG_CACHE_TTL_SECONDS
    return sfw_tags, nsfw_tags, nsfw_lower


#### AniList Data Parsers ####


async def get_studios(
    query: str,
    page: int | str,
    user: int,
    display_user: int | None = None,
    auth: bool = False,
):
    """Search AniList studios with pagination and optional favourite toggle button."""
    page_num = max(1, min(5, int(page)))
    search_term = await _resolve_cached_query(STUDIO_DB, query, "studio")
    if not search_term:
        return ["Not Found"]

    response = await _query_anilist(
        STUDIO_QUERY,
        {"search": search_term, "page": page_num},
        auth=auth,
        user=user,
    )
    page_data = (response.get("data") or {}).get("Page") or {}
    studios = page_data.get("studios") or []
    if not studios:
        return ["Not Found"]

    studio = studios[0]
    studio_id = studio.get("id")
    studio_name = studio.get("name") or "Unknown Studio"
    is_fav = bool(studio.get("isFavourite"))
    site_url = studio.get("siteUrl") or f"https://anilist.co/studio/{studio_id}"
    fav_badge = ", ♥️" if is_fav else ""
    message_text = (
        f"**{studio_name}**{fav_badge}\n\n"
        f"**ID:** {studio_id}\n"
        f"[Website]({site_url})"
    )

    target_user = display_user if display_user else user
    button_rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                "List Animes",
                callback_data=f"stuani_1_{studio_id}_{page_num}_{query}_{auth}_{target_user}",
            )
        ]
    ]
    if auth:
        button_rows.append(
            [
                InlineKeyboardButton(
                    "Remove from Favs" if is_fav else "Add To Favs",
                    callback_data=f"fav_STUDIO_{studio_id}_{query}_{page_num}_{target_user}",
                )
            ]
        )

    has_next = bool((page_data.get("pageInfo") or {}).get("hasNextPage"))
    nav_row = _build_page_nav_row(
        page_num,
        has_next,
        prev_callback=f"pgstudio_{page_num - 1}_{query}_{auth}_{target_user}",
        next_callback=f"pgstudio_{page_num + 1}_{query}_{auth}_{target_user}",
    )
    if nav_row:
        button_rows.append(nav_row)

    return message_text, InlineKeyboardMarkup(button_rows)


async def get_studio_animes(
    studio_id_arg: int | str,
    page: int | str,
    query: str,
    studio_page: int | str,
    user: int,
    display_user: int | None = None,
    auth: bool = False,
):
    """Fetch paginated anime list produced by a specific AniList studio."""
    studio_id = int(studio_id_arg)
    page_num = max(1, min(5, int(page)))
    response = await _query_anilist(
        STUDIO_ANI_QUERY,
        {"id": studio_id, "page": page_num},
        auth=auth,
        user=user,
    )
    studio_data = (response.get("data") or {}).get("Studio") or {}
    media_conn = studio_data.get("media") or {}
    edges = media_conn.get("edges") or []
    if not edges:
        return ["No results found"]

    studio_name = studio_data.get("name") or "Unknown"
    lines = [f"List of animes by {studio_name} studio\n"]
    for edge in edges:
        node = (edge or {}).get("node") or {}
        anime_title = _pick_title(node.get("title"))
        season_year = node.get("seasonYear")
        year_suffix = f" __({season_year})__" if season_year is not None else ""
        lines.append(f"⚬ `{anime_title}`{year_suffix}")

    target_user = display_user if display_user else user
    has_next = bool((media_conn.get("pageInfo") or {}).get("hasNextPage"))
    button_rows: list[list[InlineKeyboardButton]] = []
    nav_row = _build_page_nav_row(
        page_num,
        has_next,
        prev_callback=f"stuani_{page_num - 1}_{studio_id}_{studio_page}_{query}_{auth}_{target_user}",
        next_callback=f"stuani_{page_num + 1}_{studio_id}_{studio_page}_{query}_{auth}_{target_user}",
    )
    if nav_row:
        button_rows.append(nav_row)
    button_rows.append(
        [
            InlineKeyboardButton(
                "Back",
                callback_data=f"pgstudio_{studio_page}_{query}_{auth}_{target_user}",
            )
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(button_rows)


async def get_all_tags(text: str | None = None) -> str:
    """Return formatted list of SFW (or NSFW if 'nsfw' in text) AniList media tags."""
    sfw_tags, nsfw_tags, _ = await _fetch_tag_catalog()
    want_nsfw = text is not None and "nsfw" in text.lower()
    selected_tags = nsfw_tags if want_nsfw else sfw_tags
    if not selected_tags:
        return "**Tags List:**\n\nNo tags available."
    return f"**Tags List:**\n\n`{', '.join(selected_tags)}`"


async def get_all_genres() -> str:
    """Return formatted list of all AniList genres."""
    response = await _query_anilist(GET_GENRES, auth=False)
    genres = ((response.get("data") or {}).get("GenreCollection")) or []
    if not genres:
        return "**Genres List:**\n\nNo genres available."
    formatted_genres = "\n".join(f"`{genre}`" for genre in genres if genre)
    return f"**Genres List:**\n\n{formatted_genres}\n"


async def get_user_activity(
    id_: int | str,
    user: int,
    display_user: int | None = None,
) -> list[Any]:
    """Fetch recent media list activity for an AniList user."""
    anilist_user_id = int(id_)
    response = await _query_anilist(
        ACTIVITY_QUERY,
        {"id": anilist_user_id},
        auth=True,
        user=user,
    )
    activities = (((response.get("data") or {}).get("Page") or {}).get("activities")) or []
    activity_lines: list[str] = []

    for entry in activities:
        if not isinstance(entry, dict):
            continue
        media_info = entry.get("media")
        if not isinstance(media_info, dict):
            continue
        title = _pick_title(media_info.get("title"))
        site_url = media_info.get("siteUrl") or ""
        linked_name = f"[{title}]({site_url})" if site_url else f"**{title}**"

        raw_status = str(entry.get("status") or "").strip()
        if not raw_status:
            continue
        status_label = raw_status.capitalize()
        progress = entry.get("progress")

        if raw_status in ("watched episode", "read chapter"):
            progress_part = f"{progress} of " if progress is not None else ""
            activity_lines.append(f"⚬ {status_label} {progress_part}{linked_name}")
        else:
            preposition = "at" if raw_status == "dropped" else "of"
            progress_part = f" {progress} {preposition} " if progress is not None else " "
            activity_lines.append(f"⚬ {status_label}{progress_part}{linked_name}")

    activity_text = (
        "\n".join(activity_lines) + "\n"
        if activity_lines
        else "No recent activity found."
    )
    target_user = user if display_user is None else display_user
    back_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Back", callback_data=f"getusrbc_{target_user}")]]
    )
    return [
        f"https://img.anili.st/user/{anilist_user_id}?a={time.time()}",
        activity_text,
        back_markup,
    ]


async def get_recommendations(id_: int | str) -> str:
    """Fetch recommended anime related to a given AniList media ID."""
    media_id = _safe_int(id_)
    if media_id is None:
        return "Invalid anime ID."
    response = await _query_anilist(RECOMMENDATIONS_QUERY, {"id": media_id})
    media_data = (response.get("data") or {}).get("Media") or {}
    rec_edges = ((media_data.get("recommendations") or {}).get("edges")) or []

    bot_user = _bot_username()
    blocks: list[str] = []
    total_chars = len("Recommended animes:\n\n")

    for edge in rec_edges:
        node = (edge or {}).get("node") or {}
        rec_media = node.get("mediaRecommendation")
        if not isinstance(rec_media, dict) or not rec_media.get("id"):
            continue
        title = _pick_title(rec_media.get("title"))
        rec_id = rec_media["id"]
        site_url = rec_media.get("siteUrl") or f"https://anilist.co/anime/{rec_id}"
        entry_block = (
            f"**{title}**\n"
            f" ➥[Synopsis](https://t.me/{bot_user}?start=anime_{rec_id})\n"
            f" ➥[Official Site]({site_url})\n\n"
        )
        if total_chars + len(entry_block) > 4000:
            break
        blocks.append(entry_block)
        total_chars += len(entry_block)

    if not blocks:
        return "No Recommendations available related to given anime!!!"
    return "Recommended animes:\n\n" + "".join(blocks)


async def get_top_animes(
    genre_or_tag_arg: str,
    page: int | str,
    user: int,
    sfw: bool = False,
    cid: int | None = None,
):
    """Fetch top-scored anime overall or filtered by genre/tag.

    Returns:
        1-element `[error_msg]` on failure, or `([caption_text, has_next], image_url)` on success.
    """
    page_num = max(1, min(5, _safe_int(page, 1) or 1))
    genre_or_tag = (genre_or_tag_arg or "None").strip()
    effective_sfw = bool(sfw) or await _is_sfw_chat(cid)
    is_nsfw = False

    if genre_or_tag == "None":
        all_vars: dict[str, Any] = {"page": page_num}
        if effective_sfw:
            all_vars["isAdult"] = False
        response = await _query_anilist(
            ALLTOP_QUERY,
            all_vars,
            auth=False,
            user=user,
        )
        header = "Top animes:\n\n"
        page_data = (response.get("data") or {}).get("Page") or {}
        media_items = page_data.get("media") or []
        if not media_items:
            return list(_NOT_FOUND)
    else:
        variables: dict[str, Any] = {"gnr": genre_or_tag.lower(), "page": page_num}
        if effective_sfw:
            variables["isAdult"] = False
        header = f"Top animes for genre `{genre_or_tag.capitalize()}`:\n\n"
        response = await _query_anilist(TOP_QUERY, variables, auth=False, user=user)
        page_data = (response.get("data") or {}).get("Page") or {}
        media_items = page_data.get("media") or []

        if media_items:
            is_nsfw = genre_or_tag.lower() == "hentai"
        else:
            header = f"Top animes for tag `{genre_or_tag.capitalize()}`:\n\n"
            response = await _query_anilist(TOPT_QUERY, variables, auth=False, user=user)
            page_data = (response.get("data") or {}).get("Page") or {}
            media_items = page_data.get("media") or []
            if not media_items:
                return list(_NOT_FOUND)
            _, _, nsfw_lower_set = await _fetch_tag_catalog()
            is_nsfw = genre_or_tag.lower() in nsfw_lower_set

    title_lines = [
        f"⚬ `{_pick_title(item.get('title'))}`"
        for item in media_items
        if isinstance(item, dict)
    ]
    page_info = page_data.get("pageInfo") or {}
    total_count = page_info.get("total", len(title_lines))
    message_text = (
        f"{header}" + "\n".join(title_lines) + f"\n\nTotal available animes: `{total_count}`"
    )

    has_next = bool(page_info.get("hasNextPage"))
    nav_row = _build_page_nav_row(
        page_num,
        has_next,
        prev_callback=f"topanimu_{genre_or_tag}_{page_num - 1}_{user}",
        next_callback=f"topanimu_{genre_or_tag}_{page_num + 1}_{user}",
    )
    markup = InlineKeyboardMarkup([nav_row]) if nav_row else None
    return [message_text, is_nsfw], markup


async def get_user_favourites(
    id_: int | str,
    user: int,
    req: str,
    page: int | str,
    show_back: str,
    display_user: int | None = None,
) -> list[Any]:
    """Fetch paginated favourite anime, characters, or manga for an AniList user."""
    anilist_user_id = int(id_)
    page_num = max(1, min(5, int(page)))

    fav_config = {
        "ANIME": (FAV_ANI_QUERY, "anime", "Favourite Animes:\n\n"),
        "CHAR": (FAV_CHAR_QUERY, "characters", "Favourite Characters:\n\n"),
    }
    query, fav_field, heading = fav_config.get(
        req, (FAV_MANGA_QUERY, "manga", "Favourite Manga:\n\n")
    )

    response = await _query_anilist(
        query,
        {"id": anilist_user_id, "page": page_num},
        auth=True,
        user=int(user),
    )
    favourites_root = (((response.get("data") or {}).get("User") or {}).get("favourites")) or {}
    fav_data = favourites_root.get(fav_field) or {}
    edges = fav_data.get("edges") or []

    entry_lines: list[str] = []
    for edge in edges:
        node = (edge or {}).get("node") or {}
        if req == "CHAR":
            item_name = (node.get("name") or {}).get("full") or "Unknown"
        else:
            item_name = _pick_title(node.get("title"))
        site_url = node.get("siteUrl") or ""
        if site_url:
            entry_lines.append(f"⚬ [{item_name}]({site_url})")
        else:
            entry_lines.append(f"⚬ {item_name}")

    body = "\n".join(entry_lines) + "\n" if entry_lines else "No favourites added yet.\n"
    message_text = heading + body

    target_user = user if display_user is None else display_user
    has_next = bool((fav_data.get("pageInfo") or {}).get("hasNextPage"))
    button_rows: list[list[InlineKeyboardButton]] = []
    nav_row = _build_page_nav_row(
        page_num,
        has_next,
        prev_callback=f"myfavqry_{req}_{anilist_user_id}_{page_num - 1}_{show_back}_{target_user}",
        next_callback=f"myfavqry_{req}_{anilist_user_id}_{page_num + 1}_{show_back}_{target_user}",
    )
    if nav_row:
        button_rows.append(nav_row)
    button_rows.append(
        [
            InlineKeyboardButton(
                "Back",
                callback_data=f"myfavs_{anilist_user_id}_{show_back}_{target_user}",
            )
        ]
    )
    return [
        f"https://img.anili.st/user/{anilist_user_id}?a={time.time()}",
        message_text,
        InlineKeyboardMarkup(button_rows),
    ]


async def get_featured_in_lists(
    idm: int | str,
    req: str,
    auth: bool = False,
    user: int | None = None,
    page: int = 0,
):
    """Fetch 0-indexed page of anime or manga appearances for an AniList character."""
    page_idx = max(0, int(page))
    response = await _query_anilist(
        LS_INFO_QUERY,
        {"id": int(idm)},
        auth=auth,
        user=user,
    )
    char_data = (response.get("data") or {}).get("Character") or {}
    media_nodes = ((char_data.get("media") or {}).get("nodes")) or []
    image_url = (char_data.get("image") or {}).get("large") or _FALLBACK_IMAGE_URL

    target_media_type = "ANIME" if req == "ANI" else "MANGA"
    heading = "ANIMES:\n\n" if req == "ANI" else "MANGAS:\n\n"

    matching_lines = [
        f"• __{_pick_title(node.get('title'), prefer_english=True)}__\n"
        for node in media_nodes
        if isinstance(node, dict) and node.get("type") == target_media_type
    ]
    total = len(matching_lines)
    page_slice = matching_lines[15 * page_idx : 15 * (page_idx + 1)]
    if not page_slice:
        return False, image_url
    return [heading + "".join(page_slice), total], image_url


_MEDIA_SECTION_QUERIES = {"desc": DES_INFO_QUERY, "char": CHA_INFO_QUERY}


def _cast_list(media_data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Format a media's character cast as "• `Name` (ROLE)" lines plus its pageInfo."""
    characters_conn = media_data.get("characters") or {}
    char_lines = [
        f"• `{((edge.get('node') or {}).get('name') or {}).get('full') or 'Unknown'}` "
        f"({edge.get('role') or 'UNKNOWN'})"
        for edge in characters_conn.get("edges") or []
        if isinstance(edge, dict)
    ]
    page_info = characters_conn.get("pageInfo") or {
        "hasNextPage": False,
        "lastPage": 1,
        "total": len(char_lines),
    }
    return "\n".join(char_lines), page_info


def _related_series(media_data: dict[str, Any]) -> str:
    """Format a media's relations as "• Title (TYPE) `RELATION`" lines."""
    relation_lines: list[str] = []
    for edge in ((media_data.get("relations") or {}).get("edges")) or []:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node") or {}
        rel_title = _pick_title(node.get("title"))
        rel_media_type = node.get("type") or "UNKNOWN"
        rel_kind = edge.get("relationType") or "RELATED"
        relation_lines.append(f"• {rel_title} ({rel_media_type}) `{rel_kind}`")
    return "\n".join(relation_lines) + "\n" if relation_lines else "No related series found."


async def get_additional_info(
    entity_id: int | str,
    category: str,
    section: str | None = None,
    auth: bool = False,
    user: int | None = None,
    page: int = 0,
):
    """Fetch one extra section for a media (category "ANI") or character (any other category).

    section "desc" -> (image_url, synopsis or None)            [media or character]
    section "char" -> (banner_url, cast_text, page_info)        [media only]
    anything else  -> (banner_url, related_series_text)         [media only]
    """
    entity_id = int(entity_id)
    variables: dict[str, Any] = {"id": entity_id}
    if section == "char":
        variables["page"] = max(1, int(page))

    is_media = category == "ANI"
    query = _MEDIA_SECTION_QUERIES.get(section, REL_INFO_QUERY) if is_media else DESC_INFO_QUERY
    response = await _query_anilist(query, variables, auth=auth, user=user)
    raw_data = response.get("data") or {}
    entity_data = (raw_data.get("Media") if is_media else raw_data.get("Character")) or {}
    media_pic = f"https://img.anili.st/media/{entity_id}"

    if section == "desc":
        cleaned_desc, _ = _clean_description(entity_data.get("description"))
        synopsis: str | None = cleaned_desc if cleaned_desc else None
        if synopsis:
            synopsis = await _translate_if_configured(synopsis)
        image_url = (
            media_pic
            if is_media
            else ((entity_data.get("image") or {}).get("large") or _FALLBACK_IMAGE_URL)
        )
        return image_url, synopsis

    if section == "char":
        cast_text, page_info = _cast_list(entity_data)
        return media_pic, cast_text, page_info

    return media_pic, _related_series(entity_data)


def _extract_relations(
    edges: list[dict[str, Any]],
    ui_labels: dict[str, str],
) -> tuple[str, int | str, str, int | str]:
    """Extract first anime prequel and sequel lines and IDs from relation edges."""
    prequel_line, prequel_id = "", "None"
    sequel_line, sequel_id = "", "None"
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node") or {}
        if node.get("type") != "ANIME":
            continue
        rel_type = edge.get("relationType")
        rel_title = _pick_title(node.get("title"), prefer_english=True)
        node_id = node.get("id") if node.get("id") is not None else "None"
        if rel_type == "PREQUEL" and prequel_id == "None":
            prequel_line = f"**{ui_labels['prequel']}:** `{rel_title}`\n"
            prequel_id = node_id
        elif rel_type == "SEQUEL" and sequel_id == "None":
            sequel_line = f"**{ui_labels['sequel']}:** `{rel_title}`\n"
            sequel_id = node_id
    return prequel_line, prequel_id, sequel_line, sequel_id


def _format_user_entry(
    media_data: dict[str, Any],
    auth: bool,
    fav_suffix: str,
    bullet: str,
    ui_labels: dict[str, str],
    trailing_newline: bool = False,
) -> tuple[bool, int | str, str]:
    """Format the authenticated user's media list status and score line."""
    if not auth:
        return False, "", ""
    list_entry = media_data.get("mediaListEntry")
    if not isinstance(list_entry, dict):
        if fav_suffix:
            line = f"{bullet}**{ui_labels['user_data']}:** `{fav_suffix.lstrip(', ')}`"
            formatted = f"{line}\n" if trailing_newline else f"\n{line}"
            return False, "", formatted
        return False, "", ""
    entry_score = list_entry.get("score")
    entry_progress = list_entry.get("progress") or 0
    if entry_progress > 0:
        unit = " Chapters read" if media_data.get("type") == "MANGA" else "EPs watched"
        progress_suffix = f", {entry_progress}{unit}"
    else:
        progress_suffix = ""
    score_suffix = f" and scored {entry_score}" if entry_score else ""
    entry_status = list_entry.get("status") or "UNKNOWN"
    entry_id = list_entry.get("id", "")
    line = f"{bullet}**{ui_labels['user_data']}:** `{entry_status}{progress_suffix}{fav_suffix}{score_suffix}`"
    formatted = f"{line}\n" if trailing_newline else f"\n{line}"
    return True, entry_id, formatted


def _format_airing_status(
    media_data: dict[str, Any],
    bullet: str,
    ui_labels: dict[str, str],
) -> str:
    """Format anime airing status and next airing countdown line."""
    status = media_data.get("status") or "N/A"
    episodes = media_data.get("episodes")
    next_airing = media_data.get("nextAiringEpisode")
    if isinstance(next_airing, dict):
        seconds_left = max(0, int(next_airing.get("timeUntilAiring") or 0))
        countdown = format_duration_ms(seconds_left * 1000) or "Airing now"
        ep_num = next_airing.get("episode") or "?"
        air_summary = f"{countdown} | {ep_num}{ordinal_suffix(str(ep_num))} eps"
        return f"{bullet}**{ui_labels['status']}:** `{status}`\n{bullet}**{ui_labels['next_airing']}:** `{air_summary}`"
    eps_suffix = f"` | `{episodes} eps" if episodes is not None else ""
    return f"{bullet}**{ui_labels['status']}:** `{status}{eps_suffix}`"


async def _format_anime_card(
    media_data: dict[str, Any],
    chat_id: int | None,
    auth: bool,
    compact_name: bool = False,
):
    """Build the formatted caption, banner URL, metadata list, and prequel/sequel IDs for an anime."""
    media_id = media_data.get("id")
    mal_id = media_data.get("idMal") or "N/A"
    media_format = media_data.get("format") or "N/A"
    duration = media_data.get("duration")
    country_flag = country_to_flag(media_data.get("countryOfOrigin"))
    source = media_data.get("source") or "N/A"
    is_adult = bool(media_data.get("isAdult"))
    site_url = media_data.get("siteUrl") or f"https://anilist.co/anime/{media_id}"
    score = media_data.get("averageScore")

    bullet, case_style = await get_group_ui_settings(chat_id)
    ui_labels = await get_ui_text(case_style)

    score_line = f"\n{bullet}**{ui_labels['score']}:** `{score}%` 🌟" if score is not None else ""
    tag_names = [
        str(tag["name"])
        for tag in (media_data.get("tags") or [])
        if isinstance(tag, dict) and tag.get("name")
    ]
    tags_line = f"\n{bullet}**{ui_labels['tags']}:** `{', '.join(tag_names[:5])}`" if tag_names else ""

    genres = [str(g) for g in (media_data.get("genres") or []) if g]
    genres_line = f"\n{bullet}**{ui_labels['genres']}:** `{', '.join(genres)}`" if genres else ""

    is_fav = bool(media_data.get("isFavourite"))
    fav_suffix = ", ❤️" if is_fav else ""
    in_list, list_entry_id, user_data_line = _format_user_entry(
        media_data, auth, fav_suffix, bullet, ui_labels
    )

    heading_name = _format_media_heading(
        country_flag, media_data.get("title"), compact=compact_name
    )
    relation_edges = ((media_data.get("relations") or {}).get("edges")) or []
    prequel_line, prequel_id, sequel_line, sequel_id = _extract_relations(
        relation_edges, ui_labels
    )
    bot_user = _bot_username()
    synopsis_url = f"https://t.me/{bot_user}/?start=des_ANI_{media_id}_desc"
    duration_line = (
        f"\n{bullet}**{ui_labels['duration']}:** `{duration} min/ep`"
        if duration is not None
        else ""
    )
    status_air = _format_airing_status(media_data, bullet, ui_labels)

    trailer = media_data.get("trailer")
    trailer_link = (
        f"<a href='https://youtu.be/{trailer['id']}'>Trailer</a>"
        if isinstance(trailer, dict) and trailer.get("site") == "youtube" and trailer.get("id")
        else "N/A"
    )
    banner_url = f"https://img.anili.st/media/{media_id}"

    try:
        caption = ANIME_TEMPLATE.format(
            name=heading_name,
            media_id=media_id,
            mal_id=mal_id,
            bullet=bullet,
            source_label=ui_labels["source"],
            source=source,
            type_label=ui_labels["type"],
            media_format=media_format,
            score_line=score_line,
            duration_line=duration_line,
            user_data=user_data_line,
            status_air=status_air,
            genres_line=genres_line,
            tags_line=tags_line,
            trailer_link=trailer_link,
            synopsis_url=synopsis_url,
            site_url=site_url,
            bot_username=bot_user,
            relation_lines=f"{prequel_line}{sequel_line}",
        )
    except KeyError as missing_key:
        return None, f"{missing_key}", None, None, None

    meta = [media_id, in_list, list_entry_id, is_fav, str(is_adult)]
    return banner_url, caption, meta, prequel_id, sequel_id


async def get_anime(
    vars_: dict[str, Any],
    auth: bool = False,
    user: int | None = None,
    cid: int | None = None,
):
    """Fetch a single anime entry by search term or AniList/MAL ID."""
    response = await _query_anilist(ANIME_QUERY, vars_, auth=auth, user=user)
    error_msg = _extract_error_message(response)
    if error_msg:
        return [f"[{error_msg}]"]

    media_data = (response.get("data") or {}).get("Media")
    if not isinstance(media_data, dict):
        return list(_NOT_FOUND)

    banner_url, caption, meta, prequel_id, sequel_id = await _format_anime_card(
        media_data, cid, auth, compact_name=False
    )
    if banner_url is None:
        return [caption]
    return banner_url, caption, meta, prequel_id, sequel_id


async def get_anilist(
    qdb: str,
    page: int | str,
    auth: bool = False,
    user: int | None = None,
    cid: int | None = None,
):
    """Fetch paginated anime search results using a cached query key."""
    search_term = await _resolve_cached_query(ANIME_DB, qdb, "anime")
    if not search_term:
        return list(_NOT_FOUND)

    response = await _query_anilist(
        PAGE_QUERY,
        {"search": search_term, "page": max(1, int(page))},
        auth=auth,
        user=user,
    )
    page_data = (response.get("data") or {}).get("Page") or {}
    media_list = page_data.get("media") or []
    if not media_list:
        return list(_NOT_FOUND)

    banner_url, caption, meta, _, _ = await _format_anime_card(
        media_list[0], cid, auth, compact_name=True
    )
    if banner_url is None:
        return [caption]
    has_next = bool((page_data.get("pageInfo") or {}).get("hasNextPage"))
    return banner_url, [caption, has_next], meta


async def get_character(
    query: str,
    page: int | str,
    auth: bool = False,
    user: int | None = None,
):
    """Fetch paginated character details including Japanese voice actors."""
    search_term = await _resolve_cached_query(CHAR_DB, query, "character")
    if not search_term:
        return list(_NOT_FOUND)

    response = await _query_anilist(
        CHARACTER_QUERY,
        {"search": search_term, "page": max(1, int(page))},
        auth=auth,
        user=user,
    )
    page_data = (response.get("data") or {}).get("Page") or {}
    characters = page_data.get("characters") or []
    if not characters:
        return list(_NOT_FOUND)

    char_data = characters[0]
    char_id = char_data.get("id")
    name_info = char_data.get("name") or {}
    full_name = name_info.get("full") or "Unknown"
    native_name = name_info.get("native")
    image_url = (char_data.get("image") or {}).get("large") or _FALLBACK_IMAGE_URL
    site_url = char_data.get("siteUrl") or f"https://anilist.co/character/{char_id}"
    is_fav = bool(char_data.get("isFavourite"))

    voice_actors: list[str] = []
    media_edges = ((char_data.get("media") or {}).get("edges")) or []
    for edge in media_edges:
        if not isinstance(edge, dict):
            continue
        for actor in edge.get("voiceActors") or []:
            if not isinstance(actor, dict):
                continue
            actor_name = (actor.get("name") or {}).get("full")
            if not actor_name:
                continue
            actor_url = actor.get("siteUrl")
            formatted_actor = f"[{actor_name}]({actor_url})" if actor_url else actor_name
            if formatted_actor not in voice_actors:
                voice_actors.append(formatted_actor)

    displayed_vas = voice_actors[:10]
    if len(displayed_vas) > 1:
        va_joined = f"{', '.join(displayed_vas[:-1])} and {displayed_vas[-1]}"
        va_section = f"\n**Voice Actors:** {va_joined}\n"
    elif len(displayed_vas) == 1:
        va_section = f"\n**Voice Actors:** {displayed_vas[0]}\n"
    else:
        va_section = ""

    native_line = f"__{native_name}__\n" if native_name else ""
    caption_text = (
        f"\n{native_line}"
        f"(`{full_name}`)\n"
        f"**ID:** {char_id}\n"
        f"{va_section}\n"
        f"<a href='{site_url}'>Visit Website</a>"
    )
    has_next = bool((page_data.get("pageInfo") or {}).get("hasNextPage"))
    return image_url, [caption_text, has_next], [char_id, is_fav]


async def get_browse(
    tab: str,
    sfw: bool = False,
    cid: int | None = None,
) -> str:
    """Browse seasonal trending, popular, or upcoming anime."""
    mode = (tab or "trending").lower()
    current_season, current_year = get_current_season(future=(mode == "upcoming"))
    sort_order = "TRENDING_DESC" if mode == "trending" else "POPULARITY_DESC"
    effective_sfw = bool(sfw) or await _is_sfw_chat(cid)

    variables: dict[str, Any] = {
        "s": current_season,
        "y": current_year,
        "sort": sort_order,
    }
    if effective_sfw:
        variables["isAdult"] = False

    response = await _query_anilist(BROWSE_QUERY, variables)
    media_items = (((response.get("data") or {}).get("Page") or {}).get("media")) or []

    allowed_formats = {"TV", "MOVIE", "ONA"}
    anime_lines = [
        f"• `{_pick_title(item.get('title'))}`"
        for item in media_items
        if isinstance(item, dict) and item.get("format") in allowed_formats
    ]
    heading = f"{mode.capitalize()} animes in {current_season} {current_year}:\n\n"
    if not anime_lines:
        return f"{heading}No anime found."
    return heading + "\n".join(anime_lines[:20])


async def get_manga(
    qdb: str,
    page: int | str,
    auth: bool = False,
    user: int | None = None,
    cid: int | None = None,
):
    """Fetch paginated manga search results with sanitized description and user list metadata."""
    search_term = await _resolve_cached_query(MANGA_DB, qdb, "manga")
    if not search_term:
        return list(_NOT_FOUND)

    response = await _query_anilist(
        MANGA_QUERY,
        {"search": search_term, "page": max(1, int(page))},
        auth=auth,
        user=user,
    )
    page_data = (response.get("data") or {}).get("Page") or {}
    media_list = page_data.get("media") or []
    if not media_list:
        return list(_NOT_FOUND)

    manga = media_list[0]
    media_id = manga.get("id")
    status = manga.get("status") or "N/A"
    volumes = manga.get("volumes") if manga.get("volumes") is not None else "N/A"
    chapters = manga.get("chapters") if manga.get("chapters") is not None else "N/A"
    score = manga.get("averageScore") if manga.get("averageScore") is not None else "N/A"
    site_url = manga.get("siteUrl") or f"https://anilist.co/manga/{media_id}"
    media_format = manga.get("format") or "N/A"
    source = manga.get("source") or "N/A"
    country_flag = country_to_flag(manga.get("countryOfOrigin"))
    is_fav = bool(manga.get("isFavourite"))
    is_adult = bool(manga.get("isAdult"))

    description, was_truncated = _clean_description(
        manga.get("description"),
        max_length=500,
        code_safe=True,
    )
    more_info_link = (
        # AniList shares Media(id) across ANIME and MANGA, so `des_ANI_` resolves both cleanly.
        f"[Click for more info](https://t.me/{_bot_username()}/?start=des_ANI_{media_id}_desc)"
        if was_truncated
        else ""
    )
    if description:
        translated = await _translate_if_configured(description)
        if translated:
            description = translated.replace("`", "'")

    bullet, case_style = await get_group_ui_settings(cid)
    ui_labels = await get_ui_text(case_style)

    fav_suffix = ", ❤️" if is_fav else ""
    in_list, list_entry_id, user_data_line = _format_user_entry(
        manga, auth, fav_suffix, bullet, ui_labels, trailing_newline=True
    )
    heading_name = _format_media_heading(country_flag, manga.get("title"), compact=False)

    formatted_desc = f"`{description}`" if description else "`N/A`"
    caption = (
        f"{heading_name}\n\n"
        f"{bullet}**ID:** `{media_id}`\n"
        f"{bullet}**{ui_labels['status']}:** `{status}`\n"
        f"{bullet}**{ui_labels['volumes']}:** `{volumes}`\n"
        f"{bullet}**{ui_labels['chapters']}:** `{chapters}`\n"
        f"{bullet}**{ui_labels['score']}:** `{score}`\n"
        f"{bullet}**{ui_labels['type']}:** `{media_format}`\n"
        f"{bullet}**{ui_labels['source']}:** `{source}`\n"
        f"{user_data_line}"
        f"\n**{ui_labels['description']}**: {formatted_desc}\n\n{more_info_link}"
    )

    banner_url = f"https://img.anili.st/media/{media_id}"
    has_next = bool((page_data.get("pageInfo") or {}).get("hasNextPage"))
    meta = [media_id, in_list, list_entry_id, is_fav, str(is_adult)]
    return banner_url, [caption, has_next, site_url], meta


async def get_airing(
    query: str,
    page: int | str,
    auth: bool = False,
    user: int | None = None,
):
    """Fetch paginated airing countdown details for an anime query."""
    search_term = await _resolve_cached_query(AIRING_DB, query, "airing")
    if not search_term:
        return list(_NOT_FOUND)

    response = await _query_anilist(
        AIR_QUERY,
        {"search": search_term, "page": max(1, int(page))},
        auth=auth,
        user=user,
    )
    error_msg = _extract_error_message(response)
    if error_msg:
        return [error_msg]

    page_data = (response.get("data") or {}).get("Page") or {}
    media_list = page_data.get("media") or []
    if not media_list:
        return list(_NOT_FOUND)

    anime = media_list[0]
    media_id = anime.get("id")
    title = _pick_title(anime.get("title"), prefer_english=True)
    status = anime.get("status") or "N/A"
    country_flag = country_to_flag(anime.get("countryOfOrigin"))
    cover_img = f"https://img.anili.st/media/{media_id}"
    is_fav = bool(anime.get("isFavourite"))
    is_adult = bool(anime.get("isAdult"))

    in_list = False
    list_entry_id: int | str = ""
    user_data_line = ""
    if auth:
        list_entry = anime.get("mediaListEntry")
        if isinstance(list_entry, dict):
            in_list = True
            list_entry_id = list_entry.get("id", "")
            user_data_line = f"**USER DATA:** `{list_entry.get('status') or 'UNKNOWN'}`\n"

    caption = (
        f"[{country_flag}] **{title}**\n\n"
        f"**ID:** `{media_id}`\n"
        f"**Status:** `{status}`\n"
        f"{user_data_line}"
    )

    next_airing = anime.get("nextAiringEpisode")
    if isinstance(next_airing, dict):
        seconds_left = max(0, int(next_airing.get("timeUntilAiring") or 0))
        episode = next_airing.get("episode") or "?"
        ordinal = ordinal_suffix(episode)
        countdown = format_duration_ms(seconds_left * 1000) or "Airing now"
        caption += f"Airing Episode `{episode}{ordinal}` in `{countdown}`"

    site_url = anime.get("siteUrl") or f"https://anilist.co/anime/{media_id}"
    has_next = bool((page_data.get("pageInfo") or {}).get("hasNextPage"))
    meta = [media_id, in_list, list_entry_id, is_fav, str(is_adult)]
    return [cover_img, caption], [site_url, has_next], meta


async def toggle_favourites(id_: int, media: str, user: int) -> str:
    """Toggle an anime, manga, character, or studio in the user's AniList favourites."""
    mutation_map = {
        "ANIME": ANIME_MUTATION,
        "AIRING": ANIME_MUTATION,
        "CHARACTER": CHAR_MUTATION,
        "MANGA": MANGA_MUTATION,
    }
    mutation = mutation_map.get(media, STUDIO_MUTATION)
    response = await _query_anilist(
        mutation,
        {"id": int(id_)},
        auth=True,
        user=int(user),
    )
    toggled = (response.get("data") or {}).get("ToggleFavourite")
    return "ok" if toggled is not None else "failed"


async def get_user(
    vars_: dict[str, Any] | None,
    req: str,
    user: int,
    display_user: int | str | None = None,
) -> list[Any]:
    """Fetch AniList user statistics card for /user or authenticated /flex."""
    is_public_lookup = "user" in str(req).split("@", 1)[0].lower()
    query = USER_QUERY if is_public_lookup else VIEWER_QUERY
    response = await _query_anilist(
        query,
        vars_ or {},
        auth=not is_public_lookup,
        user=int(user) if (not is_public_lookup and user is not None) else None,
    )
    error_msg = _extract_error_message(response)
    if error_msg:
        return [error_msg]

    root_key = "User" if is_public_lookup else "Viewer"
    user_data = (response.get("data") or {}).get(root_key)
    if not isinstance(user_data, dict) or not user_data.get("id"):
        return ["User not found or authorization expired."]

    user_id = user_data["id"]
    statistics = user_data.get("statistics") or {}
    anime_stats = statistics.get("anime") or {}
    manga_stats = statistics.get("manga") or {}

    stats_caption = (
        "\n**Anime Stats**:\n\n"
        f"Total Anime Watched: `{anime_stats.get('count', 0)}`\n"
        f"Total Episode Watched: `{anime_stats.get('episodesWatched', 0)}`\n"
        f"Total Time Spent: `{anime_stats.get('minutesWatched', 0)}`\n"
        f"Average Score: `{anime_stats.get('meanScore', 0)}`\n\n"
        "**Manga Stats**:\n\n"
        f"Total Manga Read: `{manga_stats.get('count', 0)}`\n"
        f"Total Chapters Read: `{manga_stats.get('chaptersRead', 0)}`\n"
        f"Total Volumes Read: `{manga_stats.get('volumesRead', 0)}`\n"
        f"Average Score: `{manga_stats.get('meanScore', 0)}`\n"
    )

    button_rows: list[list[InlineKeyboardButton]] = []
    if not is_public_lookup:
        owner_id = user if display_user is None else display_user
        button_rows.append(
            [
                InlineKeyboardButton(
                    "Favourites",
                    callback_data=f"myfavs_{user_id}_yes_{owner_id}",
                ),
                InlineKeyboardButton(
                    "Activity",
                    callback_data=f"myacc_{user_id}_{owner_id}",
                ),
            ]
        )
    profile_url = str(user_data.get("siteUrl") or f"https://anilist.co/user/{user_id}")
    button_rows.append([InlineKeyboardButton("Profile", url=profile_url)])

    return [
        f"https://img.anili.st/user/{user_id}?a={time.time()}",
        stats_caption,
        InlineKeyboardMarkup(button_rows),
    ]


async def update_anilist(
    id_: int | str,
    req: str,
    user: int,
    eid: int | None = None,
    status: str | None = None,
) -> str:
    """Create, update, or delete an entry on the user's AniList media list."""
    if req == "lsas":
        mutation = ANILIST_MUTATION
        variables: dict[str, Any] = {"id": int(id_), "status": status}
        result_field = "SaveMediaListEntry"
    elif req == "lsus":
        if eid is None:
            return "failed"
        mutation = ANILIST_MUTATION_UP
        variables = {"id": [int(eid)], "status": status}
        result_field = "UpdateMediaListEntries"
    else:
        if eid is None:
            return "failed"
        mutation = ANILIST_MUTATION_DEL
        variables = {"id": int(eid)}
        result_field = "DeleteMediaListEntry"

    response = await _query_anilist(
        mutation,
        variables,
        auth=True,
        user=int(user),
    )
    payload = (response.get("data") or {}).get(result_field)
    return "ok" if payload is not None else "failed"


async def get_media_progress(
    media_id: int,
    media_type: str,
    user: int,
) -> dict[str, Any] | None:
    """Fetch current user progress and total episodes/chapters for an AniList entry."""
    normalized_type = media_type.upper()
    response = await _query_anilist(
        PROGRESS_QUERY,
        {"id": int(media_id), "type": normalized_type},
        auth=True,
        user=int(user),
    )
    media = (response.get("data") or {}).get("Media")
    if not isinstance(media, dict) or not media.get("id"):
        return None

    list_entry = media.get("mediaListEntry") or {}
    raw_total = media.get("episodes") if normalized_type == "ANIME" else media.get("chapters")
    total = raw_total if (isinstance(raw_total, int) and raw_total > 0) else None
    title = _pick_title(media.get("title"), prefer_english=True)
    return {
        "id": media["id"],
        "type": media.get("type") or normalized_type,
        "title": title,
        "total": total,
        "progress": int(list_entry.get("progress") or 0),
        "status": list_entry.get("status"),
    }


async def update_media_progress(
    media_id: int,
    media_type: str,
    progress: int,
    user: int,
) -> dict[str, Any] | None:
    """Update episodes watched or chapters read on AniList, auto-adjusting list status."""
    info = await get_media_progress(media_id, media_type, user)
    if not info:
        return None

    total = info["total"]
    clamped = max(0, int(progress))
    if total is not None and total > 0:
        clamped = min(total, clamped)

    new_status = info["status"]
    if total is not None and total > 0 and clamped >= total:
        new_status = "COMPLETED"
    elif clamped > 0 and new_status in (None, "PLANNING"):
        new_status = "CURRENT"
    elif new_status is None:
        new_status = "CURRENT"

    response = await _query_anilist(
        PROGRESS_MUTATION,
        {"id": int(media_id), "progress": clamped, "status": new_status},
        auth=True,
        user=int(user),
    )
    saved = (response.get("data") or {}).get("SaveMediaListEntry")
    if not isinstance(saved, dict):
        return None

    info["progress"] = saved.get("progress", clamped)
    info["status"] = saved.get("status", new_status)
    return info


async def check_if_adult(id_: int | str) -> str:
    """Return 'True' if the given AniList media ID is marked 18+ adult content, else 'False'."""
    response = await _query_anilist(ISADULT, {"id": int(id_)}, auth=False)
    media = (response.get("data") or {}).get("Media") or {}
    return "True" if bool(media.get("isAdult")) else "False"


####       END        ####


async def _fetch_json(url: str, params: dict[str, Any] | None = None) -> Any:
    """Perform an async HTTP GET and return parsed JSON on HTTP 200, or None on failure."""
    try:
        session = await get_session()
        async with session.get(url, params=params) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None


async def _fetch_text(url: str) -> str:
    """Perform an async HTTP GET and return response text, or empty string on failure."""
    try:
        session = await get_session()
        async with session.get(url) as resp:
            if resp.status >= 400:
                return ""
            return await resp.text()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return ""


#### Jikanpy part ####


AIRING_SCHEDULE_QUERY = """
query ($start: Int, $end: Int, $page: Int) {
    Page (page: $page, perPage: 50) {
        pageInfo {
            hasNextPage
        }
        airingSchedules (airingAt_greater: $start, airingAt_lesser: $end, sort: TIME) {
            airingAt
            episode
            media {
                id
                isAdult
                title {
                    romaji
                    english
                    native
                }
            }
        }
    }
}
"""
_SCHEDULE_MAX_PAGES = 4  # a busy day is ~30 entries, so 200 is plenty
_LOG = logging.getLogger(__name__)


async def get_scheduled(day_index: int = 9) -> tuple[str, int]:
    """List episodes airing on a weekday (0=Monday .. 6=Sunday, 9=today) from AniList, as HTML.

    The day is the next UTC calendar day with that weekday (today included), and times are UTC.
    Jikan's public API, which this used to call, shut down on 2026-10-01.
    """
    today = datetime.now(timezone.utc).date()
    weekday_idx = today.weekday() if day_index == 9 else int(day_index) % 7
    day = today + timedelta(days=(weekday_idx - today.weekday()) % 7)
    now = time.monotonic()
    cached = _SCHEDULE_CACHE.get(day.toordinal())
    if cached is not None and cached[1] > now and cached[2] is _query_anilist:
        return cached[0], weekday_idx

    day_start = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
    schedules: list[Any] = []
    error: str | None = None
    more_pages = False
    for page in range(1, _SCHEDULE_MAX_PAGES + 1):
        response = await _query_anilist(
            AIRING_SCHEDULE_QUERY,
            {"start": day_start - 1, "end": day_start + 86400, "page": page},
        )
        error = _extract_error_message(response)
        if error:
            _LOG.warning("AniList schedule fetch failed on page %d: %s", page, error)
            break  # keep what earlier pages returned, but don't cache a partial day
        page_data = (response.get("data") or {}).get("Page") or {}
        schedules.extend(page_data.get("airingSchedules") or [])
        more_pages = bool((page_data.get("pageInfo") or {}).get("hasNextPage"))
        if not more_pages:
            break

    heading = f"<b>Airing on {day:%A, %d %b}</b> (UTC)\n\n"
    bot_username = _bot_username()
    lines: list[str] = []
    for entry in schedules:
        media = entry.get("media") if isinstance(entry, dict) else None
        if not isinstance(media, dict) or media.get("isAdult") or not media.get("id"):
            continue
        title = _pick_title(media.get("title"), prefer_english=True)
        url = (
            f"https://t.me/{bot_username}?start=anime_{media['id']}"
            if bot_username
            else f"https://anilist.co/anime/{media['id']}"
        )
        aired = datetime.fromtimestamp(int(entry.get("airingAt") or 0), timezone.utc)
        episode = f" · Ep {entry['episode']}" if entry.get("episode") else ""
        lines.append(
            f'<code>{aired:%H:%M}</code> <a href="{html.escape(url, quote=True)}">'
            f"{html.escape(title)}</a>{episode}"
        )

    if not lines:
        if error:
            return f"{heading}Couldn't load the schedule: {html.escape(error[:200])}\n", weekday_idx
        return f"{heading}No episodes scheduled.\n", weekday_idx

    # Cut whole lines (never mid-tag) so the HTML stays valid under Telegram's 4096 limit.
    kept, budget = [], 3900 - len(heading)
    for line in lines:
        if budget - len(line) - 1 < 0:
            break
        kept.append(line)
        budget -= len(line) + 1
    if len(kept) < len(lines):
        kept.append(f"…and {len(lines) - len(kept)} more")
    if error:
        kept.append("<i>AniList stopped responding, so this list may be incomplete.</i>")
    elif more_pages:
        kept.append("<i>Showing the first entries only; more are listed on AniList.</i>")
    result_text = heading + "\n".join(kept) + "\n"
    if not error:
        _SCHEDULE_CACHE[day.toordinal()] = (
            result_text,
            now + _SCHEDULE_CACHE_TTL_SECONDS,
            _query_anilist,
        )
    return result_text, weekday_idx


####     END      ####

#### chiaki part ####


async def search_watch_order(query: str) -> list[list[Any]]:
    """Search Chiaki watch-order groups matching query string."""
    data = await _fetch_json("https://chiaki.vercel.app/search2", params={"query": query})
    if not isinstance(data, dict):
        return []
    return [[group_id, title] for title, group_id in data.items()]


async def get_watch_order(group_id: int | str, page: int | str) -> tuple[str, int]:
    """Fetch paginated watch order entries for a Chiaki group_id."""
    page_idx = max(0, _safe_int(page, 0) or 0)
    data = await _fetch_json("https://chiaki.vercel.app/get2", params={"group_id": group_id})
    if not isinstance(data, list):
        return "Failed to fetch watch order from Chiaki.", 0

    lines = [
        f"{item.get('index', idx)}. `{item.get('name', 'Unknown')}`\n"
        for idx, item in enumerate(data, start=1)
        if isinstance(item, dict)
    ]
    total = len(lines)
    page_slice = lines[50 * page_idx : 50 * (page_idx + 1)]
    if not page_slice:
        return "No watch order entries on this page.", total
    body = "".join(page_slice)
    return truncate_text("Watch order for the given query is:\n\n" + body), total


####     END     ####

##### Anime Fillers Part #####


async def _get_filler_directory() -> dict[str, str]:
    """Fetch and cache the animefillerlist.com/shows title->slug index for 6 hours."""
    now = time.monotonic()
    if (
        _FILLER_SHOWS_CACHE["index"]
        and _FILLER_SHOWS_CACHE["expires_at"] > now
        and _FILLER_SHOWS_CACHE["fetcher"] is _fetch_text
    ):
        return _FILLER_SHOWS_CACHE["index"]

    html = await _fetch_text("https://www.animefillerlist.com/shows")
    if not html:
        return {}

    soup = BeautifulSoup(html, "html.parser")
    directory: dict[str, str] = {}
    for group_div in soup.find_all("div", attrs={"class": "Group"}):
        for list_item in group_div.find_all("li"):
            anchor = list_item.find("a", href=True)
            if not anchor:
                continue
            show_title = list_item.get_text(strip=True)
            slug = str(anchor["href"]).rstrip("/").split("/")[-1]
            if show_title and slug:
                directory[show_title] = slug

    if directory:
        _FILLER_SHOWS_CACHE["index"] = directory
        _FILLER_SHOWS_CACHE["expires_at"] = now + _FILLER_CACHE_TTL_SECONDS
        _FILLER_SHOWS_CACHE["fetcher"] = _fetch_text
    return directory


async def search_filler(query: str) -> dict[str, str]:
    """Search animefillerlist.com show directory for titles matching query."""
    needle = (query or "").strip().lower()
    if not needle:
        return {}
    directory = await _get_filler_directory()
    return {
        show_title: slug
        for show_title, slug in directory.items()
        if needle in show_title.lower()
    }


async def parse_filler(filler_id: str) -> dict[str, str | None]:
    """Parse manga canon, mixed, filler, and anime canon episode ranges for a show slug."""
    empty_result: dict[str, str | None] = {
        "filler_id": filler_id,
        "total_ep": None,
        "mixed_ep": None,
        "filler_ep": None,
        "ac_ep": None,
    }
    if not filler_id:
        return empty_result

    html = await _fetch_text(f"https://www.animefillerlist.com/shows/{filler_id}")
    if not html:
        return empty_result

    soup = BeautifulSoup(html, "html.parser")
    condensed_div = soup.find("div", attrs={"id": "Condensed"})
    if not condensed_div:
        return empty_result

    episode_spans = condensed_div.find_all("span", attrs={"class": "Episodes"})
    if not episode_spans:
        return empty_result

    labeled_buckets: dict[str, str] = {}
    positional_ranges: list[str] = []

    for span in episode_spans:
        ep_range = ", ".join(anchor.get_text(strip=True) for anchor in span.find_all("a"))
        positional_ranges.append(ep_range)

        parent = span.parent
        parent_classes = " ".join(parent.get("class") or []).lower() if parent else ""
        label_span = parent.find("span", attrs={"class": "Label"}) if parent else None
        label_text = (label_span.get_text(strip=True).lower() if label_span else "") + " " + parent_classes

        if "mixed" in label_text:
            labeled_buckets["mixed_ep"] = ep_range
        elif "anime" in label_text:
            labeled_buckets["ac_ep"] = ep_range
        elif "manga" in label_text:
            labeled_buckets["total_ep"] = ep_range
        elif "filler" in label_text:
            labeled_buckets["filler_ep"] = ep_range

    if labeled_buckets:
        return {
            "filler_id": filler_id,
            "total_ep": labeled_buckets.get("total_ep"),
            "mixed_ep": labeled_buckets.get("mixed_ep"),
            "filler_ep": labeled_buckets.get("filler_ep"),
            "ac_ep": labeled_buckets.get("ac_ep"),
        }

    total_ep = positional_ranges[0] if len(positional_ranges) >= 1 else None
    if len(positional_ranges) == 2:
        mixed_ep, filler_ep, ac_ep = None, positional_ranges[1], None
    else:
        mixed_ep = positional_ranges[1] if len(positional_ranges) >= 3 else None
        filler_ep = positional_ranges[2] if len(positional_ranges) >= 3 else None
        ac_ep = positional_ranges[3] if len(positional_ranges) >= 4 else None

    return {
        "filler_id": filler_id,
        "total_ep": total_ep,
        "mixed_ep": mixed_ep,
        "filler_ep": filler_ep,
        "ac_ep": ac_ep,
    }


#####         END        #####

##### Archive & Staff #####


async def get_archive(
    season: str,
    year: int,
    page: int = 1,
    sfw: bool = False,
    cid: int | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Fetch seasonal anime archive page sorted by popularity."""
    page_num = max(1, min(5, int(page)))
    year_num = int(year)
    season_name = str(season).upper()
    effective_sfw = bool(sfw) or await _is_sfw_chat(cid)

    variables: dict[str, Any] = {
        "page": page_num,
        "season": season_name,
        "seasonYear": year_num,
    }
    if effective_sfw:
        variables["isAdult"] = False

    response = await _query_anilist(
        ARCHIVE_QUERY,
        variables,
        auth=False,
    )
    page_data = (response.get("data") or {}).get("Page") or {}
    media_items = [
        item for item in (page_data.get("media") or []) if isinstance(item, dict)
    ]
    if effective_sfw:
        media_items = [item for item in media_items if not item.get("isAdult")]
    if not media_items:
        return None, None

    page_info = dict(page_data.get("pageInfo") or {})
    if page_num >= 5:
        page_info["hasNextPage"] = False
    bot_username = _bot_username()
    lines = [
        f"**Archive: {season_name.capitalize()} {year_num}** "
        f"(Page {page_num}/5, Total: {min(50, int(page_info.get('total') or len(media_items)))})\n"
    ]
    start_index = 1 + (page_num - 1) * 10
    for idx, media in enumerate(media_items, start=start_index):
        title = _pick_title(media.get("title"), prefer_english=True)
        media_format = media.get("format") or "?"
        episodes = media.get("episodes") if media.get("episodes") is not None else "?"
        avg_score = media.get("averageScore")
        score_text = f"{avg_score}%" if avg_score is not None else "N/A"
        media_id = media.get("id", "")
        deep_link = (
            f"https://t.me/{bot_username}?start=anime_{media_id}"
            if bot_username and media_id
            else (media.get("siteUrl") or f"https://anilist.co/anime/{media_id}")
        )
        suffix = f" — `{media_format}` | `{episodes} eps` | ⭐ `{score_text}`"
        max_title_len = max(15, 80 - len(f"{idx}. ") - len(suffix))
        if len(title) > max_title_len:
            title = title[: max_title_len - 1].rstrip() + "…"
        lines.append(f"{idx}. [{title}]({deep_link}){suffix}")
    return "\n".join(lines), page_info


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


def _staff_detail_lines(staff: dict[str, Any], full_name: str) -> list[str]:
    """Header, ID, optional personal facts, birth/death dates and a spoiler-free bio."""
    native_name = (staff.get("name") or {}).get("native")
    header = f"**{full_name}**" + (f" (`{native_name}`)" if native_name else "")
    details = [header, f"**ID:** `{staff.get('id')}`"]
    for label, field in (
        ("Age", "age"),
        ("Gender", "gender"),
        ("Hometown", "homeTown"),
        ("Blood Type", "bloodType"),
    ):
        if staff.get(field):
            details.append(f"**{label}:** `{staff[field]}`")
    for label, field in (("Born", "dateOfBirth"), ("Died", "dateOfDeath")):
        date_text = _format_fuzzy_date(staff.get(field))
        if date_text != "Unknown":
            details.append(f"**{label}:** `{date_text}`")
    cleaned_bio, _ = _clean_description(
        staff.get("description"),
        max_length=350,
        strip_spoilers=True,
    )
    if cleaned_bio:
        details.append(f"\n{cleaned_bio}")
    return details


def _bot_or_anilist_url(bot_username: str, start_param: str, entity_id: Any, fallback_url: str) -> str:
    """Prefer a bot deep link (?start=<param>_<id>); fall back to AniList when either is missing."""
    if bot_username and entity_id:
        return f"https://t.me/{bot_username}?start={start_param}_{entity_id}"
    return fallback_url


def _staff_credit_lines(staff: dict[str, Any], bot_username: str) -> list[str]:
    """HTML "• Title — Role" lines for each production credit."""
    lines: list[str] = []
    for edge in ((staff.get("staffMedia") or {}).get("edges")) or []:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node") or {}
        media_id = node.get("id", "")
        media_url = _bot_or_anilist_url(
            bot_username, "anime", media_id,
            node.get("siteUrl") or f"https://anilist.co/anime/{media_id}",
        )
        role_label = edge.get("staffRole") or "Staff"
        lines.append(
            f'• <a href="{html.escape(media_url, quote=True)}">{html.escape(_pick_title(node.get("title")))}</a>'
            f" — {html.escape(role_label)}"
        )
    return lines


def _voiced_character_lines(staff: dict[str, Any], bot_username: str) -> list[str]:
    """HTML "• Character (ROLE) — first show" lines for each voiced character."""
    lines: list[str] = []
    for edge in ((staff.get("characters") or {}).get("edges")) or []:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node") or {}
        char_name = (node.get("name") or {}).get("full") or "Unknown"
        char_id = node.get("id", "")
        char_url = _bot_or_anilist_url(
            bot_username, "char", char_id,
            node.get("siteUrl") or f"https://anilist.co/character/{char_id}",
        )
        char_role = edge.get("role") or "?"
        appearances = edge.get("media") or []
        first_media_title = (
            _pick_title(appearances[0].get("title"))
            if appearances and isinstance(appearances[0], dict)
            else ""
        )
        media_suffix = f" — <i>{html.escape(first_media_title)}</i>" if first_media_title else ""
        lines.append(
            f'• <a href="{html.escape(char_url, quote=True)}">{html.escape(char_name)}</a>'
            f" ({html.escape(char_role)}){media_suffix}"
        )
    return lines


async def get_staff(query: str | int, page: int = 1) -> dict[str, Any] | None:
    """Fetch staff / voice actor bio, production credits, and voiced characters."""
    page_num = max(1, min(5, _safe_int(page, 1) or 1))
    variables: dict[str, Any] = {"page": page_num}
    query_str = str(query).strip()
    if query_str.isdigit():
        variables["id"] = int(query_str)
    else:
        variables["search"] = query_str

    response = await _query_anilist(STAFF_QUERY, variables, auth=False)
    page_data = (response.get("data") or {}).get("Page") or {}
    staff_list = page_data.get("staff") or []
    if not staff_list or not isinstance(staff_list[0], dict):
        return None

    staff = staff_list[0]
    staff_id = staff.get("id")
    full_name = (staff.get("name") or {}).get("full") or "Unknown"
    bot_username = _bot_username()
    media_text = _join_lines_within_limit(
        _staff_credit_lines(staff, bot_username), "No staff credits found."
    )
    char_text = _join_lines_within_limit(
        _voiced_character_lines(staff, bot_username), "No voiced characters found."
    )
    return {
        "id": staff_id,
        "caption": "\n".join(_staff_detail_lines(staff, full_name)),
        "image": (staff.get("image") or {}).get("large"),
        "siteUrl": staff.get("siteUrl") or f"https://anilist.co/staff/{staff_id}",
        "media_text": f"<b>Staff Credits for {html.escape(full_name)}:</b>\n\n{media_text}",
        "char_text": f"<b>Characters Voiced by {html.escape(full_name)}:</b>\n\n{char_text}",
        "page_info": page_data.get("pageInfo") or {},
    }


async def get_watch_links(id_: int | str) -> str:
    """List official streaming sites AniList records for an anime (HTML)."""
    media_id = _safe_int(id_)
    if media_id is None:
        return "Invalid anime ID."
    response = await _query_anilist(WATCH_LINKS_QUERY, {"id": media_id}, auth=False)
    media_data = (response.get("data") or {}).get("Media")
    if not isinstance(media_data, dict):
        # AniList answers a missing id with a "Not Found." error, so only other errors are failures.
        error = _extract_error_message(response)
        if error and "not found" not in error.lower():
            return f"Couldn't load streaming links: {html.escape(error)}"
        return "Anime not found."
    title = html.escape(_pick_title(media_data.get("title"), prefer_english=True))
    site_url = media_data.get("siteUrl") or f"https://anilist.co/anime/{media_id}"

    lines: list[str] = []
    seen_urls: set[str] = set()
    for link in media_data.get("externalLinks") or []:
        if not isinstance(link, dict) or link.get("type") != "STREAMING" or link.get("isDisabled"):
            continue
        url = link.get("url")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        language = f" ({html.escape(link['language'])})" if link.get("language") else ""
        site = html.escape(link.get("site") or "Link")
        lines.append(f'• <a href="{html.escape(url, quote=True)}">{site}</a>{language}')

    if not lines:
        return (
            f"No official streaming links are listed on AniList for <b>{title}</b>.\n"
            f'<a href="{html.escape(site_url, quote=True)}">AniList page</a>'
        )
    return f"<b>Where to watch {title}</b>\n\n" + "\n".join(lines)


async def get_birthday_characters(sfw: bool = False) -> str:
    """Most-favourited characters whose birthday is today on AniList (HTML)."""
    response = await _query_anilist(BIRTHDAY_CHARACTERS_QUERY, {}, auth=False)
    page = (response.get("data") or {}).get("Page")
    error = _extract_error_message(response)
    if error and not isinstance(page, dict):
        return f"Couldn't load today's birthdays: {html.escape(error)}"
    characters = (page or {}).get("characters") or []
    bot_user = _bot_username()
    lines: list[str] = []
    for char in characters:
        if not isinstance(char, dict) or not char.get("id"):
            continue
        nodes = ((char.get("media") or {}).get("nodes")) or []
        top_media = nodes[0] if nodes and isinstance(nodes[0], dict) else {}
        if sfw and top_media.get("isAdult"):
            continue
        name = html.escape((char.get("name") or {}).get("full") or "Unknown")
        char_url = (
            f"https://t.me/{bot_user}?start=char_{char['id']}"
            if bot_user
            else f"https://anilist.co/character/{char['id']}"
        )
        show = _pick_title(top_media.get("title"), prefer_english=True) if top_media else ""
        show_part = f" — <i>{html.escape(show)}</i>" if show else ""
        favourites = char.get("favourites") or 0
        lines.append(f'• <a href="{html.escape(char_url, quote=True)}">{name}</a>{show_part} (❤ {favourites:,})')
    if not lines:
        return "No character birthdays found for today."
    return "🎂 <b>Characters born today</b>\n\n" + "\n".join(lines)


async def set_media_score(
    media_id: int,
    media_type: str,
    score_out_of_10: float,
    user: int,
) -> dict[str, Any] | None:
    """Set the user's score (0-10, 0 clears it) on an entry already in their list.

    Uses scoreRaw (0-100) so it works whatever score format the user picked on AniList.
    Returns the progress info dict plus "score", with "not_in_list" set when the entry
    is missing from the user's list, or None when AniList rejects the request.
    """
    info = await get_media_progress(media_id, media_type, user)
    if not info:
        return None
    if not info.get("status"):
        info["not_in_list"] = True
        return info
    score_raw = round(max(0.0, min(10.0, float(score_out_of_10))) * 10)
    response = await _query_anilist(
        SCORE_MUTATION,
        {"id": int(media_id), "scoreRaw": score_raw},
        auth=True,
        user=int(user),
    )
    saved = (response.get("data") or {}).get("SaveMediaListEntry")
    if not isinstance(saved, dict):
        return None
    info["score"] = saved.get("score", score_raw / 10)
    return info
