"""Telegram Mini App: static page plus a small JSON API on the bot's built-in web server.

Every API call must carry the Mini App's `initData` in the `X-Telegram-Init-Data` header.
It is verified with the bot token (Telegram's HMAC scheme), so the caller's Telegram user ID
can be trusted and used to look up their linked AniList token. The page never sees the token,
and only the fixed operations below are reachable: no arbitrary GraphQL is forwarded.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web

INIT_DATA_MAX_AGE = 24 * 3600
# Allow a little clock skew, but never accept initData dated well into the future.
INIT_DATA_MAX_SKEW = 300
_INDEX_HTML = Path(__file__).with_name("index.html")

# A light per-user limit so one open Mini App can't drain the bot's AniList rate limit.
_RATE_WINDOW_SECONDS = 10.0
_RATE_MAX_CALLS = 20
_calls: dict[int, deque[float]] = defaultdict(deque)
_NOT_LINKED = "Link your AniList account with /auth in the bot first."
_SWEEP_AT = 1000  # past this many tracked users, forget the ones idle for a full window
_last_sweep: dict[str, float] = {"at": float("-inf")}  # when idle users were last forgotten

MEDIA_TYPES = ("ANIME", "MANGA")
FORMATS = ("TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA", "MUSIC", "MANGA", "NOVEL", "ONE_SHOT")
SORTS = ("POPULARITY_DESC", "SCORE_DESC", "TRENDING_DESC", "START_DATE_DESC", "FAVOURITES_DESC")
LIST_STATUSES = ("CURRENT", "PLANNING", "COMPLETED", "DROPPED", "PAUSED", "REPEATING")
AIRING_STATUSES = ("RELEASING", "FINISHED", "NOT_YET_RELEASED", "CANCELLED", "HIATUS")
SEASONS = ("WINTER", "SPRING", "SUMMER", "FALL")


class ApiError(Exception):
    """An error the page can show as-is."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _signed_fields(init_data: str, signing_key: str) -> dict[str, str] | None:
    """initData's fields (without `hash`) when Telegram's signature over them checks out."""
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = fields.pop("hash", "")
    if not received_hash:
        return None
    check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", signing_key.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return fields if hmac.compare_digest(expected, received_hash) else None


def _is_fresh(auth_date: int, current: float) -> bool:
    """Not older than INIT_DATA_MAX_AGE and not further ahead than INIT_DATA_MAX_SKEW."""
    return current - auth_date <= INIT_DATA_MAX_AGE and auth_date - current <= INIT_DATA_MAX_SKEW


def _auth_date_and_user(fields: dict[str, str]) -> tuple[int, dict] | None:
    """(auth_date, user) from signed initData fields; None unless the user has an int id."""
    try:
        auth_date = int(fields.get("auth_date", "0"))
        user = json.loads(fields.get("user", "null"))
    except (TypeError, ValueError):
        return None
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        return None
    return auth_date, user


