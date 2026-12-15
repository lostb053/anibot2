"""AniList user profiles, activity, favourites, list updates, progress and scores."""

from __future__ import annotations

import time
from typing import Any

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..tg import last_page_cb, page_nav_row
from ._core import (
    _extract_error_message,
    _pick_title,
    _query_anilist,
)
from .user_queries import (
    ACTIVITY_QUERY,
    ANILIST_MUTATION,
    ANILIST_MUTATION_DEL,
    ANILIST_MUTATION_UP,
    ANIME_MUTATION,
    CHAR_MUTATION,
    FAV_ANI_QUERY,
    FAV_CHAR_QUERY,
    FAV_MANGA_QUERY,
    FAV_STAFF_QUERY,
    FAV_STUDIO_QUERY,
    MANGA_MUTATION,
    PROGRESS_MUTATION,
    PROGRESS_QUERY,
    SCORE_MUTATION,
    STAFF_MUTATION,
    STUDIO_MUTATION,
    USER_QUERY,
    VIEWER_QUERY,
)


def _progress_text(raw_status: str, progress: Any) -> str:
    """The text between the status and the title: "3 of ", " 3 at ", " 3 of " or " "."""
    if raw_status in ("watched episode", "read chapter"):
        return f"{progress} of " if progress is not None else ""
    preposition = "at" if raw_status == "dropped" else "of"
    return f" {progress} {preposition} " if progress is not None else " "


def _activity_line(entry: Any) -> str | None:
    """One "⚬ Watched episode 3 of Title" line, or None for an entry without media or status."""
    media_info = entry.get("media") if isinstance(entry, dict) else None
    if not isinstance(media_info, dict):
        return None
    raw_status = str(entry.get("status") or "").strip()
    if not raw_status:
        return None
    title = _pick_title(media_info.get("title"))
    site_url = media_info.get("siteUrl") or ""
    linked_name = f"[{title}]({site_url})" if site_url else f"**{title}**"
    progress_part = _progress_text(raw_status, entry.get("progress"))
    if raw_status in ("watched episode", "read chapter"):
        return f"⚬ {raw_status.capitalize()} {progress_part}{linked_name}"
    return f"⚬ {raw_status.capitalize()}{progress_part}{linked_name}"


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
    activity_lines = [line for line in map(_activity_line, activities) if line]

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


# /favourites category -> (query, field under User.favourites, heading).
_FAV_CATEGORIES = {
    "ANIME": (FAV_ANI_QUERY, "anime", "Favourite Anime:\n\n"),
    "MANGA": (FAV_MANGA_QUERY, "manga", "Favourite Manga:\n\n"),
    "CHAR": (FAV_CHAR_QUERY, "characters", "Favourite Characters:\n\n"),
    "STAFF": (FAV_STAFF_QUERY, "staff", "Favourite Staff:\n\n"),
    "STUDIO": (FAV_STUDIO_QUERY, "studios", "Favourite Studios:\n\n"),
}


def _favourite_name(node: dict[str, Any]) -> str:
    """Display name of a favourites node: a media title, a person, or a studio."""
    if "title" in node:
        return _pick_title(node.get("title"))
    name = node.get("name")
    if isinstance(name, dict):
        return name.get("full") or "Unknown"
    return name or "Unknown"


