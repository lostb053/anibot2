"""Anime and manga cards and their extra info sections."""

from __future__ import annotations

from typing import Any

from ..helper import country_to_flag, format_countdown, ordinal_suffix
from ..tg import has_next_value
from ._core import (
    _FALLBACK_IMAGE_URL,
    _NOT_FOUND,
    ANIME_DB,
    CARD_BULLET,
    CARD_LABELS,
    MANGA_DB,
    _bot_username,
    _clean_description,
    _extract_error_message,
    _format_media_heading,
    _pick_title,
    _query_anilist,
    _resolve_cached_query,
    _translate_if_configured,
    remember_adult_media,
    store_card_extras,
)
from .queries import (
    ANIME_QUERY,
    ANIME_TEMPLATE,
    CHA_INFO_QUERY,
    DES_INFO_QUERY,
    DESC_INFO_QUERY,
    ISADULT,
    MANGA_QUERY,
    PAGE_QUERY,
    REL_INFO_QUERY,
)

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


def _related_series(media_data: dict[str, Any], sfw: bool = False) -> str:
    """Format a media's relations as "• Title (TYPE) `RELATION`" lines.

    With sfw enabled, relations not explicitly marked non-adult are left out.
    """
    relation_lines: list[str] = []
    for edge in ((media_data.get("relations") or {}).get("edges")) or []:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node") or {}
        if sfw and node.get("isAdult") is not False:
            continue
        rel_title = _pick_title(node.get("title"))
        rel_media_type = node.get("type") or "UNKNOWN"
        rel_kind = edge.get("relationType") or "RELATED"
        relation_lines.append(f"• {rel_title} ({rel_media_type}) `{rel_kind}`")
    return "\n".join(relation_lines) + "\n" if relation_lines else "No related series found."


async def _description_section(
    entity_data: dict[str, Any], media_pic: str | None
) -> tuple[str, str | None, None]:
    """The "desc" section: the media banner (or character image) and the translated synopsis."""
    cleaned_desc, _ = _clean_description(entity_data.get("description"))
    synopsis: str | None = cleaned_desc if cleaned_desc else None
    if synopsis:
        synopsis = await _translate_if_configured(synopsis)
    image_url = (
        media_pic
        if media_pic is not None
        else ((entity_data.get("image") or {}).get("large") or _FALLBACK_IMAGE_URL)
    )
    return image_url, synopsis, None


def _additional_info_request(
    entity_id: int, is_media: bool, section: str | None, page: int
) -> tuple[str, dict[str, Any]]:
    """The GraphQL query and variables get_additional_info sends for this section."""
    variables: dict[str, Any] = {"id": entity_id}
    if section == "char":
        variables["page"] = max(1, int(page))
    query = _MEDIA_SECTION_QUERIES.get(section or "", REL_INFO_QUERY) if is_media else DESC_INFO_QUERY
    return query, variables


def _media_section(section: str | None, entity_data: dict[str, Any], media_pic: str, sfw: bool):
    """(banner, cast text, page info) for "char", else (banner, related series, None)."""
    if section == "char":
        cast_text, page_info = _cast_list(entity_data)
        return media_pic, cast_text, page_info
    return media_pic, _related_series(entity_data, sfw=sfw), None


def _media_allowed(entity_id: int, entity_data: dict[str, Any], sfw: bool) -> bool:
    """Remember the media's 18+ flag; with sfw, only media marked non-adult is allowed."""
    if sfw and entity_data.get("isAdult") is not False:
        return False
    if "isAdult" in entity_data:
        remember_adult_media(entity_id, entity_data["isAdult"])
    return True


async def get_additional_info(
    entity_id: int | str,
    category: str,
    section: str | None = None,
    auth: bool = False,
    user: int | None = None,
    page: int = 0,
    *,
    sfw: bool = False,
):
    """Fetch one extra section for a media (category "ANI") or character (any other category).

    Always returns (image_url, text, page_info); page_info is None except for "char".
    section "desc" -> (image_url, synopsis or None, None)      [media or character]
    section "char" -> (banner_url, cast_text, page_info)        [media only]
    anything else  -> (banner_url, related_series_text, None)   [media only]
    With sfw enabled, return None unless the selected media is explicitly non-adult.
    """
    entity_id = int(entity_id)
    is_media = category == "ANI"
    query, variables = _additional_info_request(entity_id, is_media, section, page)
    response = await _query_anilist(query, variables, auth=auth, user=user)
    raw_data = response.get("data") or {}
    if not is_media:
        # A character has only a description (DESC_INFO_QUERY), whatever section was asked.
        return await _description_section(raw_data.get("Character") or {}, None)

    entity_data = raw_data.get("Media") or {}
    if not _media_allowed(entity_id, entity_data, sfw):
        return None
    media_pic = f"https://img.anili.st/media/{entity_id}"
    if section == "desc":
        return await _description_section(entity_data, media_pic)
    return _media_section(section, entity_data, media_pic, sfw)


