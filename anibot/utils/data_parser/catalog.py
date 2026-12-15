"""Studios, tags, genres, top lists, characters, staff, watch links and birthdays."""

from __future__ import annotations

import html
from typing import Any

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..helper import chunk_lines, is_int_text, is_sfw_chat
from ..tg import has_next_value, last_page_cb, page_nav_row
from ._core import (
    _FALLBACK_IMAGE_URL,
    _NOT_FOUND,
    CHAR_DB,
    STUDIO_DB,
    _bot_or_anilist_url,
    _bot_username,
    _clean_description,
    _extract_error_message,
    _fetch_tag_catalog,
    _format_fuzzy_date,
    _join_lines_within_limit,
    _linked_title_md,
    _pick_title,
    _query_anilist,
    _resolve_cached_query,
    _safe_int,
    get_taxonomy_response,
)
from .catalog_queries import (
    ALLTOP_QUERY,
    BIRTHDAY_CHARACTERS_QUERY,
    CHARACTER_QUERY,
    GET_GENRES,
    STAFF_QUERY,
    STUDIO_ANI_QUERY,
    STUDIO_QUERY,
    TOP_QUERY,
    TOPT_QUERY,
)
from .queries import WATCH_LINKS_QUERY

# Studios, studio anime, /top and /staff page through at most this many pages.
MAX_LIST_PAGE = 5

# Shown on character, staff and studio cards the requester has favourited.
FAV_LINE = "❤️ In your favourites"


