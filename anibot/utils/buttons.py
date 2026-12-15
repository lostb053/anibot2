"""Inline keyboards of AniList cards: media info, auth, progress and pagination buttons."""

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .helper import (
    _checked_cb,
    get_weekday_name,
)
from .tg import nav_row, page_nav_row, search_last_page


def _scheduled_buttons(day_idx: int, user: int | str) -> list:
    """Previous/next weekday buttons for the airing schedule (Monday=0 .. Sunday=6)."""
    has_prev, has_next = day_idx > 0, day_idx < 6
    row = nav_row(
        _checked_cb(f"sched_{day_idx - 1}_{user}") if has_prev else None,
        _checked_cb(f"sched_{day_idx + 1}_{user}") if has_next else None,
        prev_label=get_weekday_name(day_idx - 1) if has_prev else "",
        next_label=get_weekday_name(day_idx + 1) if has_next else "",
    )
    return [row] if row else []


def _relation_buttons(result: list | tuple, auth: bool, user: int | str) -> list:
    """Prequel/Sequel buttons from `get_anime`'s result[3] and result[4] media IDs."""

    def related_cb(idx: int) -> str | None:
        if len(result) > idx and result[idx] not in (None, "None"):
            return _checked_cb(f"btn_{result[idx]}_{auth}_{user}")
        return None

    row = nav_row(related_cb(3), related_cb(4), prev_label="Prequel", next_label="Sequel")
    return [row] if row else []


def _pagination_buttons(
    media: str, query_suffix: str, list_page: int, has_next: bool | int, auth: bool, user: int | str
) -> list:
    """«/Prev/Next/» buttons for a paginated search result (`page_` callbacks).

    `has_next` is the parser's `has_next_value`: an int carries AniList's lastPage.
    """
    last_page = search_last_page(has_next)
    row = page_nav_row(
        list_page,
        bool(has_next),
        _checked_cb(f"page_{media}{query_suffix}_{list_page - 1}_{auth}_{user}"),
        _checked_cb(f"page_{media}{query_suffix}_{list_page + 1}_{auth}_{user}"),
        _checked_cb(f"page_{media}{query_suffix}_1_{auth}_{user}"),
        _checked_cb(f"page_{media}{query_suffix}_{last_page}_{auth}_{user}")
        if last_page is not None
        else None,
    )
    return [row] if row else []


def _media_info_rows(
    media: str, result: list | tuple, suffix: str, auth: bool, user: int | str, hide_adult: bool
) -> list:
    """The info rows at the top of a `get_btns` keyboard (Characters, Description, More Info...)."""
    buttons: list = []
    if media == "ANIME" and not hide_adult:
        buttons.append([
            InlineKeyboardButton(
                "Characters",
                callback_data=_checked_cb(
                    f"char_{result[2][0]}_ANI{suffix}_{auth}_1_{user}"
                ),
            ),
            InlineKeyboardButton(
                "Description",
                callback_data=_checked_cb(
                    f"desc_{result[2][0]}_ANI{suffix}_{auth}_{user}"
                ),
            ),
            InlineKeyboardButton(
                "List Series",
                callback_data=_checked_cb(
                    f"ls_{result[2][0]}_ANI{suffix}_{auth}_{user}"
                ),
            ),
        ])
    elif media == "CHARACTER":
        buttons.append([
            InlineKeyboardButton(
                "Description",
                callback_data=_checked_cb(
                    f"desc_{result[2][0]}_CHAR{suffix}_{auth}_{user}"
                ),
            )
        ])
        buttons.append([
            InlineKeyboardButton(
                "List Series",
                callback_data=_checked_cb(
                    f"lsc_{result[2][0]}{suffix}_{auth}_{user}"
                ),
            )
        ])
    elif media == "SCHEDULED":
        buttons.extend(_scheduled_buttons(result[0], user))
    elif media == "MANGA" and not hide_adult:
        buttons.append([InlineKeyboardButton("More Info", url=result[1][2])])
    elif media == "AIRING" and not hide_adult:
        buttons.append([InlineKeyboardButton("More Info", url=result[1][0])])

    return buttons


def _list_suffixes(list_query: str | None, list_page: int | None) -> tuple[str, str]:
    """`_<query key>` and `_<page>` callback suffixes of a paginated search ("" when unset)."""
    query_suffix = f"_{list_query}" if list_query is not None else ""
    page_suffix = f"_{list_page}" if list_page is not None else ""
    return query_suffix, page_suffix


def _shows_auth_row(media: str, auth: bool, hide_adult: bool) -> bool:
    """Favourite/list/progress buttons need a linked account, and are left off hidden 18+ cards."""
    return auth is True and media != "SCHEDULED" and not hide_adult


def _paginated_page(list_query: str | None, list_page: int | None, result) -> int | None:
    """The page number when the result list is paginated, else None."""
    if list_query is not None and list_page is not None and len(result) > 1:
        return int(list_page)
    return None


