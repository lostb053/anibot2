"""Scheduled RSS feed poller and broadcaster for LiveChart, Crunchyroll, and MAL."""

import asyncio
import logging
import os
from collections import defaultdict
from io import BytesIO
from traceback import format_exc
from urllib.parse import urlparse

import aiohttp
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from bs4 import BeautifulSoup
from pyrogram.errors import FloodWait, WebpageCurlFailed, WebpageMediaEmpty
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import anibot, get_session
from ..utils.db import get_collection
from ..utils.helper import clog

logger = logging.getLogger(__name__)

failed_pic = "https://telegra.ph/file/09733b49f3a9d5b147d21.png"

LIVECHART_EPISODES_URL = "https://www.livechart.me/feeds/episodes"
CRUNCHYROLL_RSS_URL = "https://cr-news-api-service.prd.crunchyrollsvc.com/v1/en-US/rss"
LIVECHART_HEADLINES_URL = "https://www.livechart.me/feeds/headlines"
MAL_NEWS_RSS_URL = "https://myanimelist.net/rss/news.xml"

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


async def pic_dl(url: str) -> BytesIO | None:
    """Download an image URL into an in-memory BytesIO buffer, or return None on failure."""
    if not url:
        return None
    try:
        session = await get_session()
        async with session.get(url) as response:
            if response.status != 200:
                return None
            bytes_data = await response.read()
        if not bytes_data:
            return None
        stream = BytesIO(bytes_data)
        stream.name = get_filename(url)
        return stream
    except (TimeoutError, aiohttp.ClientError, OSError):
        return None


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


async def _ensure_seed(coll, feed: BeautifulSoup | None, with_guid: bool = True) -> bool:
    """Seed the last-seen marker on first run so historical RSS items are not spammed.

    Each *_TITLE collection holds a single "high-water mark" document: the newest
    item already broadcast, stored as the serialized `<title>` (as `_id`) and
    `<guid>` tags. Feeds list newest first, so processors walk items until they
    reach that mark. Returns True when a mark already existed (safe to process).
    """
    if feed is None:
        return False
    if await coll.find_one() is not None:
        return True
    first_item = feed.find("item")
    if not first_item:
        return False
    seed_doc = {"_id": str(first_item.find("title"))}
    if with_guid:
        seed_doc["guid"] = str(first_item.find("guid"))
    await coll.insert_one(seed_doc)
    return False


async def _update_seed(coll, feed: BeautifulSoup) -> None:
    """Replace the stored high-water mark with the feed's newest item.

    The new mark is inserted before the old one is deleted, so a crash in between
    leaves two marks rather than none. This is not atomic: with two marks,
    `find_one()` may return either one on the next run.
    """
    first_item = feed.find("item")
    if not first_item:
        return
    new_doc = {
        "_id": str(first_item.find("title")),
        "guid": str(first_item.find("guid")),
    }
    existing = await coll.find_one()
    if existing is None:
        await coll.insert_one(new_doc)
    elif existing.get("_id") == new_doc["_id"]:
        await coll.replace_one({"_id": existing["_id"]}, new_doc, upsert=True)
    else:
        await coll.insert_one(new_doc)
        await coll.delete_one({"_id": existing["_id"]})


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
    """Send one feed message to a group with FloodWait/topic retry.

    `topic_ids` comes from `_load_topic_ids()`; a stale topic is dropped from it
    (and from TOPIC_GROUPS) so later messages in the same broadcast skip it.
    Returns True when the chat is dead (it is then pruned from grps_coll).
    """
    thread_id = topic_ids.get(chat_id)
    for attempt in range(2):
        try:
            await anibot.send_message(
                chat_id,
                text,
                reply_markup=markup,
                message_thread_id=thread_id,
            )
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
    try:
        await anibot.send_photo(
            chat_id,
            photo_source,
            caption=caption,
            reply_markup=markup,
            message_thread_id=thread_id,
        )
    except (WebpageMediaEmpty, WebpageCurlFailed):
        await anibot.send_photo(
            chat_id,
            failed_pic,
            caption=caption,
            reply_markup=markup,
            message_thread_id=thread_id,
        )
        await clog("ANIBOT", image_url, link_log_tag)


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
            image_url: str = item["image_url"]
            caption = f"{item['caption']}\n\n{hashtag}"
            button_row = [InlineKeyboardButton("More Info", url=item["info_url"])]
            if item.get("source_url"):
                button_row.append(InlineKeyboardButton("Source", url=item["source_url"]))
            markup = InlineKeyboardMarkup([button_row])

            photo_stream: BytesIO | None = None
            if preload_bytes:
                photo_stream = await pic_dl(image_url)
                await asyncio.sleep(1)

            photo_source: BytesIO | str = (
                photo_stream if photo_stream is not None else (image_url or failed_pic)
            )
            try:
                for chat_id in group_ids:
                    if chat_id in dead_chats:
                        continue
                    thread_id = topic_ids.get(chat_id)
                    for attempt in range(2):
                        try:
                            await _send_photo_with_fallback(
                                chat_id=chat_id,
                                photo_source=photo_source,
                                image_url=image_url,
                                caption=caption,
                                markup=markup,
                                thread_id=thread_id,
                                link_log_tag=link_log_tag,
                            )
                            await asyncio.sleep(1.5)
                            break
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
                            if (
                                thread_id is not None
                                and _is_stale_topic_error(exc)
                                and attempt == 0
                            ):
                                await TOPIC_GROUPS.delete_one({"_id": chat_id, "thread_id": thread_id})
                                thread_id = _forget_stale_topic(topic_ids, chat_id, thread_id)
                                continue
                            if _is_dead_chat_error(exc):
                                await _prune_dead_group(grps_coll, chat_id)
                                dead_chats.add(chat_id)
                            else:
                                await clog(
                                    "ANIBOT",
                                    f"Group: {chat_id}\n\n```{format_exc()}```",
                                    log_tag,
                                )
                            break
            finally:
                if photo_stream is not None:
                    photo_stream.close()

    finally:
        _release_topic_ids(topic_ids)

