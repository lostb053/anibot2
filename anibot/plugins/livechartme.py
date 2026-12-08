"""Scheduled RSS feed poller and broadcaster for LiveChart, Crunchyroll, SubsPlease, and MAL."""

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO
import logging
import os
import re
from traceback import format_exc
from urllib.parse import quote, urlparse

import aiohttp
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from bs4 import BeautifulSoup
from pyrogram.errors import FloodWait, MessageNotModified, RPCError, WebpageCurlFailed, WebpageMediaEmpty
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import anibot, get_session
from ..utils.db import get_collection
from ..utils.helper import clog

logger = logging.getLogger(__name__)

failed_pic = "https://telegra.ph/file/09733b49f3a9d5b147d21.png"

LIVECHART_EPISODES_URL = "https://www.livechart.me/feeds/episodes"
CRUNCHYROLL_RSS_URL = "https://cr-news-api-service.prd.crunchyrollsvc.com/v1/en-US/rss"
SUBSPLEASE_RSS_URL = "https://subsplease.org/rss/?t"
LIVECHART_HEADLINES_URL = "https://www.livechart.me/feeds/headlines"
MAL_NEWS_RSS_URL = "https://myanimelist.net/rss/news.xml"

AIRING_TITLE_COLL = get_collection("AIRING_TITLE")
CRUNCHY_TITLE_COLL = get_collection("CRUNCHY_TITLE")
# Recent SubsPlease releases: quality links, publish time, and the message sent to each group.
SUBSPLEASE_RELEASES_COLL = get_collection("SUBSPLEASE_RELEASES")
HEADLINES_TITLE_COLL = get_collection("HEADLINES_TITLE")
MAL_HEADLINES_TITLE_COLL = get_collection("MAL_HEADLINES_TITLE")

AIRING_GROUPS = get_collection("AIRING_GROUPS")
CRUNCHY_GROUPS = get_collection("CRUNCHY_GROUPS")
SUBSPLEASE_GROUPS = get_collection("SUBSPLEASE_GROUPS")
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
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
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
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        logger.debug("Feed fetch failed for %s: %s", url, exc)
        return None


async def _get_topic_id(chat_id: int) -> int | None:
    """Return the bound forum topic thread_id for chat_id, or None."""
    doc = await TOPIC_GROUPS.find_one({"_id": chat_id})
    return doc.get("thread_id") if doc else None


async def _ensure_seed(coll, feed: BeautifulSoup | None, with_guid: bool = True) -> bool:
    """Seed the last-seen marker on first run so historical RSS items are not spammed."""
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
    """Record the newest RSS item as the high-water mark atomically."""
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
    grps_coll, chat_id: int, text: str, markup: InlineKeyboardMarkup, log_tag: str
) -> tuple[object | None, bool]:
    """Send one feed message to a group with FloodWait/topic retry.

    Returns (sent_message_or_None, chat_is_dead). Dead chats are pruned from grps_coll.
    """
    thread_id = await _get_topic_id(chat_id)
    for attempt in range(2):
        try:
            sent = await anibot.send_message(
                chat_id,
                text,
                reply_markup=markup,
                message_thread_id=thread_id,
            )
            await asyncio.sleep(1.5)
            return sent, False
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
                await TOPIC_GROUPS.delete_one({"_id": chat_id})
                thread_id = None
                continue
            if _is_dead_chat_error(exc):
                await _prune_dead_group(grps_coll, chat_id)
                return None, True
            await clog(
                "ANIBOT",
                f"Group: {chat_id}\n\n```{format_exc()}```",
                log_tag,
            )
            return None, False
    return None, False


async def _broadcast_text_feed(
    grps_coll, messages: list[tuple[str, str]], btn_label: str, log_tag: str
) -> dict[int, list[int]]:
    """Broadcast (text, url) notifications to subscribed groups with FloodWait retry.

    Returns {chat_id: [message_id per sent message, in order]} for later edits.
    """
    sent_ids: dict[int, list[int]] = {}
    if not messages:
        return sent_ids
    group_ids = [doc["_id"] async for doc in grps_coll.find()]
    for chat_id in group_ids:
        for text, link_url in messages:
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton(btn_label, url=link_url)]]
            )
            sent, chat_dead = await _send_text_to_group(
                grps_coll, chat_id, text, markup, log_tag
            )
            if chat_dead:
                break
            if sent is not None:
                sent_ids.setdefault(chat_id, []).append(sent.id)
    return sent_ids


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
    group_ids = [doc["_id"] async for doc in grps_coll.find()]
    dead_chats: set[int] = set()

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
                thread_id = await _get_topic_id(chat_id)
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
                            await TOPIC_GROUPS.delete_one({"_id": chat_id})
                            thread_id = None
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