def _anime_relation(edge) -> tuple[str | None, str, int | str] | None:
    """(relation type, title, AniList ID or "None") of an anime relation edge; None for others."""
    if not isinstance(edge, dict):
        return None
    node = edge.get("node") or {}
    if node.get("type") != "ANIME":
        return None
    node_id = node.get("id")
    return (
        edge.get("relationType"),
        _pick_title(node.get("title"), prefer_english=True),
        "None" if node_id is None else node_id,
    )


def _extract_relations(
    edges: list[dict[str, Any]],
    ui_labels: dict[str, str],
) -> tuple[str, int | str, str, int | str]:
    """Extract first anime prequel and sequel lines and IDs from relation edges."""
    found: dict[str, tuple[str, int | str]] = {}
    for edge in edges:
        relation = _anime_relation(edge)
        if relation is None:
            continue
        rel_type, rel_title, node_id = relation
        # A relation without an ID ("None") doesn't count as found: a later one may replace it.
        if rel_type in ("PREQUEL", "SEQUEL") and found.get(rel_type, ("", "None"))[1] == "None":
            label = ui_labels["prequel" if rel_type == "PREQUEL" else "sequel"]
            found[rel_type] = (f"**{label}:** `{rel_title}`\n", node_id)
    prequel_line, prequel_id = found.get("PREQUEL", ("", "None"))
    sequel_line, sequel_id = found.get("SEQUEL", ("", "None"))
    return prequel_line, prequel_id, sequel_line, sequel_id


def _entry_progress_suffix(list_entry: dict[str, Any], media_type: str | None) -> str:
    """", 12EPs watched" / ", 30 Chapters read", or "" before any progress."""
    entry_progress = list_entry.get("progress") or 0
    if entry_progress <= 0:
        return ""
    unit = " Chapters read" if media_type == "MANGA" else "EPs watched"
    return f", {entry_progress}{unit}"


def _user_data_line(bullet: str, ui_labels: dict[str, str], value: str, trailing_newline: bool) -> str:
    line = f"{bullet}**{ui_labels['user_data']}:** `{value}`"
    return f"{line}\n" if trailing_newline else f"\n{line}"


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
        if not fav_suffix:
            return False, "", ""
        return False, "", _user_data_line(bullet, ui_labels, fav_suffix.lstrip(", "), trailing_newline)
    entry_score = list_entry.get("score")
    progress_suffix = _entry_progress_suffix(list_entry, media_data.get("type"))
    score_suffix = f" and scored {entry_score}" if entry_score else ""
    entry_status = list_entry.get("status") or "UNKNOWN"
    value = f"{entry_status}{progress_suffix}{fav_suffix}{score_suffix}"
    return True, list_entry.get("id", ""), _user_data_line(bullet, ui_labels, value, trailing_newline)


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
        countdown = format_countdown(seconds_left) or "Airing now"
        ep_num = next_airing.get("episode") or "?"
        air_summary = f"{countdown} | {ep_num}{ordinal_suffix(str(ep_num))} eps"
        return f"{bullet}**{ui_labels['status']}:** `{status}`\n{bullet}**{ui_labels['next_airing']}:** `{air_summary}`"
    eps_suffix = f"` | `{episodes} eps" if episodes is not None else ""
    return f"{bullet}**{ui_labels['status']}:** `{status}{eps_suffix}`"


def _anime_optional_lines(
    media_data: dict[str, Any],
    bullet: str,
    ui_labels: dict[str, str],
) -> tuple[str, str, str, str]:
    """The score, tags, genres and duration lines of an anime card ("" when absent)."""
    score = media_data.get("averageScore")
    score_line = f"\n{bullet}**{ui_labels['score']}:** `{score}%` 🌟" if score is not None else ""
    tag_names = [
        str(tag["name"])
        for tag in (media_data.get("tags") or [])
        if isinstance(tag, dict) and tag.get("name")
    ]
    tags_line = f"\n{bullet}**{ui_labels['tags']}:** `{', '.join(tag_names[:5])}`" if tag_names else ""

    genres = [str(g) for g in (media_data.get("genres") or []) if g]
    genres_line = f"\n{bullet}**{ui_labels['genres']}:** `{', '.join(genres)}`" if genres else ""

    duration = media_data.get("duration")
    duration_line = (
        f"\n{bullet}**{ui_labels['duration']}:** `{duration} min/ep`"
        if duration is not None
        else ""
    )
    return score_line, tags_line, genres_line, duration_line


def _trailer_link(trailer: Any) -> str:
    """An HTML link to a YouTube trailer, or "N/A"."""
    if isinstance(trailer, dict) and trailer.get("site") == "youtube" and trailer.get("id"):
        return f"<a href='https://youtu.be/{trailer['id']}'>Trailer</a>"
    return "N/A"