def verify_init_data(init_data: str, signing_key: str, now: float | None = None) -> dict | None:
    """Return the Telegram user dict if `init_data` is genuine and fresh, else None.

    `signing_key` is the bot token: Telegram signs initData with a key derived from it.

    Follows https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    if not init_data or not signing_key:
        return None
    fields = _signed_fields(init_data, signing_key)
    if fields is None:
        return None
    parsed = _auth_date_and_user(fields)
    if parsed is None:
        return None
    auth_date, user = parsed
    current = time.time() if now is None else now
    return user if _is_fresh(auth_date, current) else None


def _sweep_idle_users(current: float) -> None:
    """Forget users whose newest call is older than one rate window."""
    idle = [uid for uid, calls in _calls.items() if not calls or current - calls[-1] > _RATE_WINDOW_SECONDS]
    for uid in idle:
        del _calls[uid]


def _rate_limited(user_id: int, now: float | None = None) -> bool:
    """Record a call for `user_id`; True when it exceeds _RATE_MAX_CALLS per window (sliding)."""
    current = time.monotonic() if now is None else now
    # At most one sweep per window, so a crowd of active users can't make every call O(n).
    if len(_calls) >= _SWEEP_AT and current - _last_sweep["at"] >= _RATE_WINDOW_SECONDS:
        _last_sweep["at"] = current
        _sweep_idle_users(current)
    calls = _calls[user_id]
    while calls and current - calls[0] > _RATE_WINDOW_SECONDS:
        calls.popleft()
    if len(calls) >= _RATE_MAX_CALLS:
        return True
    calls.append(current)
    return False


# ---- input validation helpers -------------------------------------------------

def _int(body: dict, key: str, low: int, high: int, default: int | None = None) -> int | None:
    """Read `body[key]` as an int within [low, high]; None when absent, ApiError when invalid."""
    value = body.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ApiError(f"Invalid {key}")
    try:
        number = int(value)
    except (ValueError, OverflowError) as exc:  # OverflowError: JSON Infinity
        raise ApiError(f"Invalid {key}") from exc
    if not low <= number <= high:
        raise ApiError(f"{key} out of range")
    return number


def _choice(body: dict, key: str, allowed: tuple[str, ...], default: str | None = None) -> str | None:
    """Read `body[key]` as one of `allowed`; `default` when absent or empty, ApiError otherwise."""
    value = body.get(key, default)
    if value is None or value == "":
        return default
    if value not in allowed:
        raise ApiError(f"Invalid {key}")
    return value


def _names(body: dict, key: str, limit: int = 25) -> list[str] | None:
    """A short list of genre/tag names. AniList rejects unknown names itself."""
    value = body.get(key) or []
    if not isinstance(value, list) or len(value) > limit:
        raise ApiError(f"Invalid {key}")
    cleaned = [str(item).strip()[:60] for item in value if str(item).strip()]
    return cleaned or None


def _text(body: dict, key: str, limit: int = 100) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ApiError(f"Invalid {key}")
    return value.strip()[:limit] or None


# ---- GraphQL --------------------------------------------------------------------

_MEDIA_CARD = """
    id type format status episodes chapters averageScore popularity isAdult
    season seasonYear
    title { romaji english native }
    coverImage { large color }
    nextAiringEpisode { episode airingAt }