async def _process_livechart_episodes(episodes_feed: BeautifulSoup | None) -> None:
    if not await _ensure_seed(AIRING_TITLE_COLL, episodes_feed):
        return
    last_seen = await AIRING_TITLE_COLL.find_one()
    raw_entries: list[tuple[list[str], str]] = []
    grouped_episodes: dict[str, list[tuple[str, str]]] = defaultdict(list)
    outgoing_msgs: list[tuple[str, str]] = []

    try:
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

        for title_parts, guid_url in raw_entries:
            if len(title_parts) == 2:
                grouped_episodes[title_parts[0]].append((title_parts[1], guid_url))
            else:
                outgoing_msgs.append((f"{title_parts[0]} just aired", guid_url))

        for anime_title, ep_entries in grouped_episodes.items():
            if len(ep_entries) > 1:
                bounds = [ep_entries[-1][0], ep_entries[0][0]]
                try:
                    low_ep, high_ep = min(bounds, key=float), max(bounds, key=float)
                except ValueError:
                    low_ep, high_ep = min(bounds), max(bounds)
                msg_text = f"\nEpisode {low_ep} - {high_ep} of {anime_title} just aired"
            else:
                msg_text = f"\nEpisode {ep_entries[0][0]} of {anime_title} just aired"
            outgoing_msgs.append((msg_text, ep_entries[0][1]))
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
            desc_tag = item.find("description")
            if last_seen["_id"] == str(title_tag):
                break
            if title_tag and (link_tag or guid_tag):
                title_text = title_tag.get_text(strip=True)
                link_candidate = link_tag.get_text(strip=True) if link_tag else ""
                guid_candidate = guid_tag.get_text(strip=True) if guid_tag else ""
                info_url = (
                    link_candidate
                    if link_candidate.startswith(("http://", "https://"))
                    else guid_candidate
                    if guid_candidate.startswith(("http://", "https://"))
                    else ""
                )
                if title_text and info_url:
                    raw_desc = desc_tag.get_text(strip=True) if desc_tag else ""
                    clean_desc = (
                        BeautifulSoup(raw_desc, "html.parser").get_text(" ", strip=True)
                        if raw_desc
                        else ""
                    )
                    if len(clean_desc) > 350:
                        clean_desc = clean_desc[:347] + "..."
                    body = f"**{title_text}**\n\n{clean_desc}" if clean_desc else f"**{title_text}**"
                    image_url = _extract_item_image_url(item)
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


# How many recent SubsPlease releases keep their state (links + sent message IDs).
# SubsPlease often drops several shows within minutes, so this is kept above a handful.
_SUBSPLEASE_TRACKED_RELEASES = 10
# Post a release that still lacks some qualities after this long; edit it as they arrive.
_SUBSPLEASE_PARTIAL_GRACE = timedelta(minutes=30)
_SUBSPLEASE_QUALITIES = 3


def _split_subsplease_title(raw_title: str) -> tuple[str, str] | None:
    """Split "[SubsPlease] Show - 01 (1080p) [HASH].mkv" into ("Show - 01", "1080p").

    Plain string splitting (instead of a backtracking regex) keeps this linear-time.
    """
    if not raw_title.startswith("["):
        return None
    group_end = raw_title.find("] ")
    if group_end < 0:
        return None
    head, sep, _ = raw_title[group_end + 2:].rpartition(") [")
    if not sep:
        return None
    release_title, sep, quality = head.rpartition(" (")
    release_title = release_title.strip()
    if not (sep and release_title and quality.endswith("p") and quality[:-1].isdigit()):
        return None
    return release_title, quality


def _parse_subsplease_feed(feed: BeautifulSoup) -> dict[str, dict]:
    """Group feed items by release: {title: {"links": {quality: url}, "published": datetime}}."""
    releases: dict[str, dict] = {}
    for item in feed.find_all("item"):
        title_tag, link_tag, date_tag = item.find("title"), item.find("link"), item.find("pubDate")
        if not (title_tag and link_tag and date_tag):
            continue
        parsed = _split_subsplease_title(title_tag.get_text(strip=True))
        link = link_tag.get_text(strip=True)
        try:
            published = parsedate_to_datetime(date_tag.get_text(strip=True))
        except (TypeError, ValueError):
            continue
        if not (parsed and link):
            continue
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        release_title, quality = parsed
        entry = releases.setdefault(release_title, {"links": {}, "published": published})
        entry["links"].setdefault(quality, link)
        entry["published"] = max(entry["published"], published)
    return releases


def _subsplease_message(release_title: str, links: dict[str, str]) -> tuple[str, str]:
    """Build the SubsPlease announcement text and its nyaa.si Download URL."""
    ordered = sorted(links.items(), key=lambda kv: int(kv[0].rstrip("p") or 0))
    formatted_links = "".join(f"\n__{quality}__: [Link]({url})" for quality, url in ordered)
    clean_query = re.sub(r"\(.*?\)", "", release_title).strip()
    download_url = f"https://nyaa.si/?q={quote(clean_query)}"
    return f"**New anime uploaded on Subsplease**\n\n{release_title}{formatted_links}", download_url


