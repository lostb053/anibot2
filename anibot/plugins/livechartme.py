"""Scheduled RSS feed poller and broadcaster for LiveChart, Crunchyroll, and MAL."""

import asyncio
import logging
import os
from collections import defaultdict
from functools import partial
from io import BytesIO
from traceback import format_exc
from urllib.parse import urlparse

import aiohttp
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from bs4 import BeautifulSoup
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import anibot, get_session
from ..utils.db import get_collection
from ..utils.helper import clog
from ..utils.tg import failed_pic, is_http_url, send_photo_or_fallback

logger = logging.getLogger(__name__)

LIVECHART_EPISODES_URL = "https://www.livechart.me/feeds/episodes"
CRUNCHYROLL_RSS_URL = "https://cr-news-api-service.prd.crunchyrollsvc.com/v1/en-US/rss"
LIVECHART_HEADLINES_URL = "https://www.livechart.me/feeds/headlines"
MAL_NEWS_RSS_URL = "https://myanimelist.net/rss/news.xml"
MORE_INFO = "More Info"

AIRING_TITLE_COLL = get_collection("AIRING_TITLE")
CRUNCHY_TITLE_COLL = get_collection("CRUNCHY_TITLE")
HEADLINES_TITLE_COLL = get_collection("HEADLINES_TITLE")
MAL_HEADLINES_TITLE_COLL = get_collection("MAL_HEADLINES_TITLE")

AIRING_GROUPS = get_collection("AIRING_GROUPS")
CRUNCHY_GROUPS = get_collection("CRUNCHY_GROUPS")
HEADLINES_GROUPS = get_collection("HEADLINES_GROUPS")
MAL_HEADLINES_GROUPS = get_collection("MAL_HEADLINES_GROUPS")
TOPIC_GROUPS = get_collection("TOPIC_GROUPS")

_DEAD_CHAT_ERRORS = {
    "ChatWriteForbidden",
    "ChannelPrivate",
    "ChannelInvalid",
    "PeerIdInvalid",
    "ChatIdInvalid",
    "UserIsBlocked",
    "ChatAdminRequired",
}

_STALE_TOPIC_ERRORS = {
    "TopicDeleted",
    "TopicClosed",
    "TopicIdInvalid",
    "MessageThreadInvalid",
}


def get_filename(url: str) -> str:
    """Derive a Telegram-compatible filename from a media URL."""
    name = os.path.basename(urlparse(url).path.rstrip("/")).lower() or "headline.jpg"
    if name.endswith((".webp", ".heic")):
        name = f"{name}.jpg"
    elif name.endswith(".webm"):
        name = f"{name}.mp4"
    return name


# Telegram rejects photos over 10 MB, so a bigger download is wasted.
_PIC_DL_MAX_BYTES = 10 * 1024 * 1024


async def _read_capped(response) -> bytes | None:
    """The response body, or None when the status isn't 200 or the body is over the photo limit."""
    if response.status != 200:
        return None
    if (response.content_length or 0) > _PIC_DL_MAX_BYTES:
        return None
    buffer = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        buffer += chunk
        if len(buffer) > _PIC_DL_MAX_BYTES:
            return None
    return bytes(buffer)


async def pic_dl(url: str) -> BytesIO | None:
    """Download an image URL into an in-memory BytesIO buffer, or return None on failure."""
    if not is_http_url(url):
        return None
    try:
        session = await get_session()
        async with session.get(url) as response:
            bytes_data = await _read_capped(response)
    except (aiohttp.ClientError, OSError):  # OSError covers TimeoutError
        return None
    if not bytes_data:
        return None
    stream = BytesIO(bytes_data)
    stream.name = get_filename(url)
    return stream


async def _fetch_feed(url: str) -> BeautifulSoup | None:
    """Fetch and parse an XML RSS feed, returning None if unreachable or empty."""
    try:
        session = await get_session()
        async with session.get(url) as resp:
            if resp.status != 200:
                return None
            xml_text = await resp.text()
        parsed = BeautifulSoup(xml_text, features="xml")
        return parsed if parsed.find("item") else None
    except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
        logger.debug("Feed fetch failed for %s: %s", url, exc)
        return None