"""

SEARCH_QUERY = """
query ($page: Int, $type: MediaType, $search: String, $genres: [String], $excludeGenres: [String],
       $tags: [String], $excludeTags: [String], $format: MediaFormat, $status: MediaStatus,
       $season: MediaSeason, $yearFrom: FuzzyDateInt, $yearTo: FuzzyDateInt, $minScore: Int,
       $sort: [MediaSort], $isAdult: Boolean) {
  Page(page: $page, perPage: 24) {
    pageInfo { hasNextPage }
    media(type: $type, search: $search, genre_in: $genres, genre_not_in: $excludeGenres,
          tag_in: $tags, tag_not_in: $excludeTags, minimumTagRank: 60, format: $format,
          status: $status, season: $season, startDate_greater: $yearFrom,
          startDate_lesser: $yearTo, averageScore_greater: $minScore, isAdult: $isAdult,
          sort: $sort) {""" + _MEDIA_CARD + """}
  }
}
"""

MEDIA_QUERY = """
query ($id: Int) {
  Media(id: $id) {""" + _MEDIA_CARD + """
    description(asHtml: false) bannerImage duration source genres meanScore favourites
    startDate { year month day } endDate { year month day }
    studios(isMain: true) { nodes { id name } }
    tags { name rank isMediaSpoiler isAdult }
    trailer { id site }
    externalLinks { site url type language isDisabled icon color }
    relations { edges { relationType node { id type format isAdult title { romaji english } coverImage { large } } } }
    characters(sort: [ROLE, FAVOURITES_DESC], perPage: 12) {
      edges { role node { id name { full } image { large } } }
    }
    recommendations(sort: RATING_DESC, perPage: 10) {
      nodes { mediaRecommendation { id type title { romaji english } coverImage { large } isAdult } }
    }
    siteUrl
    mediaListEntry { id status progress score(format: POINT_10_DECIMAL) }
  }
}
"""

CHARACTER_QUERY = """
query ($id: Int) {
  Character(id: $id) {
    id name { full native alternative } image { large } description(asHtml: false)
    gender age dateOfBirth { month day } favourites siteUrl
    media(sort: POPULARITY_DESC, perPage: 12) {
      edges { characterRole node { id type format isAdult title { romaji english } coverImage { large } }
              voiceActors(language: JAPANESE) { id name { full } } }
    }
  }
}
"""

SCHEDULE_QUERY = """
query ($start: Int, $end: Int, $page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    airingSchedules(airingAt_greater: $start, airingAt_lesser: $end, sort: TIME) {
      airingAt episode
      media { id isAdult format title { romaji english } coverImage { large } }
    }
  }
}
"""

TAXONOMY_QUERY = """
query { GenreCollection MediaTagCollection { name category isAdult } }
"""

VIEWER_QUERY = """
query { Viewer { id name siteUrl avatar { large } options { titleLanguage } } }
"""

LIST_QUERY = """
query ($userId: Int, $type: MediaType, $status: MediaListStatus) {
  MediaListCollection(userId: $userId, type: $type, status: $status, sort: UPDATED_TIME_DESC) {
    lists { entries { id status progress score(format: POINT_10_DECIMAL) updatedAt
      media {""" + _MEDIA_CARD + """} } }
  }
}
"""

DELETE_ENTRY_MUTATION = """
mutation ($id: Int) { DeleteMediaListEntry(id: $id) { deleted } }
"""

SAVE_ENTRY_MUTATION = """
mutation ($mediaId: Int, $status: MediaListStatus, $progress: Int, $scoreRaw: Int) {
  SaveMediaListEntry(mediaId: $mediaId, status: $status, progress: $progress, scoreRaw: $scoreRaw) {
    id status progress score(format: POINT_10_DECIMAL)
  }
}
"""


# ---- operations -------------------------------------------------------------------

QueryFn = Callable[..., Awaitable[dict]]


def _data_or_raise(response: dict) -> dict:
    """Return `data`, or raise when AniList reported errors and a requested root came back null.

    A mutation that fails returns `{"data": {"SaveMediaListEntry": null}, "errors": [...]}`, so
    checking only for missing `data` would report the failed save as done.
    """
    data = response.get("data")
    errors = response.get("errors")
    if errors and (not data or any(value is None for value in data.values())):
        first = errors[0] if isinstance(errors, list) and errors else {}
        message = first.get("message") if isinstance(first, dict) else str(first)
        raise ApiError(f"AniList: {message or 'request failed'}", status=502)
    return data or {}


async def op_search(body: dict, _user_id: int, query: QueryFn, adult: bool = False) -> dict:
    """Filtered AniList search (Discover tab); 18+ titles only when the user opted in."""
    year_from = _int(body, "yearFrom", 1940, 2100)
    year_to = _int(body, "yearTo", 1940, 2100)
    min_score = _int(body, "minScore", 0, 99)
    variables: dict[str, Any] = {
        "page": _int(body, "page", 1, 50, 1),
        "type": _choice(body, "type", MEDIA_TYPES, "ANIME"),
        "search": _text(body, "search"),
        "genres": _names(body, "genres"),
        "excludeGenres": _names(body, "excludeGenres"),
        "tags": _names(body, "tags"),
        "excludeTags": _names(body, "excludeTags"),
        "format": _choice(body, "format", FORMATS),
        "status": _choice(body, "status", AIRING_STATUSES),
        "season": _choice(body, "season", SEASONS),
        # FuzzyDateInt is YYYYMMDD; "from 2015" means after 2014-12-31.
        "yearFrom": (year_from - 1) * 10000 + 1231 if year_from else None,
        "yearTo": (year_to + 1) * 10000 if year_to else None,
        # averageScore_greater is strict; the page's "Min score" is inclusive.
        "minScore": min_score - 1 if min_score else None,
        "sort": [_choice(body, "sort", SORTS, "POPULARITY_DESC")],
        # Leaving isAdult out returns both; users who opted in see 18+ titles too.
        "isAdult": None if adult else False,
    }
    if variables["search"] and body.get("sort") in (None, ""):
        variables["sort"] = ["SEARCH_MATCH"]
    variables = {key: value for key, value in variables.items() if value is not None}
    page = _data_or_raise(await query(SEARCH_QUERY, variables)).get("Page") or {}
    return {
        "items": page.get("media") or [],
        "hasNextPage": bool((page.get("pageInfo") or {}).get("hasNextPage")),
    }


def _drop_adult_tags_and_relations(media: dict) -> None:
    media["tags"] = [tag for tag in media.get("tags") or [] if not (isinstance(tag, dict) and tag.get("isAdult"))]
    edges = (media.get("relations") or {}).get("edges") or []
    media["relations"] = {"edges": [
        edge for edge in edges
        if isinstance(edge, dict) and not (edge.get("node") or {}).get("isAdult")
    ]}


def _visible_recommendations(media: dict, adult: bool) -> list[dict]:
    """Flatten recommendation nodes to their media, hiding 18+ titles unless allowed."""
    recs = (media.get("recommendations") or {}).get("nodes") or []
    return [
        node["mediaRecommendation"]
        for node in recs
        if isinstance(node, dict)
        and isinstance(node.get("mediaRecommendation"), dict)
        and (adult or not node["mediaRecommendation"].get("isAdult"))
    ]


async def op_media(body: dict, user_id: int, query: QueryFn, adult: bool = False) -> dict:
    """One title's details, with the user's list entry when linked; 18+ data hidden unless opted in."""
    media_id = _int(body, "id", 1, 10**9)
    if media_id is None:
        raise ApiError("Invalid id")
    media = _data_or_raise(
        await query(MEDIA_QUERY, {"id": media_id}, auth=True, user=user_id)
    ).get("Media")
    if not media:
        raise ApiError("Not found", status=404)
    if media.get("isAdult") and not adult:
        raise ApiError("This title is 18+. Turn on adult content in Settings to see it.", status=403)
    if not adult:
        _drop_adult_tags_and_relations(media)
    media["recommendations"] = _visible_recommendations(media, adult)
    return {"media": media}


async def op_character(body: dict, _user_id: int, query: QueryFn, adult: bool = False) -> dict:
    """One character's details and the titles they appear in."""
    char_id = _int(body, "id", 1, 10**9)
    if char_id is None:
        raise ApiError("Invalid id")
    character = _data_or_raise(await query(CHARACTER_QUERY, {"id": char_id})).get("Character")
    if not character:
        raise ApiError("Not found", status=404)
    edges = ((character.get("media") or {}).get("edges")) or []
    character["media"] = [
        edge for edge in edges
        if isinstance(edge, dict) and (adult or not (edge.get("node") or {}).get("isAdult"))
    ]
    return {"character": character}


