"""Airing schedule and AnimeFillerList parsing."""

from __future__ import annotations

import html
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from bs4 import BeautifulSoup

from ._core import (
    _FILLER_CACHE_TTL_SECONDS,
    _FILLER_SHOWS_CACHE,
    _LOG,
    _SCHEDULE_CACHE,
    _SCHEDULE_CACHE_TTL_SECONDS,
    _bot_username,
    _extract_error_message,
    _fetch_text,
    _pick_title,
    _query_anilist,
)
from .queries import AIRING_SCHEDULE_QUERY

_SCHEDULE_MAX_PAGES = 4  # a busy day is ~30 entries, so 200 is plenty


async def _fetch_day_schedules(day_start: int) -> tuple[list[Any], str | None, bool]:
    """Page through one UTC day's airing schedule. Returns (entries, error, more_pages)."""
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
    return schedules, error, more_pages


def _schedule_cells(entry: Any, bot_username: str | None) -> tuple[str, str, Any] | None:
    """(`<code>HH:MM</code>`, linked title, episode) for one entry; None for adult or malformed ones."""
    media = entry.get("media") if isinstance(entry, dict) else None
    if not isinstance(media, dict) or media.get("isAdult") or not media.get("id"):
        return None
    title = _pick_title(media.get("title"), prefer_english=True)
    url = (
        f"https://t.me/{bot_username}?start=anime_{media['id']}"
        if bot_username
        else f"https://anilist.co/anime/{media['id']}"
    )
    aired = datetime.fromtimestamp(int(entry.get("airingAt") or 0), UTC)
    link = f'<a href="{html.escape(url, quote=True)}">{html.escape(title)}</a>'
    return f"<code>{aired:%H:%M}</code>", link, entry.get("episode")


def _schedule_line(entry: Any, bot_username: str | None) -> str | None:
    """One "<time> <linked title> · Ep N" line, or None for adult or malformed entries."""
    cells = _schedule_cells(entry, bot_username)
    if cells is None:
        return None
    time_cell, link, episode = cells
    return f"{time_cell} {link}" + (f" · Ep {episode}" if episode else "")


def _schedule_table(rows: list[tuple[str, str, str]]) -> str:
    return (
        "<table bordered striped compact><tr><th>Time</th><th>Anime</th><th align=\"center\">Ep</th></tr>"
        + "".join(
            f"<tr><td>{time_}</td><td>{title}</td><td align=\"center\">{ep}</td></tr>"
            for time_, title, ep in rows
        )
        + "</table>"
    )


def _schedule_rich_html(day: Any, schedules: list[Any], bot_username: str | None, note: str) -> str:
    """The day's schedule as a rich message: heading, Time / Anime / Ep table, UTC footer."""
    rows = [
        (time_cell, link, html.escape(str(episode or "–")))
        for time_cell, link, episode in filter(None, (_schedule_cells(entry, bot_username) for entry in schedules))
    ]
    heading = f"<h3>📅 Airing on {day:%A, %d %b}</h3>"
    if not rows:
        body = f"<p>{html.escape(note) if note else 'No episodes scheduled.'}</p>"
        return heading + body
    footer = f"{len(rows)} episodes · times in UTC"
    if note:
        footer += f" · {html.escape(note)}"
    return heading + _schedule_table(rows) + f"<footer>{footer}</footer>"


async def get_scheduled_rich(day_index: int = 9) -> tuple[str | None, str, int]:
    """`get_scheduled`, plus the same day as a rich-message table (None if it isn't available)."""
    return await _scheduled_views(day_index)


def _fit_schedule_lines(lines: list[str], budget: int) -> list[str]:
    """Cut whole lines (never mid-tag) so the HTML stays valid under Telegram's 4096 limit."""
    kept: list[str] = []
    for line in lines:
        if budget - len(line) - 1 < 0:
            break
        kept.append(line)
        budget -= len(line) + 1
    if len(kept) < len(lines):
        kept.append(f"…and {len(lines) - len(kept)} more")
    return kept