# Topic maps of broadcasts still running, so /settopic can update them mid-broadcast.
# A value of None records "cleared during this broadcast" (send to General).
_ACTIVE_TOPIC_MAPS: list[dict[int, int | None]] = []


async def _load_topic_ids() -> dict[int, int | None]:
    """Map chat_id -> bound forum topic thread_id for every chat that set one.

    Loaded once per broadcast so sending to N groups costs one query, not N.
    The map is registered before the scan, and the scan never overwrites an
    entry, so a /settopic change made while it runs wins over the stale value.
    The caller must pass the map to `_release_topic_ids` when the broadcast ends.
    """
    topic_ids: dict[int, int | None] = {}
    _ACTIVE_TOPIC_MAPS.append(topic_ids)
    try:
        async for doc in TOPIC_GROUPS.find({}, {"thread_id": 1}):
            if doc.get("thread_id") is not None:
                topic_ids.setdefault(doc["_id"], doc["thread_id"])
    except BaseException:
        _release_topic_ids(topic_ids)
        raise
    return topic_ids


def _forget_stale_topic(topic_ids: dict[int, int | None], chat_id: int, failed_thread: int) -> int | None:
    """Drop a dead topic from the map unless /settopic already replaced it.

    Returns the thread to retry with: the replacement, or None for General.
    """
    if topic_ids.get(chat_id) == failed_thread:
        topic_ids[chat_id] = None
    return topic_ids.get(chat_id)


def _release_topic_ids(topic_ids: dict[int, int | None]) -> None:
    """Stop tracking a finished broadcast's topic map."""
    for index, active in enumerate(_ACTIVE_TOPIC_MAPS):
        if active is topic_ids:
            del _ACTIVE_TOPIC_MAPS[index]
            return


def note_topic_change(chat_id: int, thread_id: int | None) -> None:
    """Apply a /settopic change to broadcasts already running (None means cleared)."""
    for topic_ids in _ACTIVE_TOPIC_MAPS:
        topic_ids[chat_id] = thread_id


async def _last_seen_mark(coll, feed: BeautifulSoup | None) -> dict | None:
    """Seed the last-seen marker on first run so historical RSS items are not spammed.

    Each *_TITLE collection holds a single "high-water mark" document: the newest
    item already broadcast, stored as the serialized `<title>` (as `_id`) and
    `<guid>` tags. Feeds list newest first, so processors walk items until they
    reach that mark. Returns the mark when one already existed (safe to process),
    else None.
    """
    if feed is None:
        return None
    existing = await coll.find_one()
    if existing is not None:
        return existing
    first_item = feed.find("item")
    if not first_item:
        return None
    seed_doc = {
        "_id": str(first_item.find("title")),
        "guid": str(first_item.find("guid")),
    }
    await coll.insert_one(seed_doc)
    return None


async def _update_seed(coll, feed: BeautifulSoup) -> None:
    """Replace the stored high-water mark with the feed's newest item.

    The new mark is upserted before the other marks are deleted, so a crash in
    between leaves two marks rather than none, and the next run still converges
    on one: upserting a mark that already exists can't raise DuplicateKeyError.
    """
    first_item = feed.find("item")
    if not first_item:
        return
    new_doc = {
        "_id": str(first_item.find("title")),
        "guid": str(first_item.find("guid")),
    }
    await coll.replace_one({"_id": new_doc["_id"]}, new_doc, upsert=True)
    await coll.delete_many({"_id": {"$ne": new_doc["_id"]}})


def _is_dead_chat_error(exc: Exception) -> bool:
    """Return True if exception indicates the bot was removed/blocked from the target chat."""
    return type(exc).__name__ in _DEAD_CHAT_ERRORS


def _is_stale_topic_error(exc: Exception) -> bool:
    """Return True if exception indicates a deleted/closed forum topic thread."""
    err_name = type(exc).__name__
    return err_name in _STALE_TOPIC_ERRORS or "TOPIC_" in str(exc).upper()


async def _prune_dead_group(grps_coll, chat_id: int) -> None:
    """Remove unreachable groups so dead chats stop failing every 5 minutes."""
    await grps_coll.delete_one({"_id": chat_id})
    await TOPIC_GROUPS.delete_one({"_id": chat_id})