async def op_schedule(body: dict, _user_id: int, query: QueryFn, adult: bool = False) -> dict:
    """Episodes airing in the requested time window."""
    start = _int(body, "start", 1, 2**31 - 90001)
    if start is None:
        raise ApiError("Invalid start")
    # The page sends its next local midnight, which is 23 or 25 hours away on DST change days.
    end = _int(body, "end", start + 1, start + 90000) or start + 86400
    schedules: list = []
    for page in range(1, 5):
        data = _data_or_raise(
            await query(SCHEDULE_QUERY, {"start": start - 1, "end": end, "page": page})
        )
        page_data = data.get("Page") or {}
        schedules.extend(page_data.get("airingSchedules") or [])
        if not (page_data.get("pageInfo") or {}).get("hasNextPage"):
            break
    return {
        "items": [
            item for item in schedules
            if isinstance(item, dict) and (adult or not (item.get("media") or {}).get("isAdult"))
        ]
    }


# AniList's genre and tag lists change rarely. In the running bot, `register_routes`
# is given the bot's own 8-hour cache (`data_parser.get_taxonomy_response`), so the
# Mini App and /top share one copy. Without one (e.g. in tests) this module keeps
# its own copy for the same 8 hours.
TAXONOMY_TTL_SECONDS = 8 * 3600
_taxonomy_cache: dict[str, Any] = {"data": None, "expires_at": 0.0}
# "source": the shared genre/tag response supplier passed to `setup_webapp`, if any.
_taxonomy_source: dict[str, Callable[[], Awaitable[dict]] | None] = {"source": None}