async def get_scheduled(day_index: int = 9) -> tuple[str, int]:
    """List episodes airing on a weekday (0=Monday .. 6=Sunday, 9=today) from AniList, as HTML.

    The day is the next UTC calendar day with that weekday (today included), and times are UTC.
    Jikan's public API, which this used to call, shut down on 2026-10-01.
    """
    _, text, weekday_idx = await _scheduled_views(day_index)
    return text, weekday_idx


def _schedule_rich_note(error: str | None, more_pages: bool, has_lines: bool) -> str:
    if error:
        if not has_lines:
            return f"Couldn't load the schedule: {error[:200]}"
        return "AniList stopped responding, so this list may be incomplete."
    return "first entries only, more on AniList" if more_pages else ""


def _cached_schedule(day_ordinal: int, now: float) -> tuple[str | None, str] | None:
    """(rich table, text) from a live cache entry for that day, or None."""
    cached = _SCHEDULE_CACHE.get(day_ordinal)
    # Entries also record which fetch function built them, so a cache filled
    # before `_query_anilist` was swapped (e.g. patched in tests) is not reused.
    if cached is not None and cached[1] > now and cached[2] is _query_anilist:
        return (cached[3] if len(cached) > 3 else None), cached[0]
    return None


def _schedule_text(heading: str, lines: list[str], error: str | None, more_pages: bool) -> str:
    """The plain HTML schedule message for one day."""
    if not lines:
        if error:
            return f"{heading}Couldn't load the schedule: {html.escape(error[:200])}\n"
        return f"{heading}No episodes scheduled.\n"
    kept = _fit_schedule_lines(lines, 3900 - len(heading))
    if error:
        kept.append("<i>AniList stopped responding, so this list may be incomplete.</i>")
    elif more_pages:
        kept.append("<i>Showing the first entries only; more are listed on AniList.</i>")
    return heading + "\n".join(kept) + "\n"


def _store_schedule(today_ordinal: int, day_ordinal: int, now: float, result_text: str, rich_html: str | None) -> None:
    """Cache one day's schedule, first dropping past days."""
    # Past days are never asked for again; drop them so the cache can't grow
    # by one entry per day for as long as the bot runs.
    for stale_day in [key for key in _SCHEDULE_CACHE if key < today_ordinal]:
        del _SCHEDULE_CACHE[stale_day]
    _SCHEDULE_CACHE[day_ordinal] = (
        result_text,
        now + _SCHEDULE_CACHE_TTL_SECONDS,
        _query_anilist,
        rich_html,
    )


async def _scheduled_views(day_index: int) -> tuple[str | None, str, int]:
    """(rich table, text, weekday) for one day, from one fetch (or one cache entry)."""
    today = datetime.now(UTC).date()
    weekday_idx = today.weekday() if day_index == 9 else int(day_index) % 7
    day = today + timedelta(days=(weekday_idx - today.weekday()) % 7)
    now = time.monotonic()
    cached = _cached_schedule(day.toordinal(), now)
    if cached is not None:
        return cached[0], cached[1], weekday_idx

    day_start = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
    schedules, error, more_pages = await _fetch_day_schedules(day_start)

    heading = f"<b>Airing on {day:%A, %d %b}</b> (UTC)\n\n"
    bot_username = _bot_username()
    lines = [
        line for line in (_schedule_line(entry, bot_username) for entry in schedules) if line
    ]
    rich_html = _schedule_rich_html(
        day, schedules, bot_username, _schedule_rich_note(error, more_pages, bool(lines))
    )
    result_text = _schedule_text(heading, lines, error, more_pages)
    # Empty days are not cached, so a day with nothing listed yet is fetched again.
    if lines and not error:
        _store_schedule(today.toordinal(), day.toordinal(), now, result_text, rich_html)
    return rich_html, result_text, weekday_idx