async def _send_text_to_group(
    grps_coll,
    chat_id: int,
    text: str,
    markup: InlineKeyboardMarkup,
    log_tag: str,
    topic_ids: dict[int, int | None],
) -> bool:
    """Send one feed message to a group; see `_send_with_topic_retry`."""

    async def send(chat_id: int, thread_id: int | None) -> None:
        await anibot.send_message(chat_id, text, reply_markup=markup, message_thread_id=thread_id)

    return await _send_with_topic_retry(send, grps_coll, chat_id, log_tag, topic_ids)


async def _send_with_topic_retry(
    send, grps_coll, chat_id: int, log_tag: str, topic_ids: dict[int, int | None]
) -> bool:
    """`await send(chat_id=..., thread_id=...)` with FloodWait/topic retry.

    `topic_ids` comes from `_load_topic_ids()`; a stale topic is dropped from it
    (and from TOPIC_GROUPS) so later messages in the same broadcast skip it.
    Returns True when the chat is dead (it is then pruned from grps_coll).
    """
    thread_id = topic_ids.get(chat_id)
    for attempt in range(2):
        try:
            await send(chat_id=chat_id, thread_id=thread_id)
            await asyncio.sleep(1.5)
            return False
        except FloodWait as flood_err:
            wait_secs = getattr(flood_err, "value", 5) + 1
            await asyncio.sleep(wait_secs)
            if attempt == 1:
                await clog(
                    "ANIBOT",
                    f"Group: {chat_id} FloodWait exceeded\n\n```{format_exc()}```",
                    log_tag,
                )
        except Exception as exc:
            if thread_id is not None and _is_stale_topic_error(exc) and attempt == 0:
                # Match the thread too: the group may have re-bound /settopic since
                # topic_ids was loaded, and that newer binding must survive.
                await TOPIC_GROUPS.delete_one({"_id": chat_id, "thread_id": thread_id})
                thread_id = _forget_stale_topic(topic_ids, chat_id, thread_id)
                continue
            if _is_dead_chat_error(exc):
                await _prune_dead_group(grps_coll, chat_id)
                return True
            await clog(
                "ANIBOT",
                f"Group: {chat_id}\n\n```{format_exc()}```",
                log_tag,
            )
            return False
    return False


async def _broadcast_text_feed(
    grps_coll, messages: list[tuple[str, str]], btn_label: str, log_tag: str
) -> None:
    """Broadcast (text, url) notifications to subscribed groups with FloodWait retry."""
    if not messages:
        return
    group_ids = [doc["_id"] async for doc in grps_coll.find({}, {"_id": 1})]
    topic_ids = await _load_topic_ids()
    try:
        for chat_id in group_ids:
            for text, link_url in messages:
                markup = InlineKeyboardMarkup(
                    [[InlineKeyboardButton(btn_label, url=link_url)]]
                )
                if await _send_text_to_group(grps_coll, chat_id, text, markup, log_tag, topic_ids):
                    break
    finally:
        _release_topic_ids(topic_ids)


async def _send_photo_with_fallback(
    chat_id: int,
    photo_source: BytesIO | str,
    image_url: str,
    caption: str,
    markup: InlineKeyboardMarkup,
    thread_id: int | None,
    link_log_tag: str,
) -> None:
    """Send a photo (rewinding BytesIO per recipient) with fallback to failed_pic."""
    if isinstance(photo_source, BytesIO):
        photo_source.seek(0)
    used_fallback = await send_photo_or_fallback(
        anibot,
        chat_id,
        photo_source,
        caption=caption,
        reply_markup=markup,
        message_thread_id=thread_id,
    )
    if used_fallback:
        await clog("ANIBOT", image_url, link_log_tag)


def _fit_caption(caption: str, suffix: str, limit: int = 1024) -> str:
    """`caption + suffix`, cutting the caption's end so the whole fits a photo caption."""
    room = limit - len(suffix)
    if len(caption) > room:
        caption = caption[: max(0, room - 3)].rstrip() + "..."
    return caption + suffix