def clear_taxonomy_cache() -> None:
    """Drop this module's own genre/tag copy (unused when a shared source is set)."""
    _taxonomy_cache["data"] = None
    _taxonomy_cache["expires_at"] = 0.0


async def _taxonomy_data(query: QueryFn) -> dict:
    """AniList's GenreCollection and MediaTagCollection, cached for TAXONOMY_TTL_SECONDS."""
    source = _taxonomy_source["source"]
    if source is not None:
        return _data_or_raise(await source())
    now = time.monotonic()
    if _taxonomy_cache["data"] is not None and now < _taxonomy_cache["expires_at"]:
        return _taxonomy_cache["data"]
    data = _data_or_raise(await query(TAXONOMY_QUERY, {}))
    _taxonomy_cache["data"] = data
    _taxonomy_cache["expires_at"] = now + TAXONOMY_TTL_SECONDS
    return data


async def op_taxonomy(_body: dict, _user_id: int, query: QueryFn, adult: bool = False) -> dict:
    """Genre and tag names for the filter pickers (18+ ones only for users who opted in)."""
    data = await _taxonomy_data(query)
    tags = [
        {"name": tag["name"], "category": tag.get("category") or "Other", "adult": bool(tag.get("isAdult"))}
        for tag in data.get("MediaTagCollection") or []
        if isinstance(tag, dict) and tag.get("name") and (adult or not tag.get("isAdult"))
    ]
    genres = [genre for genre in data.get("GenreCollection") or [] if adult or genre != "Hentai"]
    return {"genres": genres, "tags": tags}


async def _viewer(user_id: int, query: QueryFn, is_linked: Callable[[int], Awaitable[bool]]) -> dict | None:
    if not await is_linked(user_id):
        return None
    data = _data_or_raise(await query(VIEWER_QUERY, {}, auth=True, user=user_id))
    return data.get("Viewer")


async def op_list(body: dict, user_id: int, query: QueryFn, is_linked) -> dict:
    """The linked user's AniList entries for one media type, optionally narrowed to one status.

    With no status, every list is fetched and merged, newest update first. An entry that also
    sits in a custom list comes back once per list, so entries are de-duplicated by ID.
    """
    viewer = await _viewer(user_id, query, is_linked)
    if not viewer:
        raise ApiError(_NOT_LINKED, status=401)
    variables: dict[str, Any] = {
        "userId": viewer["id"],
        "type": _choice(body, "type", MEDIA_TYPES, "ANIME"),
    }
    # Leave `status` out for every list: AniList returns no lists at all when it is sent as null.
    status = _choice(body, "status", LIST_STATUSES)
    if status:
        variables["status"] = status
    data = _data_or_raise(await query(LIST_QUERY, variables, auth=True, user=user_id))
    lists = (data.get("MediaListCollection") or {}).get("lists") or []
    entries: dict[Any, dict] = {}
    for group in lists:
        for entry in (group or {}).get("entries") or []:
            if entry:
                entries.setdefault(entry.get("id"), entry)
    ordered = sorted(entries.values(), key=lambda entry: entry.get("updatedAt") or 0, reverse=True)
    return {"entries": ordered}