async def get_user_favourites(
    id_: int | str,
    user: int,
    req: str,
    page: int | str,
    show_back: str,
    display_user: int | None = None,
) -> list[Any]:
    """Fetch a page of an AniList user's favourite anime, manga, characters, staff or studios."""
    anilist_user_id = int(id_)
    page_num = max(1, int(page))

    query, fav_field, heading = _FAV_CATEGORIES.get(req, _FAV_CATEGORIES["MANGA"])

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
        item_name = _favourite_name(node)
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
    nav_row = page_nav_row(
        page_num,
        has_next,
        f"myfavqry_{req}_{anilist_user_id}_{page_num - 1}_{show_back}_{target_user}",
        f"myfavqry_{req}_{anilist_user_id}_{page_num + 1}_{show_back}_{target_user}",
        f"myfavqry_{req}_{anilist_user_id}_1_{show_back}_{target_user}",
        last_page_cb(
            fav_data.get("pageInfo"),
            lambda n: f"myfavqry_{req}_{anilist_user_id}_{n}_{show_back}_{target_user}",
        ),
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


async def toggle_favourites(id_: int, media: str, user: int) -> str:
    """Toggle an anime, manga, character, staff member or studio in the user's AniList favourites."""
    mutation_map = {
        "ANIME": ANIME_MUTATION,
        "AIRING": ANIME_MUTATION,
        "CHARACTER": CHAR_MUTATION,
        "MANGA": MANGA_MUTATION,
        "STAFF": STAFF_MUTATION,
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


def _user_stats_caption(statistics: dict[str, Any]) -> str:
    """The anime and manga statistics block of a /user or /flex card."""
    anime_stats = statistics.get("anime") or {}
    manga_stats = statistics.get("manga") or {}
    return (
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


def _user_card_buttons(
    user_data: dict[str, Any],
    user_id: Any,
    owner_id: int | str | None,
    *,
    own_card: bool,
) -> list[list[InlineKeyboardButton]]:
    """Favourites and Activity (on the viewer's own card only) above a Profile link."""
    button_rows: list[list[InlineKeyboardButton]] = []
    if own_card:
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
    return button_rows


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
    stats_caption = _user_stats_caption(user_data.get("statistics") or {})
    owner_id = user if display_user is None else display_user
    button_rows = _user_card_buttons(user_data, user_id, owner_id, own_card=not is_public_lookup)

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
    # A failed delete still returns {"deleted": false}, and an update that matched no
    # entry returns [], so a non-null payload alone is not success.
    if result_field == "DeleteMediaListEntry":
        succeeded = isinstance(payload, dict) and bool(payload.get("deleted"))
    elif result_field == "UpdateMediaListEntries":
        succeeded = isinstance(payload, list) and bool(payload)
    else:
        succeeded = isinstance(payload, dict)
    return "ok" if succeeded else "failed"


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
    progress = int(list_entry.get("progress") or 0)
    return {
        "id": media["id"],
        "type": media.get("type") or normalized_type,
        "title": title,
        "total": total,
        "aired": _aired_episodes(media, normalized_type, total),
        "progress": progress,
        "status": list_entry.get("status"),
    }


def _aired_episodes(media: dict, media_type: str, total: int | None) -> int | None:
    """Episodes released so far, for an airing anime whose final count is unknown."""
    if media_type != "ANIME" or total is not None:
        return None
    next_ep = (media.get("nextAiringEpisode") or {}).get("episode")
    # Before episode 1 airs there is nothing to cap against, so leave progress unbounded.
    if isinstance(next_ep, int) and next_ep > 1:
        return next_ep - 1
    return None


def progress_limit(info: dict) -> int | None:
    """Highest progress allowed: the total, else episodes aired so far (never below current)."""
    if info.get("total"):
        return info["total"]
    aired = info.get("aired")
    if aired is None:
        return None
    return max(aired, int(info.get("progress") or 0))


def _clamped_progress(info: dict[str, Any], progress: int) -> int:
    """`progress`, at least 0 and at most what has come out (see `progress_limit`)."""
    clamped = max(0, int(progress))
    limit = progress_limit(info)
    return clamped if limit is None else min(limit, clamped)


def _status_for_progress(status: str | None, total: int | None, progress: int) -> str | None:
    """COMPLETED at the last episode/chapter, CURRENT once started (or with no status yet)."""
    if total is not None and 0 < total <= progress:
        return "COMPLETED"
    if (progress > 0 and status in (None, "PLANNING")) or status is None:
        return "CURRENT"
    return status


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

    clamped = _clamped_progress(info, progress)
    new_status = _status_for_progress(info["status"], info["total"], clamped)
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