def _headline_markup(item: dict) -> InlineKeyboardMarkup:
    """More Info button, plus Source when the item has one."""
    button_row = [InlineKeyboardButton(MORE_INFO, url=item["info_url"])]
    if item.get("source_url"):
        button_row.append(InlineKeyboardButton("Source", url=item["source_url"]))
    return InlineKeyboardMarkup([button_row])


async def _photo_sender(item: dict, hashtag: str, link_log_tag: str, preload_bytes: bool):
    """(send callable for `_send_with_topic_retry`, downloaded photo or None) for one headline."""
    # RSS URLs come from outside: anything but http(s) could name a local file.
    image_url: str = item["image_url"] if is_http_url(item["image_url"]) else ""
    photo_stream: BytesIO | None = None
    if preload_bytes:
        photo_stream = await pic_dl(image_url)
        await asyncio.sleep(1)
    send = partial(
        _send_photo_with_fallback,
        photo_source=photo_stream if photo_stream is not None else (image_url or failed_pic),
        image_url=image_url,
        caption=_fit_caption(item["caption"], f"\n\n{hashtag}"),
        markup=_headline_markup(item),
        link_log_tag=link_log_tag,
    )
    return send, photo_stream


async def _send_to_live_groups(
    send, grps_coll, group_ids: list[int], dead_chats: set[int], log_tag: str, topic_ids: dict[int, int | None]
) -> None:
    """Send one item to every group not yet found dead, recording the chats that turn out dead."""
    for chat_id in group_ids:
        if chat_id in dead_chats:
            continue
        if await _send_with_topic_retry(send, grps_coll, chat_id, log_tag, topic_ids):
            dead_chats.add(chat_id)


async def _broadcast_photo_headlines(
    grps_coll,
    headlines: list[dict],
    hashtag: str,
    log_tag: str,
    link_log_tag: str,
    preload_bytes: bool = False,
) -> None:
    """Broadcast photo headline items to subscribed groups with cleanup and FloodWait handling."""
    if not headlines or await grps_coll.find_one() is None:
        return
    group_ids = [doc["_id"] async for doc in grps_coll.find({}, {"_id": 1})]
    topic_ids = await _load_topic_ids()
    dead_chats: set[int] = set()

    try:
        for item in headlines:
            send, photo_stream = await _photo_sender(item, hashtag, link_log_tag, preload_bytes)
            try:
                await _send_to_live_groups(send, grps_coll, group_ids, dead_chats, log_tag, topic_ids)
            finally:
                if photo_stream is not None:
                    photo_stream.close()

    finally:
        _release_topic_ids(topic_ids)


def _unseen_items(feed: BeautifulSoup, last_seen: dict):
    """Yield (item, is_marked) for feed items newer than the stored high-water mark.

    The walk stops before the item whose `<title>` matches the mark, and right after
    the item whose `<guid>` matches it (`is_marked` is True for that one).
    """
    for item in feed.find_all("item"):
        if last_seen["_id"] == str(item.find("title")):
            return
        is_marked = last_seen.get("guid") == str(item.find("guid"))
        yield item, is_marked
        if is_marked:
            return


def _photo_item(image_url: str, caption: str, info_url: str, source_url: str | None = None) -> dict:
    """One item for `_broadcast_photo_headlines`."""
    return {"image_url": image_url, "caption": caption, "info_url": info_url, "source_url": source_url}

def _new_episode_entries(episodes_feed: BeautifulSoup, last_seen: dict) -> list[tuple[list[str], str]]:
    """(title split on " #", guid URL) for feed items newer than the last seen one."""
    raw_entries: list[tuple[list[str], str]] = []
    for item, _ in _unseen_items(episodes_feed, last_seen):
        title_tag = item.find("title")
        guid_tag = item.find("guid")
        if title_tag and guid_tag:
            title_parts = title_tag.get_text(strip=True).split(" #")
            guid_url = guid_tag.get_text(strip=True)
            if guid_url:
                raw_entries.append((title_parts, guid_url))
    return raw_entries