async def op_save(body: dict, user_id: int, query: QueryFn, is_linked) -> dict:
    """Create or update the linked user's list entry (status, progress, and/or 0-10 score)."""
    if not await is_linked(user_id):
        raise ApiError(_NOT_LINKED, status=401)
    media_id = _int(body, "mediaId", 1, 10**9)
    if media_id is None:
        raise ApiError("Invalid mediaId")
    variables: dict[str, Any] = {"mediaId": media_id}
    status = _choice(body, "status", LIST_STATUSES)
    progress = _int(body, "progress", 0, 100000)
    score = body.get("score")
    if status:
        variables["status"] = status
    if progress is not None:
        variables["progress"] = progress
    if score is not None:
        if isinstance(score, bool):  # float(True) would pass as 1.0
            raise ApiError("Invalid score")
        try:
            score_value = float(score)
        except (TypeError, ValueError) as exc:
            raise ApiError("Invalid score") from exc
        if not 0 <= score_value <= 10:
            raise ApiError("score out of range")
        variables["scoreRaw"] = round(score_value * 10)
    if len(variables) == 1:
        raise ApiError("Nothing to save")
    data = _data_or_raise(await query(SAVE_ENTRY_MUTATION, variables, auth=True, user=user_id))
    return {"entry": data.get("SaveMediaListEntry")}


async def op_delete(body: dict, user_id: int, query: QueryFn, is_linked) -> dict:
    """Remove one of the linked user's list entries. AniList only lets a token delete its own."""
    if not await is_linked(user_id):
        raise ApiError(_NOT_LINKED, status=401)
    entry_id = _int(body, "entryId", 1, 2**31 - 1)
    if entry_id is None:
        raise ApiError("Invalid entryId")
    data = _data_or_raise(await query(DELETE_ENTRY_MUTATION, {"id": entry_id}, auth=True, user=user_id))
    if not (data.get("DeleteMediaListEntry") or {}).get("deleted"):
        raise ApiError("AniList didn't remove the entry.", status=502)
    return {"deleted": True}


async def op_me(_body: dict, user_id: int, query: QueryFn, is_linked) -> dict:
    """The linked AniList profile, or None when the user has not run /auth."""
    return {"viewer": await _viewer(user_id, query, is_linked)}


class PrefsStore(Protocol):
    """Per-user Mini App settings, keyed by Telegram user ID."""

    async def get(self, user_id: int) -> dict: ...

    async def set(self, user_id: int, prefs: dict) -> None: ...


SETTING_KEYS = {"adult": bool, "spoiler": bool}
# adult: show 18+ titles. spoiler: keep 18+ covers blurred until tapped (on by default).
SETTING_DEFAULTS = {"adult": False, "spoiler": True}


async def op_settings(_body: dict, user_id: int, prefs: PrefsStore | None) -> dict:
    """The user's Mini App settings, with defaults for unset keys."""
    stored = await prefs.get(user_id) if prefs else {}
    return {"settings": {key: bool(stored.get(key, SETTING_DEFAULTS[key])) for key in SETTING_KEYS}}


async def op_set_settings(body: dict, user_id: int, prefs: PrefsStore | None) -> dict:
    """Validate and store a partial settings update (only keys in SETTING_KEYS)."""
    if prefs is None:
        raise ApiError("Settings aren't available on this server.", status=503)
    update = {}
    for key, kind in SETTING_KEYS.items():
        if key in body:
            if not isinstance(body[key], kind):
                raise ApiError(f"Invalid {key}")
            update[key] = body[key]
    if not update:
        raise ApiError("Nothing to save")
    current = await prefs.get(user_id)
    current.update(update)
    await prefs.set(user_id, current)
    return await op_settings({}, user_id, prefs)


PUBLIC_OPS = {
    "search": op_search,
    "media": op_media,
    "character": op_character,
    "schedule": op_schedule,
    "taxonomy": op_taxonomy,
}
ACCOUNT_OPS = {"me": op_me, "list": op_list, "save": op_save, "delete": op_delete}
SETTINGS_OPS = {"settings": op_settings, "set_settings": op_set_settings}