def _filler_cache_fresh(now: float) -> bool:
    """The cached show index is set, unexpired, and came from the current fetcher (tests swap it)."""
    return bool(
        _FILLER_SHOWS_CACHE["index"]
        and _FILLER_SHOWS_CACHE["expires_at"] > now
        and _FILLER_SHOWS_CACHE["fetcher"] is _fetch_text
    )


def _parse_filler_directory(page_html: str) -> dict[str, str]:
    """Title -> slug for every show listed on animefillerlist.com/shows."""
    soup = BeautifulSoup(page_html, "html.parser")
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
    return directory


async def _get_filler_directory() -> dict[str, str]:
    """Fetch and cache the animefillerlist.com/shows title->slug index for 6 hours."""
    now = time.monotonic()
    if _filler_cache_fresh(now):
        return _FILLER_SHOWS_CACHE["index"]

    page_html = await _fetch_text("https://www.animefillerlist.com/shows")
    if not page_html:
        return {}

    directory = _parse_filler_directory(page_html)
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


# Label keyword -> result key, checked in this order (the first keyword found wins).
_FILLER_LABEL_KEYS = (
    ("mixed", "mixed_ep"),
    ("anime", "ac_ep"),
    ("manga", "total_ep"),
    ("filler", "filler_ep"),
)


async def _filler_episode_spans(filler_id: str) -> list:
    """The `Episodes` spans of a show's Condensed block, or [] when the page has none."""
    page_html = await _fetch_text(f"https://www.animefillerlist.com/shows/{filler_id}")
    if not page_html:
        return []
    soup = BeautifulSoup(page_html, "html.parser")
    condensed_div = soup.find("div", attrs={"id": "Condensed"})
    if not condensed_div:
        return []
    return condensed_div.find_all("span", attrs={"class": "Episodes"})


def _filler_span_key(span) -> str | None:
    """The result key named by a span's Label text or parent classes, or None."""
    parent = span.parent
    parent_classes = " ".join(parent.get("class", [])).lower() if parent else ""
    label_span = parent.find("span", attrs={"class": "Label"}) if parent else None
    label_text = (label_span.get_text(strip=True).lower() if label_span else "") + " " + parent_classes
    return next((key for keyword, key in _FILLER_LABEL_KEYS if keyword in label_text), None)


def _positional_filler_buckets(positional_ranges: list[str]) -> dict[str, str | None]:
    """Unlabelled ranges in page order: manga canon, mixed, filler, anime canon (2 = canon, filler)."""
    count = len(positional_ranges)
    if count == 2:
        return {"total_ep": positional_ranges[0], "mixed_ep": None, "filler_ep": positional_ranges[1], "ac_ep": None}
    return {
        "total_ep": positional_ranges[0] if count >= 1 else None,
        "mixed_ep": positional_ranges[1] if count >= 3 else None,
        "filler_ep": positional_ranges[2] if count >= 3 else None,
        "ac_ep": positional_ranges[3] if count >= 4 else None,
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

    episode_spans = await _filler_episode_spans(filler_id)
    if not episode_spans:
        return empty_result

    labeled_buckets: dict[str, str] = {}
    positional_ranges: list[str] = []

    for span in episode_spans:
        ep_range = ", ".join(anchor.get_text(strip=True) for anchor in span.find_all("a"))
        positional_ranges.append(ep_range)
        key = _filler_span_key(span)
        if key:
            labeled_buckets[key] = ep_range

    if labeled_buckets:
        return {
            "filler_id": filler_id,
            "total_ep": labeled_buckets.get("total_ep"),
            "mixed_ep": labeled_buckets.get("mixed_ep"),
            "filler_ep": labeled_buckets.get("filler_ep"),
            "ac_ep": labeled_buckets.get("ac_ep"),
        }

    return {"filler_id": filler_id, **_positional_filler_buckets(positional_ranges)}