def _new_episode_entries(episodes_feed: BeautifulSoup, last_seen: dict) -> list[tuple[list[str], str]]:
    """(title split on " #", guid URL) for feed items newer than the last seen one."""
    raw_entries: list[tuple[list[str], str]] = []
    for item in episodes_feed.find_all("item"):
        title_tag = item.find("title")
        guid_tag = item.find("guid")
        if last_seen["_id"] == str(title_tag):
            break
        if title_tag and guid_tag:
            title_parts = title_tag.get_text(strip=True).split(" #")
            guid_url = guid_tag.get_text(strip=True)
            if guid_url:
                raw_entries.append((title_parts, guid_url))
        if last_seen.get("guid") == str(guid_tag):
            break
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
    if not await _ensure_seed(AIRING_TITLE_COLL, episodes_feed):
        return
    last_seen = await AIRING_TITLE_COLL.find_one()
    try:
        outgoing_msgs = _episode_messages(_new_episode_entries(episodes_feed, last_seen))
    except Exception:
        await clog("ANIBOT", f"```{format_exc()}```", "RSS")
        return

    await _broadcast_text_feed(AIRING_GROUPS, outgoing_msgs, "More Info", "AIRING")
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


def _crunchyroll_entry(item, title_tag, link_tag, guid_tag) -> tuple[str, str, str | None] | None:
    """Return (message body, article URL, image URL or None) for one RSS item, or None to skip it."""
    if not (title_tag and (link_tag or guid_tag)):
        return None
    title_text = title_tag.get_text(strip=True)
    info_url = _first_http_url(
        link_tag.get_text(strip=True) if link_tag else "",
        guid_tag.get_text(strip=True) if guid_tag else "",
    )
    if not (title_text and info_url):
        return None
    desc_tag = item.find("description")
    raw_desc = desc_tag.get_text(strip=True) if desc_tag else ""
    clean_desc = (
        BeautifulSoup(raw_desc, "html.parser").get_text(" ", strip=True)
        if raw_desc
        else ""
    )
    if len(clean_desc) > 350:
        clean_desc = clean_desc[:347] + "..."
    body = f"**{title_text}**\n\n{clean_desc}" if clean_desc else f"**{title_text}**"
    return body, info_url, _extract_item_image_url(item)