async def _run_op(
    op: str, body: dict, user_id: int, query: QueryFn, is_linked, prefs: PrefsStore | None
) -> dict:
    """Run a known operation; its table says which arguments it takes."""
    if op in PUBLIC_OPS:
        adult = bool(prefs and (await prefs.get(user_id)).get("adult"))
        return await PUBLIC_OPS[op](body, user_id, query, adult)
    if op in SETTINGS_OPS:
        return await SETTINGS_OPS[op](body, user_id, prefs)
    return await ACCOUNT_OPS[op](body, user_id, query, is_linked)


async def _refusal(
    op: str, body: Any, user: dict | None, is_banned: Callable[[int], Awaitable[bool]] | None
) -> tuple[int, dict] | None:
    """(status, error body) when the call must not run, checked in this order; else None."""
    if user is None:
        return 401, {"error": "Open this page from the bot in Telegram."}
    if is_banned is not None and await is_banned(user["id"]):
        return 403, {"error": "Forbidden"}
    if op not in PUBLIC_OPS and op not in ACCOUNT_OPS and op not in SETTINGS_OPS:
        return 404, {"error": "Unknown operation"}
    if not isinstance(body, dict):
        return 400, {"error": "Invalid request"}
    if _rate_limited(user["id"]):
        return 429, {"error": "Too many requests, slow down a little."}
    return None


async def handle_api_call(
    op: str,
    init_data: str,
    body: Any,
    signing_key: str,
    query: QueryFn,
    is_linked: Callable[[int], Awaitable[bool]],
    prefs: PrefsStore | None = None,
    is_banned: Callable[[int], Awaitable[bool]] | None = None,
) -> tuple[int, dict]:
    """Validate and run one API call; return (HTTP status, JSON body). Banned users get 403."""
    user = verify_init_data(init_data, signing_key)
    refusal = await _refusal(op, body, user, is_banned)
    if refusal is not None:
        return refusal
    try:
        result = await _run_op(op, body, user["id"], query, is_linked, prefs)
    except ApiError as exc:
        return exc.status, {"error": str(exc)}
    except (aiohttp.ClientError, TimeoutError):
        return 502, {"error": "AniList is temporarily unreachable."}
    return 200, result


# Telegram shows the page inside its own frame, so no frame-ancestors or
# X-Frame-Options here. No Referer goes to the image hosts the page loads from.
_PAGE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "object-src 'none'; base-uri 'none'",
}
_API_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def register_routes(
    app: web.Application,
    signing_key: str,
    query: QueryFn,
    is_linked: Callable[[int], Awaitable[bool]],
    prefs: PrefsStore | None = None,
    taxonomy_source: Callable[[], Awaitable[dict]] | None = None,
    is_banned: Callable[[int], Awaitable[bool]] | None = None,
) -> None:
    """Serve the Mini App page at /app and its API at /app/api/<op>.

    `taxonomy_source`, when given, supplies the cached genre/tag response so the
    Mini App shares the bot's cache instead of keeping its own. `is_banned`, when
    given, refuses every API call from a user the owner banned.
    """
    _taxonomy_source["source"] = taxonomy_source
    # The page is static, so read it on the first visit and reuse it after that.
    # Reading lazily keeps a missing page an /app error rather than a startup failure.
    page_cache: list[str] = []

    async def index(_request: web.Request) -> web.Response:
        if not page_cache:
            page_cache.append(_INDEX_HTML.read_text(encoding="utf-8"))
        return web.Response(
            text=page_cache[0],
            content_type="text/html",
            headers=_PAGE_HEADERS,
        )

    async def api(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:  # covers UnicodeDecodeError
            body = None
        status, payload = await handle_api_call(
            request.match_info["op"],
            request.headers.get("X-Telegram-Init-Data", ""),
            body,
            signing_key,
            query,
            is_linked,
            prefs,
            is_banned,
        )
        return web.json_response(payload, status=status, headers=_API_HEADERS)

    app.router.add_get("/app", index)
    app.router.add_get("/app/", index)
    # Some clients reload the page with POST; answer with the page, not a 405.
    app.router.add_post("/app", index)
    app.router.add_post("/app/", index)
    app.router.add_post("/app/api/{op}", api)
