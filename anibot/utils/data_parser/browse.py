"""Browse, airing, recommendation, featured-in and seasonal archive lists."""

from __future__ import annotations

from typing import Any

from ..helper import (
    country_to_flag,
    format_countdown,
    get_current_season,
    is_sfw_chat,
    ordinal_suffix,
)
from ..tg import has_next_value
from ._core import (
    _FALLBACK_IMAGE_URL,
    _NOT_FOUND,
    AIRING_DB,
    _bot_username,
    _extract_error_message,
    _linked_title_md,
    _pick_title,
    _query_anilist,
    _resolve_cached_query,
    _safe_int,
    remember_adult_media,
)
from .queries import AIR_QUERY, ARCHIVE_QUERY, BROWSE_QUERY, RECOMMENDATIONS_QUERY
from .user_queries import LS_INFO_QUERY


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


async def get_browse(
    tab: str,
    sfw: bool = False,
    cid: int | None = None,
) -> str:
    """Browse seasonal trending, popular, or upcoming anime."""
    mode = (tab or "trending").lower()
    current_season, current_year = get_current_season(future=(mode == "upcoming"))
    sort_order = "TRENDING_DESC" if mode == "trending" else "POPULARITY_DESC"
    effective_sfw = bool(sfw) or await is_sfw_chat(cid)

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
        f"• {_linked_title_md(item)}"
        for item in media_items
        if isinstance(item, dict) and item.get("format") in allowed_formats
    ]
    heading = f"{mode.capitalize()} animes in {current_season} {current_year}:\n\n"
    if not anime_lines:
        return f"{heading}No anime found."
    return heading + "\n".join(anime_lines[:20])


def _airing_user_entry(anime: dict[str, Any], auth: bool) -> tuple[bool, int | str, str]:
    """(in list, list entry ID, USER DATA line) for the signed-in user's list entry."""
    if auth:
        list_entry = anime.get("mediaListEntry")
        if isinstance(list_entry, dict):
            user_data_line = f"**USER DATA:** `{list_entry.get('status') or 'UNKNOWN'}`\n"
            return True, list_entry.get("id", ""), user_data_line
    return False, "", ""


def _airing_countdown_line(next_airing: Any) -> str:
    """The "Airing Episode N in ..." line, or "" when nothing is scheduled."""
    if not isinstance(next_airing, dict):
        return ""
    seconds_left = max(0, int(next_airing.get("timeUntilAiring") or 0))
    episode = next_airing.get("episode") or "?"
    ordinal = ordinal_suffix(episode)
    countdown = format_countdown(seconds_left) or "Airing now"
    return f"Airing Episode `{episode}{ordinal}` in `{countdown}`"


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
    remember_adult_media(media_id, anime.get("isAdult"))
    is_fav = bool(anime.get("isFavourite"))
    is_adult = bool(anime.get("isAdult"))

    in_list, list_entry_id, user_data_line = _airing_user_entry(anime, auth)

    caption = (
        f"[{country_flag}] **{title}**\n\n"
        f"**ID:** `{media_id}`\n"
        f"**Status:** `{status}`\n"
        f"{user_data_line}"
        f"{_airing_countdown_line(anime.get('nextAiringEpisode'))}"
    )

    site_url = anime.get("siteUrl") or f"https://anilist.co/anime/{media_id}"
    has_next = has_next_value(page_data.get("pageInfo"))
    meta = [media_id, in_list, list_entry_id, is_fav, str(is_adult)]
    return [cover_img, caption], [site_url, has_next], meta


def _archive_line(idx: int, media: dict[str, Any], bot_username: str | None) -> str:
    """One numbered archive entry: linked title (trimmed to fit), format, episodes, score."""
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
    return f"{idx}. [{title}]({deep_link}){suffix}"


async def _fetch_archive_page(
    page_num: int,
    season_name: str,
    year_num: int,
    effective_sfw: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(Page data, media dicts) for one archive page; SFW drops adult entries."""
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
    return page_data, media_items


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
    effective_sfw = bool(sfw) or await is_sfw_chat(cid)

    page_data, media_items = await _fetch_archive_page(page_num, season_name, year_num, effective_sfw)
    if not media_items:
        return None, None

    page_info = dict(page_data.get("pageInfo") or {})
    if page_num >= 5:
        page_info["hasNextPage"] = False
    bot_username = _bot_username()
    lines = [
        (
            f"**Archive: {season_name.capitalize()} {year_num}** "
            f"(Page {page_num}/5, Total: {min(50, int(page_info.get('total') or len(media_items)))})\n"
        )
    ]
    start_index = 1 + (page_num - 1) * 10
    lines.extend(
        _archive_line(idx, media, bot_username)
        for idx, media in enumerate(media_items, start=start_index)
    )
    return "\n".join(lines), page_info