def _episode_range_text(anime_title: str, ep_entries: list[tuple[str, str]]) -> str:
    """One line for a show: a single episode, or the low-high range when several aired."""
    if len(ep_entries) == 1:
        return f"\nEpisode {ep_entries[0][0]} of {anime_title} just aired"
    bounds = [ep_entries[-1][0], ep_entries[0][0]]
    try:
        low_ep, high_ep = min(bounds, key=float), max(bounds, key=float)
    except ValueError:  # non-numeric episode labels fall back to string order
        low_ep, high_ep = min(bounds), max(bounds)
    return f"\nEpisode {low_ep} - {high_ep} of {anime_title} just aired"


def _episode_messages(raw_entries: list[tuple[list[str], str]]) -> list[tuple[str, str]]:
    """Group new episodes by show so a batch release becomes one message per show."""
    grouped_episodes: dict[str, list[tuple[str, str]]] = defaultdict(list)
    outgoing_msgs: list[tuple[str, str]] = []
    for title_parts, guid_url in raw_entries:
        if len(title_parts) == 2:
            grouped_episodes[title_parts[0]].append((title_parts[1], guid_url))
        else:
            outgoing_msgs.append((f"{title_parts[0]} just aired", guid_url))
    for anime_title, ep_entries in grouped_episodes.items():
        outgoing_msgs.append((_episode_range_text(anime_title, ep_entries), ep_entries[0][1]))
    return outgoing_msgs


async def _process_livechart_episodes(episodes_feed: BeautifulSoup | None) -> None:
    """Broadcast LiveChart.me episodes aired since the last run to AIRING_GROUPS."""
    last_seen = await _last_seen_mark(AIRING_TITLE_COLL, episodes_feed)
    if last_seen is None or episodes_feed is None:
        return
    try:
        outgoing_msgs = _episode_messages(_new_episode_entries(episodes_feed, last_seen))
    except Exception:
        await clog("ANIBOT", f"```{format_exc()}```", "RSS")
        return

    await _broadcast_text_feed(AIRING_GROUPS, outgoing_msgs, MORE_INFO, "AIRING")
    if outgoing_msgs:
        await _update_seed(AIRING_TITLE_COLL, episodes_feed)


def _extract_item_image_url(item) -> str:
    """Extract an HTTP(S) thumbnail/enclosure URL from an RSS item if present."""
    for tag_name in ("media:thumbnail", "media:content", "enclosure"):
        tag = item.find(tag_name)
        if not tag:
            continue
        media_type = str(tag.get("type") or "").lower()
        if tag_name == "enclosure" and media_type and not media_type.startswith("image/"):
            continue
        candidate = str(tag.get("url") or "").strip() or tag.get_text(strip=True)
        if candidate.startswith(("http://", "https://")):
            return candidate
    return ""


def _first_http_url(*candidates: str) -> str:
    """Return the first candidate that is an http(s) URL, else ""."""
    for candidate in candidates:
        if candidate.startswith(("http://", "https://")):
            return candidate
    return ""


def _tag_text(tag) -> str:
    """A tag's stripped text, or "" when the tag is missing."""
    return tag.get_text(strip=True) if tag else ""


def _plain_description(item, max_len: int | None = None) -> str:
    """An item's `<description>` as plain text (it can carry escaped HTML), cut to `max_len`."""
    raw_desc = _tag_text(item.find("description"))
    clean_desc = BeautifulSoup(raw_desc, "html.parser").get_text(" ", strip=True) if raw_desc else ""
    if max_len is not None and len(clean_desc) > max_len:
        clean_desc = clean_desc[: max_len - 3] + "..."
    return clean_desc


def _crunchyroll_entry(item, title_tag, link_tag, guid_tag) -> tuple[str, str, str | None] | None:
    """Return (message body, article URL, image URL or None) for one RSS item, or None to skip it."""
    if not (title_tag and (link_tag or guid_tag)):
        return None
    title_text = title_tag.get_text(strip=True)
    info_url = _first_http_url(_tag_text(link_tag), _tag_text(guid_tag))
    if not (title_text and info_url):
        return None
    clean_desc = _plain_description(item, 350)
    body = f"**{title_text}**\n\n{clean_desc}" if clean_desc else f"**{title_text}**"
    return body, info_url, _extract_item_image_url(item)


