"""Anime and manga cards, airing info, browse/archive lists and extra media sections."""

from __future__ import annotations

from typing import Any

from ..helper import (
    country_to_flag,
    format_duration_ms,
    get_current_season,
    ordinal_suffix,
)
from ._core import (
    _FALLBACK_IMAGE_URL,
    _NOT_FOUND,
    AIRING_DB,
    ANIME_DB,
    MANGA_DB,
    _bot_username,
    _clean_description,
    _extract_error_message,
    _format_media_heading,
    _is_sfw_chat,
    _pick_title,
    _query_anilist,
    _resolve_cached_query,
    _safe_int,
    _translate_if_configured,
    get_group_ui_settings,
    get_ui_text,
)
from .queries import (
    AIR_QUERY,
    ANIME_QUERY,
    ANIME_TEMPLATE,
    ARCHIVE_QUERY,
    BROWSE_QUERY,
    CHA_INFO_QUERY,
    DES_INFO_QUERY,
    DESC_INFO_QUERY,
    ISADULT,
    LS_INFO_QUERY,
    MANGA_QUERY,
    PAGE_QUERY,
    RECOMMENDATIONS_QUERY,
    REL_INFO_QUERY,
)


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


async def check_if_adult(id_: int | str) -> str:
    """Return 'True' if the given AniList media ID is marked 18+ adult content, else 'False'."""
    response = await _query_anilist(ISADULT, {"id": int(id_)}, auth=False)
    media = (response.get("data") or {}).get("Media") or {}
    return "True" if bool(media.get("isAdult")) else "False"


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