async def _edit_subsplease_messages(
    sent_messages: list[list[int]], text: str, markup: InlineKeyboardMarkup
) -> None:
    """Edit every group's announcement for a release after its quality links changed."""
    for chat_id, message_id in sent_messages:
        try:
            await anibot.edit_message_text(chat_id, message_id, text, reply_markup=markup)
        except MessageNotModified:
            pass
        except FloodWait as flood_err:
            await asyncio.sleep(getattr(flood_err, "value", 5) + 1)
        except RPCError as exc:
            logger.debug("Could not edit SubsPlease message %s/%s: %s", chat_id, message_id, exc)
        await asyncio.sleep(1.5)


def _as_utc(value) -> datetime | None:
    """Normalize a stored datetime (PyMongo returns naive UTC) to aware UTC."""
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def _process_subsplease(subsplease_feed: BeautifulSoup | None) -> None:
    """Announce new SubsPlease releases and edit earlier announcements as qualities arrive.

    State lives in SUBSPLEASE_RELEASES, one document per recent release. A release is
    announced once all qualities are out (or after a grace period with what exists),
    and its sent messages are edited when more qualities show up. Only the newest
    `_SUBSPLEASE_TRACKED_RELEASES` are kept; anything published before the oldest kept
    release is treated as already handled.
    """
    if subsplease_feed is None:
        return
    feed_releases = _parse_subsplease_feed(subsplease_feed)
    if not feed_releases:
        return
    tracked = {doc["_id"]: doc async for doc in SUBSPLEASE_RELEASES_COLL.find()}
    now = datetime.now(timezone.utc)

    if not tracked:
        # First run: remember the current feed without announcing it (avoids a flood).
        newest = sorted(feed_releases.items(), key=lambda kv: kv[1]["published"], reverse=True)
        for title, entry in newest[:_SUBSPLEASE_TRACKED_RELEASES]:
            await SUBSPLEASE_RELEASES_COLL.insert_one(
                {
                    "_id": title,
                    "links": entry["links"],
                    "published": entry["published"],
                    "first_seen": now,
                    "posted": True,
                    "messages": [],
                }
            )
        return

    tracked_times = [t for t in (_as_utc(d.get("published")) for d in tracked.values()) if t]
    cutoff = min(tracked_times) if tracked_times else None

    for title, entry in sorted(feed_releases.items(), key=lambda kv: kv[1]["published"]):
        doc = tracked.get(title)
        if doc is None and cutoff is not None and entry["published"] < cutoff:
            continue  # older than everything we track: handled (or dropped) earlier
        links = dict((doc or {}).get("links") or {})
        links_changed = False
        for quality, url in entry["links"].items():
            if links.get(quality) != url:
                links[quality] = url
                links_changed = True
        first_seen = _as_utc((doc or {}).get("first_seen")) or now
        posted = bool((doc or {}).get("posted"))
        messages = list((doc or {}).get("messages") or [])
        text, download_url = _subsplease_message(title, links)

        if posted and links_changed and messages:
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("Download", url=download_url)]])
            await _edit_subsplease_messages(messages, text, markup)
        elif not posted and (
            len(links) >= _SUBSPLEASE_QUALITIES or now - first_seen >= _SUBSPLEASE_PARTIAL_GRACE
        ):
            sent_ids = await _broadcast_text_feed(
                SUBSPLEASE_GROUPS, [(text, download_url)], "Download", "SUBSPLEASE"
            )
            messages = [[chat_id, ids[0]] for chat_id, ids in sent_ids.items() if ids]
            posted = True

        if doc is None or links_changed or posted != bool(doc.get("posted")):
            await SUBSPLEASE_RELEASES_COLL.replace_one(
                {"_id": title},
                {
                    "_id": title,
                    "links": links,
                    "published": entry["published"],
                    "first_seen": first_seen,
                    "posted": posted,
                    "messages": messages,
                },
                upsert=True,
            )
            tracked[title] = {"_id": title, "published": entry["published"]}

    # Keep only the newest releases; older ones can no longer change.
    by_age = sorted(
        tracked.values(),
        key=lambda d: _as_utc(d.get("published")) or now,
        reverse=True,
    )
    for stale in by_age[_SUBSPLEASE_TRACKED_RELEASES:]:
        await SUBSPLEASE_RELEASES_COLL.delete_one({"_id": stale["_id"]})


async def _collect_livechart_headlines(
    lc_headlines_feed: BeautifulSoup | None,
) -> list[dict]:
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
        subsplease_feed,
        lc_headlines_feed,
        mal_headlines_feed,
    ) = await asyncio.gather(
        _fetch_feed(LIVECHART_EPISODES_URL),
        _fetch_feed(CRUNCHYROLL_RSS_URL),
        _fetch_feed(SUBSPLEASE_RSS_URL),
        _fetch_feed(LIVECHART_HEADLINES_URL),
        _fetch_feed(MAL_NEWS_RSS_URL),
    )

    await _run_isolated("LiveChart episodes", _process_livechart_episodes(episodes_feed))
    await _run_isolated("Crunchyroll", _process_crunchyroll(crunchyroll_feed))
    await _run_isolated("SubsPlease", _process_subsplease(subsplease_feed))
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
    if not scheduler.running:
        scheduler.start()


def stop_livechart_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