def _crunchyroll_messages(
    crunchyroll_feed: BeautifulSoup, last_seen: dict
) -> tuple[list[dict], list[tuple[str, str]]]:
    """Split unseen Crunchyroll items into photo headlines and (text, url) messages."""
    photo_headlines: list[dict] = []
    text_messages: list[tuple[str, str]] = []
    for item, _ in _unseen_items(crunchyroll_feed, last_seen):
        entry = _crunchyroll_entry(item, item.find("title"), item.find("link"), item.find("guid"))
        if not entry:
            continue
        body, info_url, image_url = entry
        if image_url:
            photo_headlines.append(_photo_item(image_url, body, info_url))
        else:
            text_messages.append((f"{body}\n\n#Crunchyroll", info_url))
    return photo_headlines, text_messages


async def _process_crunchyroll(crunchyroll_feed: BeautifulSoup | None) -> None:
    """Process Crunchyroll News RSS items and broadcast to subscribed CRUNCHY_GROUPS."""
    last_seen = await _last_seen_mark(CRUNCHY_TITLE_COLL, crunchyroll_feed)
    if last_seen is None or crunchyroll_feed is None:
        return
    try:
        photo_headlines, text_messages = _crunchyroll_messages(crunchyroll_feed, last_seen)
    except Exception:
        await clog("ANIBOT", f"```{format_exc()}```", "RSS")
        return

    if photo_headlines:
        await _broadcast_photo_headlines(
            grps_coll=CRUNCHY_GROUPS,
            headlines=photo_headlines,
            hashtag="#Crunchyroll",
            log_tag="CRUNCHYROLL",
            link_log_tag="CRUNCHYROLL LINK",
            preload_bytes=False,
        )
    if text_messages:
        await _broadcast_text_feed(CRUNCHY_GROUPS, text_messages, MORE_INFO, "CRUNCHYROLL")
    if photo_headlines or text_messages:
        await _update_seed(CRUNCHY_TITLE_COLL, crunchyroll_feed)


def _livechart_headline(item, is_updated: bool) -> dict | None:
    """Photo item for one LiveChart.me headline, or None when a needed tag or URL is missing."""
    tags = [item.find(name) for name in ("title", "guid", "link", "enclosure")]
    if None in tags:
        return None
    title_tag, guid_tag, link_tag, enclosure_tag = tags
    enclosure_url = str(enclosure_tag.get("url") or "").strip()
    info_url = guid_tag.get_text(strip=True)
    source_url = link_tag.get_text(strip=True)
    if not (enclosure_url and info_url and source_url):
        return None
    prefix = "**[UPDATED]** " if is_updated else ""
    return _photo_item(enclosure_url, prefix + title_tag.get_text(strip=True), info_url, source_url)


async def _collect_livechart_headlines(
    lc_headlines_feed: BeautifulSoup | None,
) -> list[dict]:
    """Return unseen LiveChart.me headlines as photo items for `_broadcast_photo_headlines`.

    An item whose guid matches the stored mark was edited after it was sent: it is
    re-sent once with an [UPDATED] prefix, and the walk stops there.
    """
    last_seen = await _last_seen_mark(HEADLINES_TITLE_COLL, lc_headlines_feed)
    if last_seen is None or lc_headlines_feed is None:
        return []
    headlines: list[dict] = []
    try:
        for item, is_updated in _unseen_items(lc_headlines_feed, last_seen):
            headline = _livechart_headline(item, is_updated)
            if headline:
                headlines.append(headline)
    except Exception:
        await clog("ANIBOT", f"```{format_exc()}```", "RSS")
    return headlines


def _mal_headline(item) -> dict | None:
    """Photo item for one MyAnimeList news item, or None when a needed tag or URL is missing."""
    tags = [item.find(name) for name in ("title", "guid", "description", "media:thumbnail")]
    if None in tags:
        return None
    title_tag, guid_tag, _, thumb_tag = tags
    thumb_url = str(thumb_tag.get("url") or "").strip() or thumb_tag.get_text(strip=True)
    info_url = guid_tag.get_text(strip=True)
    if not (thumb_url and info_url):
        return None
    # Descriptions can carry escaped HTML: keep the text only, as for Crunchyroll.
    caption = f"**{title_tag.get_text(strip=True)}**\n\n{_plain_description(item)}"
    return _photo_item(thumb_url, caption, info_url)