async def get_studios(
    query: str,
    page: int | str,
    user: int,
    display_user: int | None = None,
    auth: bool = False,
):
    """Search AniList studios with pagination and optional favourite toggle button."""
    page_num = max(1, min(MAX_LIST_PAGE, int(page)))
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
    fav_line = f"{FAV_LINE}\n" if is_fav else ""
    message_text = (
        f"**{studio_name}**\n\n"
        f"**ID:** {studio_id}\n"
        f"{fav_line}"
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

    has_next = has_next_value(page_data.get("pageInfo")) and page_num < MAX_LIST_PAGE
    nav_row = page_nav_row(
        page_num,
        has_next,
        f"pgstudio_{page_num - 1}_{query}_{auth}_{target_user}",
        f"pgstudio_{page_num + 1}_{query}_{auth}_{target_user}",
        f"pgstudio_1_{query}_{auth}_{target_user}",
        last_page_cb(
            page_data.get("pageInfo"),
            lambda n: f"pgstudio_{n}_{query}_{auth}_{target_user}",
            MAX_LIST_PAGE,
        ),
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
    page_num = max(1, min(MAX_LIST_PAGE, int(page)))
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
        season_year = node.get("seasonYear")
        year_suffix = f" __({season_year})__" if season_year is not None else ""
        lines.append(f"⚬ {_linked_title_md(node)}{year_suffix}")

    target_user = display_user if display_user else user
    has_next = bool((media_conn.get("pageInfo") or {}).get("hasNextPage")) and page_num < MAX_LIST_PAGE
    button_rows: list[list[InlineKeyboardButton]] = []
    nav_row = page_nav_row(
        page_num,
        has_next,
        f"stuani_{page_num - 1}_{studio_id}_{studio_page}_{query}_{auth}_{target_user}",
        f"stuani_{page_num + 1}_{studio_id}_{studio_page}_{query}_{auth}_{target_user}",
        f"stuani_1_{studio_id}_{studio_page}_{query}_{auth}_{target_user}",
        last_page_cb(
            media_conn.get("pageInfo"),
            lambda n: f"stuani_{n}_{studio_id}_{studio_page}_{query}_{auth}_{target_user}",
            MAX_LIST_PAGE,
        ),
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


async def get_all_tags(text: str | None = None) -> list[str]:
    """Return SFW (or NSFW if 'nsfw' in text) AniList tag names as one or more messages.

    The SFW list alone is past Telegram's 4096-character limit, so it is split
    into several messages, each with its own code span.
    """
    sfw_tags, nsfw_tags, _ = await _fetch_tag_catalog()
    want_nsfw = text is not None and "nsfw" in text.lower()
    selected_tags = nsfw_tags if want_nsfw else sfw_tags
    if not selected_tags:
        return ["**Tags List:**\n\nNo tags available."]
    messages = [f"`{chunk}`" for chunk in chunk_lines(selected_tags, sep=", ")]
    messages[0] = f"**Tags List:**\n\n{messages[0]}"
    return messages


def _code_list(names: list[str]) -> str:
    return ", ".join(f"<code>{html.escape(name)}</code>" for name in names)


async def get_taxonomy_rich(kind: str, want_nsfw: bool = False) -> str | None:
    """Genres, or tags grouped by AniList category in collapsible sections, as rich HTML.

    Returns None when AniList sent nothing, so the caller keeps the plain listing.
    `want_nsfw` lists the 18+ tags instead of the rest, like `/gettags nsfw`.
    """
    data = (await get_taxonomy_response()).get("data") or {}
    if kind == "genres":
        return _genres_rich(data)
    return _tags_rich(data, want_nsfw)


def _genres_rich(data: dict) -> str | None:
    """AniList genres as a three-column table, or None when there are none."""
    genres = [str(genre) for genre in data.get("GenreCollection") or [] if genre]
    if not genres:
        return None
    rows = [genres[idx : idx + 3] for idx in range(0, len(genres), 3)]
    cells = "".join(
        "<tr>" + "".join(f"<td><code>{html.escape(name)}</code></td>" for name in row) + "</tr>"
        for row in rows
    )
    return (
        f"<h3>🎭 AniList genres ({len(genres)})</h3>"
        f"<table bordered compact>{cells}</table>"
        "<footer>Use one with /top, e.g. <code>/top Romance</code></footer>"
    )


def _tag_groups(data: dict, want_nsfw: bool) -> tuple[dict[str, dict[str, list[str]]], int]:
    """Tag names grouped by top category and subcategory, and how many there are."""
    groups: dict[str, dict[str, list[str]]] = {}
    total = 0
    for entry in data.get("MediaTagCollection") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        if bool(entry.get("isAdult")) != want_nsfw:
            continue
        top, _, sub = str(entry.get("category") or "Other").partition("-")
        groups.setdefault(top, {}).setdefault(sub, []).append(str(entry["name"]))
        total += 1
    return groups, total


def _tags_rich(data: dict, want_nsfw: bool) -> str | None:
    """Tags in one collapsible section per category, or None when there are none."""
    groups, total = _tag_groups(data, want_nsfw)
    if not total:
        return None

    sections = []
    for top in sorted(groups):
        subgroups = groups[top]
        count = sum(len(names) for names in subgroups.values())
        body = "".join(
            (f"<p><b>{html.escape(sub)}</b>: " if sub else "<p>") + _code_list(sorted(names)) + "</p>"
            for sub, names in sorted(subgroups.items())
        )
        sections.append(
            f"<details><summary><b>{html.escape(top)}</b> · {count}</summary>{body}</details>"
        )
    title = "🔞 18+ tags" if want_nsfw else "🏷 AniList tags"
    hint = "" if want_nsfw else " · <code>/gettags nsfw</code> lists the 18+ ones"
    return (
        f"<h3>{title} ({total})</h3>"
        + "".join(sections)
        + f"<footer>Tap a category to open it. Use a tag with /top{hint}</footer>"
    )


async def get_all_genres() -> str:
    """Return formatted list of all AniList genres."""
    response = await _query_anilist(GET_GENRES, auth=False)
    genres = ((response.get("data") or {}).get("GenreCollection")) or []
    if not genres:
        return "**Genres List:**\n\nNo genres available."
    formatted_genres = "\n".join(f"`{genre}`" for genre in genres if genre)
    return f"**Genres List:**\n\n{formatted_genres}\n"


async def get_top_animes(
    genre_or_tag_arg: str,
    page: int | str,
    user: int,
    sfw: bool = False,
    cid: int | None = None,
):
    """Fetch top-scored anime overall or filtered by genre/tag.

    Returns:
        1-element `[error_msg]` on failure, or `([caption_text, is_nsfw], markup)` on
        success, where `is_nsfw` marks an 18+ genre/tag and `markup` holds the page
        buttons (None when there is only one page).
    """
    page_num = max(1, min(MAX_LIST_PAGE, _safe_int(page, 1) or 1))
    genre_or_tag = (genre_or_tag_arg or "None").strip()
    effective_sfw = bool(sfw) or await is_sfw_chat(cid)
    is_nsfw = False

    variables: dict[str, Any] = {"page": page_num}
    if effective_sfw:
        variables["isAdult"] = False
    if genre_or_tag == "None":
        header = "Top animes:\n\n"
        page_data, media_items = await _top_page(ALLTOP_QUERY, variables, user)
    else:
        variables = {"gnr": genre_or_tag.lower(), **variables}
        header, page_data, media_items, is_nsfw = await _top_by_genre_or_tag(genre_or_tag, variables, user)
    if not media_items:
        return list(_NOT_FOUND)

    title_lines = [
        f"⚬ {_linked_title_md(item)}"
        for item in media_items
        if isinstance(item, dict)
    ]
    page_info = page_data.get("pageInfo") or {}
    total_count = page_info.get("total", len(title_lines))
    message_text = (
        f"{header}" + "\n".join(title_lines) + f"\n\nTotal available animes: `{total_count}`"
    )

    return [message_text, is_nsfw], _top_nav_markup(genre_or_tag, page_num, page_info, user)


async def _top_page(query: str, variables: dict[str, Any], user: int) -> tuple[dict, list]:
    """(Page object, media list) of one top-anime query."""
    response = await _query_anilist(query, variables, auth=False, user=user)
    page_data = (response.get("data") or {}).get("Page") or {}
    return page_data, page_data.get("media") or []


async def _top_by_genre_or_tag(
    genre_or_tag: str, variables: dict[str, Any], user: int
) -> tuple[str, dict, list, bool]:
    """Top anime for a genre, else for a tag of that name: (header, page, media, is_nsfw)."""
    page_data, media_items = await _top_page(TOP_QUERY, variables, user)
    if media_items:
        header = f"Top animes for genre `{genre_or_tag.capitalize()}`:\n\n"
        return header, page_data, media_items, genre_or_tag.lower() == "hentai"
    header = f"Top animes for tag `{genre_or_tag.capitalize()}`:\n\n"
    page_data, media_items = await _top_page(TOPT_QUERY, variables, user)
    if not media_items:
        return header, page_data, media_items, False
    _, _, nsfw_lower_set = await _fetch_tag_catalog()
    return header, page_data, media_items, genre_or_tag.lower() in nsfw_lower_set


def _top_nav_markup(genre_or_tag: str, page_num: int, page_info: dict, user: int) -> InlineKeyboardMarkup | None:
    """Page buttons for /top, or None when there is only one page."""
    has_next = bool(page_info.get("hasNextPage")) and page_num < MAX_LIST_PAGE
    nav_row = page_nav_row(
        page_num,
        has_next,
        f"topanimu_{genre_or_tag}_{page_num - 1}_{user}",
        f"topanimu_{genre_or_tag}_{page_num + 1}_{user}",
        f"topanimu_{genre_or_tag}_1_{user}",
        last_page_cb(page_info, lambda n: f"topanimu_{genre_or_tag}_{n}_{user}", MAX_LIST_PAGE),
    )
    return InlineKeyboardMarkup([nav_row]) if nav_row else None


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

    va_section = _voice_actor_section(_character_voice_actors(char_data)[:10])

    native_line = f"__{native_name}__\n" if native_name else ""
    fav_line = f"{FAV_LINE}\n" if is_fav else ""
    caption_text = (
        f"\n**{full_name}**\n"
        f"{native_line}\n"
        f"**ID:** `{char_id}`\n"
        f"{fav_line}"
        f"{va_section}\n"
        f"<a href='{site_url}'>Visit Website</a>"
    )
    has_next = has_next_value(page_data.get("pageInfo"))
    return image_url, [caption_text, has_next], [char_id, is_fav]


def _character_voice_actors(char_data: dict[str, Any]) -> list[str]:
    """Distinct voice actors across a character's media, as markdown links when possible."""
    voice_actors: list[str] = []
    for edge in (char_data.get("media") or {}).get("edges") or []:
        if not isinstance(edge, dict):
            continue
        for actor in edge.get("voiceActors") or []:
            formatted_actor = _format_voice_actor(actor)
            if formatted_actor and formatted_actor not in voice_actors:
                voice_actors.append(formatted_actor)
    return voice_actors


def _format_voice_actor(actor: Any) -> str | None:
    """`[Name](url)`, or the bare name; None when the actor has no name."""
    if not isinstance(actor, dict):
        return None
    actor_name = (actor.get("name") or {}).get("full")
    if not actor_name:
        return None
    actor_url = actor.get("siteUrl")
    return f"[{actor_name}]({actor_url})" if actor_url else actor_name


def _voice_actor_section(voice_actors: list[str]) -> str:
    """The card's Voice Actors line ("A, B and C"), or "" when there are none."""
    if not voice_actors:
        return ""
    if len(voice_actors) == 1:
        joined = voice_actors[0]
    else:
        joined = f"{', '.join(voice_actors[:-1])} and {voice_actors[-1]}"
    return f"\n**Voice Actors:** {joined}\n"


def _staff_detail_lines(staff: dict[str, Any], full_name: str) -> list[str]:
    """Header, ID, optional personal facts, birth/death dates and a spoiler-free bio."""
    native_name = (staff.get("name") or {}).get("native")
    header = f"**{full_name}**" + (f" (`{native_name}`)" if native_name else "")
    details = [header, f"**ID:** `{staff.get('id')}`"]
    if staff.get("isFavourite"):
        details.append(FAV_LINE)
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


def _staff_credit_lines(staff: dict[str, Any], bot_username: str) -> list[str]:
    """HTML "• Title — Role" lines for each production credit."""
    lines: list[str] = []
    for edge in ((staff.get("staffMedia") or {}).get("edges")) or []:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node") or {}
        media_id = node.get("id", "")
        media_type = (node.get("type") or "ANIME").lower()
        site_url = node.get("siteUrl") or f"https://anilist.co/{media_type}/{media_id}"
        # The bot has an anime deep link only: manga credits open on AniList.
        media_url = (
            _bot_or_anilist_url(bot_username, "anime", media_id, site_url)
            if media_type == "anime"
            else site_url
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


async def get_staff(
    query: str | int,
    page: int = 1,
    auth: bool = False,
    user: int | None = None,
) -> dict[str, Any] | None:
    """Fetch staff / voice actor bio, production credits, and voiced characters.

    With `auth`, the request runs as `user` so `is_fav` reflects their favourites.
    """
    page_num = max(1, min(MAX_LIST_PAGE, _safe_int(page, 1) or 1))
    variables: dict[str, Any] = {"page": page_num}
    query_str = str(query).strip()
    if is_int_text(query_str):
        variables["id"] = int(query_str)
    else:
        variables["search"] = query_str

    response = await _query_anilist(STAFF_QUERY, variables, auth=auth, user=user)
    page_data = (response.get("data") or {}).get("Page") or {}
    staff_list = page_data.get("staff") or []
    if not staff_list or not isinstance(staff_list[0], dict):
        return None

    staff = staff_list[0]
    staff_id = staff.get("id")
    full_name = (staff.get("name") or {}).get("full") or "Unknown"
    bot_username = _bot_username()
    media_head = f"<b>Staff Credits for {html.escape(full_name)}:</b>\n\n"
    char_head = f"<b>Characters Voiced by {html.escape(full_name)}:</b>\n\n"
    # Photo captions are cut at 1024 characters: leave room for the heading, so the
    # cut never lands inside a link tag.
    media_text = _join_lines_within_limit(
        _staff_credit_lines(staff, bot_username),
        "No staff credits found.",
        max_chars=min(950, 1024 - len(media_head)),
    )
    char_text = _join_lines_within_limit(
        _voiced_character_lines(staff, bot_username),
        "No voiced characters found.",
        max_chars=min(950, 1024 - len(char_head)),
    )
    return {
        "id": staff_id,
        "is_fav": bool(staff.get("isFavourite")),
        "caption": "\n".join(_staff_detail_lines(staff, full_name)),
        "image": (staff.get("image") or {}).get("large"),
        "siteUrl": staff.get("siteUrl") or f"https://anilist.co/staff/{staff_id}",
        "media_text": media_head + media_text,
        "char_text": char_head + char_text,
        "page_info": page_data.get("pageInfo") or {},
    }


def _streaming_lines(links: list) -> list[str]:
    """One "• site (language)" link line per enabled streaming site, first URL wins."""
    lines: list[str] = []
    seen_urls: set[str] = set()
    for link in links:
        if not isinstance(link, dict) or link.get("type") != "STREAMING" or link.get("isDisabled"):
            continue
        url = link.get("url")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        language = f" ({html.escape(link['language'])})" if link.get("language") else ""
        site = html.escape(link.get("site") or "Link")
        lines.append(f'• <a href="{html.escape(url, quote=True)}">{site}</a>{language}')
    return lines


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

    lines = _streaming_lines(media_data.get("externalLinks") or [])
    if not lines:
        return (
            f"No official streaming links are listed on AniList for <b>{title}</b>.\n"
            f'<a href="{html.escape(site_url, quote=True)}">AniList page</a>'
        )
    return f"<b>Where to watch {title}</b>\n\n" + "\n".join(lines)


def _birthday_line(char: Any, bot_user: str, sfw: bool) -> str | None:
    """One birthday character as a linked line, or None to skip it (bad data, or 18+ when sfw)."""
    if not isinstance(char, dict) or not char.get("id"):
        return None
    nodes = ((char.get("media") or {}).get("nodes")) or []
    top_media = nodes[0] if nodes and isinstance(nodes[0], dict) else {}
    if sfw and top_media.get("isAdult"):
        return None
    name = html.escape((char.get("name") or {}).get("full") or "Unknown")
    char_url = (
        f"https://t.me/{bot_user}?start=char_{char['id']}"
        if bot_user
        else f"https://anilist.co/character/{char['id']}"
    )
    show = _pick_title(top_media.get("title"), prefer_english=True) if top_media else ""
    show_part = f" — <i>{html.escape(show)}</i>" if show else ""
    favourites = char.get("favourites") or 0
    return f'• <a href="{html.escape(char_url, quote=True)}">{name}</a>{show_part} (❤ {favourites:,})'


async def get_birthday_characters(sfw: bool = False) -> str:
    """Most-favourited characters whose birthday is today on AniList (HTML)."""
    response = await _query_anilist(BIRTHDAY_CHARACTERS_QUERY, {}, auth=False)
    page = (response.get("data") or {}).get("Page")
    error = _extract_error_message(response)
    if error and not isinstance(page, dict):
        return f"Couldn't load today's birthdays: {html.escape(error)}"
    characters = (page or {}).get("characters") or []
    bot_user = _bot_username()
    lines = [line for char in characters if (line := _birthday_line(char, bot_user, sfw))]
    if not lines:
        return "No character birthdays found for today."
    return "🎂 <b>Characters born today</b>\n\n" + "\n".join(lines)