def get_btns(
    media: str,
    user: int | str,
    result: list | tuple,
    list_query: str | None = None,
    list_page: int | None = None,
    auth: bool = False,
    hide_adult: bool = False,
) -> InlineKeyboardMarkup:
    """Build inline action and pagination keyboard for AniList/schedule cards.

    `result` is the tuple returned by the matching `data_parser` getter, read by
    position:

    - ANIME: `get_anime` -> (banner, caption, meta, prequel_id, sequel_id), or
      `get_anilist` -> (banner, [caption, has_next], meta)
    - MANGA: (banner, [caption, has_next, site_url], meta)
    - AIRING: ([cover, caption], [site_url, has_next], meta)
    - CHARACTER: (image, [caption, has_next], [char_id, is_fav])
    - SCHEDULED: (weekday_index, ...)

    where meta is [media_id, in_list, list_entry_id, is_fav, "True"/"False" adult].
    `list_query`/`list_page` are set for paginated searches and are threaded into
    every callback so a button can rebuild the same page. `hide_adult` is set when
    an 18+ card is being hidden in a filtered group; it then drops the buttons
    that would reveal the content.

    Other keyboards (archive, staff, trace.moe, SauceNAO, browse...)
    have their own builders next to their handlers; they share the row pieces
    in `utils/tg.py` (`nav_row`, `page_nav_row`, `tab_button`) instead of being
    folded into this function.
    """
    query_suffix, page_suffix = _list_suffixes(list_query, list_page)
    buttons = _media_info_rows(media, result, f"{query_suffix}{page_suffix}", auth, user, hide_adult)
    if _shows_auth_row(media, auth, hide_adult):
        buttons.append(
            get_auth_btns(media, user, result[2], list_page=list_page, list_query=list_query)
        )
    buttons.extend(_relation_buttons(result, auth, user))
    page = _paginated_page(list_query, list_page, result)
    if page is not None:
        buttons.extend(
            _pagination_buttons(media, query_suffix, page, result[1][1], auth, user)
        )
    return InlineKeyboardMarkup(buttons)


def _fav_text(is_fav) -> str:
    return "Add to Favs" if is_fav is not True else "Remove from Favs"


def _list_button(media: str, data: list, suffix: str, user: int | str) -> InlineKeyboardButton:
    """Add to List (not in the list yet) or Update in List (opens the status picker)."""
    if data[1] is False:
        return InlineKeyboardButton(
            text="Add to List", callback_data=_checked_cb(f"lsadd_{media}_{data[0]}{suffix}_{user}")
        )
    return InlineKeyboardButton(
        text="Update in List", callback_data=_checked_cb(f"lsupdt_{media}_{data[0]}_{data[2]}{suffix}_{user}")
    )


def _progress_score_buttons(media: str, data: list, user: int | str) -> list[InlineKeyboardButton]:
    """Progress for anime and manga, plus Score once the entry is in the user's list."""
    if media not in ("ANIME", "MANGA"):
        return []
    buttons = [InlineKeyboardButton(text="Progress", callback_data=_checked_cb(f"progmenu_{media}_{data[0]}_{user}"))]
    if data[1] is True:  # AniList only scores entries already in the user's list
        buttons.append(
            InlineKeyboardButton(text="Score", callback_data=_checked_cb(f"scoremenu_{media}_{data[0]}_{user}"))
        )
    return buttons


def get_auth_btns(
    media: str,
    user: int | str,
    data: list,
    list_query: str | None = None,
    list_page: int | None = None,
) -> list:
    """Build authenticated Favourite, List Status, and Progress buttons.

    `data` is the meta list described in `get_btns`: [char_id, is_fav] for
    characters, else [media_id, in_list, list_entry_id, is_fav, adult].
    """
    suffix = "".join(_list_suffixes(list_query, list_page))
    is_fav = data[1] if media == "CHARACTER" else data[3]
    buttons = [
        InlineKeyboardButton(
            text=_fav_text(is_fav),
            callback_data=_checked_cb(f"fav_{media}_{data[0]}{suffix}_{user}"),
        )
    ]
    if media == "CHARACTER":
        return buttons
    buttons.append(_list_button(media, data, suffix, user))
    buttons.extend(_progress_score_buttons(media, data, user))
    return buttons


def get_progress_buttons(
    media: str, media_id: int, current: int, total: int | None, user: int
) -> InlineKeyboardMarkup:
    """Build +/- progress buttons scaled to total episodes/chapters."""
    effective_total = total if (total is not None and total > 0) else None
    steps = [1]
    for step in (10, 100, 1000):
        if effective_total is None or effective_total >= step:
            steps.append(step)

    def _clamp(val: int) -> int:
        val = max(0, val)
        return min(effective_total, val) if effective_total is not None else val

    pos_row = [
        InlineKeyboardButton(
            f"+{step}",
            callback_data=_checked_cb(
                f"prog_{media}_{media_id}_{_clamp(current + step)}_{user}"
            ),
        )
        for step in steps
    ]
    neg_row = [
        InlineKeyboardButton(
            f"-{step}",
            callback_data=_checked_cb(
                f"prog_{media}_{media_id}_{_clamp(current - step)}_{user}"
            ),
        )
        for step in steps
    ]
    action_row = [
        InlineKeyboardButton(
            "Set 0",
            callback_data=_checked_cb(f"prog_{media}_{media_id}_0_{user}"),
        ),
        InlineKeyboardButton(
            "Apply",
            callback_data=_checked_cb(f"progapply_{media}_{media_id}_{current}_{user}"),
        ),
        InlineKeyboardButton(
            "Close",
            callback_data=_checked_cb(f"progclose_{user}"),
        ),
    ]
    return InlineKeyboardMarkup([pos_row, neg_row, action_row])