async def _collect_mal_headlines(
    mal_headlines_feed: BeautifulSoup | None,
) -> list[dict]:
    """Return unseen MyAnimeList news items as photo items for `_broadcast_photo_headlines`."""
    last_seen = await _last_seen_mark(MAL_HEADLINES_TITLE_COLL, mal_headlines_feed)
    if last_seen is None or mal_headlines_feed is None:
        return []
    headlines: list[dict] = []
    try:
        for item, _ in _unseen_items(mal_headlines_feed, last_seen):
            headline = _mal_headline(item)
            if headline:
                headlines.append(headline)
    except Exception:
        await clog("ANIBOT", f"```{format_exc()}```", "RSS")
    return headlines


async def livechart_parser() -> None:
    """Fetch all configured RSS feeds concurrently and broadcast unseen items."""
    logger.info("Polling anime RSS feeds...")
    (
        episodes_feed,
        crunchyroll_feed,
        lc_headlines_feed,
        mal_headlines_feed,
    ) = await asyncio.gather(
        _fetch_feed(LIVECHART_EPISODES_URL),
        _fetch_feed(CRUNCHYROLL_RSS_URL),
        _fetch_feed(LIVECHART_HEADLINES_URL),
        _fetch_feed(MAL_NEWS_RSS_URL),
    )

    await _run_isolated("LiveChart episodes", _process_livechart_episodes(episodes_feed))
    await _run_isolated("Crunchyroll", _process_crunchyroll(crunchyroll_feed))
    await _run_isolated("LiveChart headlines", _broadcast_livechart_headlines(lc_headlines_feed))
    await _run_isolated("MAL headlines", _broadcast_mal_headlines(mal_headlines_feed))


async def _run_isolated(feed_name: str, coro) -> None:
    """Await one feed processor, logging failures so other feeds still run this cycle."""
    try:
        await coro
    except Exception:
        logger.exception("RSS processing failed for %s", feed_name)


async def _broadcast_livechart_headlines(lc_headlines_feed: BeautifulSoup | None) -> None:
    """Collect unseen LiveChart.me headlines, broadcast them, and advance the seed."""
    lc_headlines = await _collect_livechart_headlines(lc_headlines_feed)
    if lc_headlines:
        logger.info("Broadcasting %d LiveChart.me headline(s)...", len(lc_headlines))
        await _broadcast_photo_headlines(
            grps_coll=HEADLINES_GROUPS,
            headlines=lc_headlines,
            hashtag="#LiveChart",
            log_tag="HEADLINES",
            link_log_tag="HEADLINES LINK",
            preload_bytes=True,
        )
        if lc_headlines_feed is not None:
            await _update_seed(HEADLINES_TITLE_COLL, lc_headlines_feed)


async def _broadcast_mal_headlines(mal_headlines_feed: BeautifulSoup | None) -> None:
    """Collect unseen MyAnimeList news, broadcast them, and advance the seed."""
    mal_headlines = await _collect_mal_headlines(mal_headlines_feed)
    if mal_headlines:
        logger.info("Broadcasting %d MyAnimeList.net headline(s)...", len(mal_headlines))
        await _broadcast_photo_headlines(
            grps_coll=MAL_HEADLINES_GROUPS,
            headlines=mal_headlines,
            hashtag="#MyAnimeList",
            log_tag="HEADLINES",
            link_log_tag="LINK",
            preload_bytes=False,
        )
        if mal_headlines_feed is not None:
            await _update_seed(MAL_HEADLINES_TITLE_COLL, mal_headlines_feed)


scheduler = AsyncIOScheduler()
scheduler.add_job(
    livechart_parser,
    "interval",
    minutes=5,
    max_instances=1,
    coalesce=True,
    misfire_grace_time=120,
)


def start_livechart_scheduler() -> None:
    """Start the 5-minute RSS polling job (no-op if already running)."""
    if not scheduler.running:
        scheduler.start()


def stop_livechart_scheduler() -> None:
    """Stop the RSS polling job without waiting for a running poll to finish."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