async def _process_crunchyroll(crunchyroll_feed: BeautifulSoup | None) -> None:
    """Process Crunchyroll News RSS items and broadcast to subscribed CRUNCHY_GROUPS."""
    if not await _ensure_seed(CRUNCHY_TITLE_COLL, crunchyroll_feed):
        return
    last_seen = await CRUNCHY_TITLE_COLL.find_one()
    photo_headlines: list[dict] = []
    text_messages: list[tuple[str, str]] = []

    try:
        for item in crunchyroll_feed.find_all("item"):
            title_tag = item.find("title")
            guid_tag = item.find("guid")
            link_tag = item.find("link")
            if last_seen["_id"] == str(title_tag):
                break
            entry = _crunchyroll_entry(item, title_tag, link_tag, guid_tag)
            if entry:
                body, info_url, image_url = entry
                if image_url:
                    photo_headlines.append(
                        {
                            "image_url": image_url,
                            "caption": body,
                            "info_url": info_url,
                            "source_url": None,
                        }
                    )
                else:
                    text_messages.append((f"{body}\n\n#Crunchyroll", info_url))
            if last_seen.get("guid") == str(guid_tag):
                break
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
        await _broadcast_text_feed(CRUNCHY_GROUPS, text_messages, "More Info", "CRUNCHYROLL")
    if photo_headlines or text_messages:
        await _update_seed(CRUNCHY_TITLE_COLL, crunchyroll_feed)


async def _collect_livechart_headlines(
    lc_headlines_feed: BeautifulSoup | None,
) -> list[dict]:
    """Return unseen LiveChart.me headlines as photo items for `_broadcast_photo_headlines`.

    An item whose guid matches the stored mark was edited after it was sent: it is
    re-sent once with an [UPDATED] prefix, and the walk stops there.
    """
    if not await _ensure_seed(HEADLINES_TITLE_COLL, lc_headlines_feed):
        return []
    last_seen = await HEADLINES_TITLE_COLL.find_one()
    headlines: list[dict] = []
    try:
        for item in lc_headlines_feed.find_all("item"):
            title_tag = item.find("title")
            guid_tag = item.find("guid")
            link_tag = item.find("link")
            enclosure_tag = item.find("enclosure")
            if last_seen["_id"] == str(title_tag):
                break
            is_updated = last_seen.get("guid") == str(guid_tag)
            prefix = "**[UPDATED]** " if is_updated else ""
            if None not in (title_tag, guid_tag, link_tag, enclosure_tag):
                enclosure_url = str(enclosure_tag.get("url") or "").strip()
                info_url = guid_tag.get_text(strip=True)
                source_url = link_tag.get_text(strip=True)
                if enclosure_url and info_url and source_url:
                    headlines.append(
                        {
                            "image_url": enclosure_url,
                            "caption": prefix + title_tag.get_text(strip=True),
                            "info_url": info_url,
                            "source_url": source_url,
                        }
                    )
            if is_updated:
                break
    except Exception:
        await clog("ANIBOT", f"```{format_exc()}```", "RSS")
    return headlines


async def _collect_mal_headlines(
    mal_headlines_feed: BeautifulSoup | None,
) -> list[dict]:
    """Return unseen MyAnimeList news items as photo items for `_broadcast_photo_headlines`."""
    if not await _ensure_seed(MAL_HEADLINES_TITLE_COLL, mal_headlines_feed):
        return []
    last_seen = await MAL_HEADLINES_TITLE_COLL.find_one()
    headlines: list[dict] = []
    try:
        for item in mal_headlines_feed.find_all("item"):
            title_tag = item.find("title")
            guid_tag = item.find("guid")
            desc_tag = item.find("description")
            thumb_tag = item.find("media:thumbnail")
            if last_seen["_id"] == str(title_tag):
                break
            if None not in (title_tag, guid_tag, desc_tag, thumb_tag):
                thumb_url = (
                    str(thumb_tag.get("url") or "").strip()
                    or thumb_tag.get_text(strip=True)
                )
                info_url = guid_tag.get_text(strip=True)
                title_text = title_tag.get_text(strip=True)
                desc_text = desc_tag.get_text(strip=True)
                if thumb_url and info_url:
                    headlines.append(
                        {
                            "image_url": thumb_url,
                            "caption": f"**{title_text}**\n\n{desc_text}",
                            "info_url": info_url,
                            "source_url": None,
                        }
                    )
            if last_seen.get("guid") == str(guid_tag):
                break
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