async def _format_anime_card(
    media_data: dict[str, Any],
    auth: bool,
    compact_name: bool = False,
):
    """Build the formatted caption, banner URL, metadata list, and prequel/sequel IDs for an anime."""
    media_id = media_data.get("id")
    mal_id = media_data.get("idMal") or "N/A"
    media_format = media_data.get("format") or "N/A"
    country_flag = country_to_flag(media_data.get("countryOfOrigin"))
    source = media_data.get("source") or "N/A"
    is_adult = bool(media_data.get("isAdult"))
    site_url = media_data.get("siteUrl") or f"https://anilist.co/anime/{media_id}"

    bullet, ui_labels = CARD_BULLET, CARD_LABELS

    score_line, tags_line, genres_line, duration_line = _anime_optional_lines(media_data, bullet, ui_labels)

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
    status_air = _format_airing_status(media_data, bullet, ui_labels)

    trailer_link = _trailer_link(media_data.get("trailer"))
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
    store_card_extras(media_data, "anime")
    return banner_url, caption, meta, prequel_id, sequel_id


async def get_anime(
    vars_: dict[str, Any],
    auth: bool = False,
    user: int | None = None,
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
        media_data, auth, compact_name=False
    )
    if banner_url is None:
        return [caption]
    return banner_url, caption, meta, prequel_id, sequel_id


async def get_anilist(
    qdb: str,
    page: int | str,
    auth: bool = False,
    user: int | None = None,
    *,
    media_id: int | None = None,
):
    """Fetch paginated anime search results using a cached query key."""
    if media_id is not None:  # one title by ID (a card redrawn after a list change)
        variables: dict[str, Any] = {"id": int(media_id), "page": 1}
    else:
        search_term = await _resolve_cached_query(ANIME_DB, qdb, "anime")
        if not search_term:
            return list(_NOT_FOUND)
        variables = {"search": search_term, "page": max(1, int(page))}

    response = await _query_anilist(
        PAGE_QUERY,
        variables,
        auth=auth,
        user=user,
    )
    page_data = (response.get("data") or {}).get("Page") or {}
    media_list = page_data.get("media") or []
    if not media_list:
        return list(_NOT_FOUND)

    banner_url, caption, meta, _, _ = await _format_anime_card(
        media_list[0], auth, compact_name=True
    )
    if banner_url is None:
        return [caption]
    has_next = has_next_value(page_data.get("pageInfo"))
    return banner_url, [caption, has_next], meta


async def _card_variables(
    cache_db: Any,
    kind: str,
    qdb: str,
    page: int | str,
    media_id: int | None,
) -> dict[str, Any] | None:
    """Query variables for one title by ID, or for a page of a cached search (None if it expired)."""
    if media_id is not None:  # one title by ID (a card redrawn after a list change)
        return {"id": int(media_id), "page": 1}
    search_term = await _resolve_cached_query(cache_db, qdb, kind)
    if not search_term:
        return None
    return {"search": search_term, "page": max(1, int(page))}


def _or_na(value: Any) -> Any:
    """The value itself, or "N/A" when it is None (0 stays 0)."""
    return value if value is not None else "N/A"


async def _manga_description(raw_description: Any, media_id: Any) -> tuple[str, str]:
    """(description cut to 500 chars and translated if configured, "more info" link if it was cut)."""
    description, was_truncated = _clean_description(
        raw_description,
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
    return description, more_info_link


async def get_manga(
    qdb: str,
    page: int | str,
    auth: bool = False,
    user: int | None = None,
    *,
    media_id: int | None = None,
):
    """Fetch paginated manga search results with sanitized description and user list metadata."""
    variables = await _card_variables(MANGA_DB, "manga", qdb, page, media_id)
    if variables is None:
        return list(_NOT_FOUND)

    response = await _query_anilist(
        MANGA_QUERY,
        variables,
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
    volumes = _or_na(manga.get("volumes"))
    chapters = _or_na(manga.get("chapters"))
    score = _or_na(manga.get("averageScore"))
    site_url = manga.get("siteUrl") or f"https://anilist.co/manga/{media_id}"
    media_format = manga.get("format") or "N/A"
    source = manga.get("source") or "N/A"
    country_flag = country_to_flag(manga.get("countryOfOrigin"))
    is_fav = bool(manga.get("isFavourite"))
    is_adult = bool(manga.get("isAdult"))

    description, more_info_link = await _manga_description(manga.get("description"), media_id)

    bullet, ui_labels = CARD_BULLET, CARD_LABELS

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
    has_next = has_next_value(page_data.get("pageInfo"))
    meta = [media_id, in_list, list_entry_id, is_fav, str(is_adult)]
    store_card_extras(manga, "manga")
    return banner_url, [caption, has_next, site_url], meta


async def check_if_adult(id_: int | str, *, fail_closed: bool = False) -> str:
    """Return 'True' if the given AniList media ID is marked 18+ adult content, else 'False'.

    With `fail_closed`, a failed lookup (an AniList error, or no isAdult flag in the
    reply) counts as 18+ instead of safe.
    """
    response = await _query_anilist(ISADULT, {"id": int(id_)}, auth=False)
    media = (response.get("data") or {}).get("Media")
    if fail_closed and (
        response.get("errors")
        or not isinstance(media, dict)
        or not isinstance(media.get("isAdult"), bool)  # missing or null: unknown
    ):
        return "True"
    media = media if isinstance(media, dict) else {}
    return "True" if bool(media.get("isAdult")) else "False"
