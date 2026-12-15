"""Owner-only maintenance and diagnostics: /dbcleanup, /stats, /resetcache, and /eval."""

import asyncio
import html
import io
import sys
import time
import traceback
from contextlib import suppress
from typing import cast

import aiohttp
from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import (
    ChannelInvalid,
    ChannelPrivate,
    ChatIdInvalid,
    FloodWait,
    MessageNotModified,
    PeerIdInvalid,
    RPCError,
)
from pyrogram.types import Message

from .. import get_session
from ..utils import rich
from ..utils.data_parser import clear_reference_caches
from ..utils.helper import (
    AUTH_USERS,
    CONNECTED_CHANNELS,
    DISABLED_CMDS,
    GROUPS,
    IGNORE,
    NSFW_UNSPOILED_GROUPS,
    OWNER_ONLY,
    SFW_GROUPS,
    clear_guard_caches,
    forget_known_group,
    invalidate_disabled_cmds_cache,
    invalidate_sfw_cache,
    invalidate_spoiler_cache,
    on_command,
)
from ..webapp import clear_taxonomy_cache
from .bot import USERS, _is_stale_login
from .livechartme import (
    AIRING_GROUPS,
    CRUNCHY_GROUPS,
    HEADLINES_GROUPS,
    MAL_HEADLINES_GROUPS,
    TOPIC_GROUPS,
)

_GONE_CHAT_ERRORS = (ChannelPrivate, ChannelInvalid, PeerIdInvalid, ChatIdInvalid, KeyError, ValueError)
_GONE_USER_ERRORS = (PeerIdInvalid, KeyError, ValueError)


async def _is_gone(fetch, target, gone_errors: tuple) -> bool:
    """True if `fetch(target)` says the chat or user no longer exists; two tries around a FloodWait."""
    for _ in range(2):
        try:
            await fetch(target)
            return False
        except gone_errors:
            return True
        except FloodWait as flood_err:
            await asyncio.sleep(getattr(flood_err, "value", 5) + 5)
    return False


async def _purge_group(group_id) -> None:
    """Delete every record of a group the bot can no longer reach.

    Settings first and the registry entry last, so an interrupted cleanup
    still lists this group on the next run. Cached settings are dropped only
    once every row is gone, so the group keeps its old 18+ filter until then.
    """
    await SFW_GROUPS.delete_one({"_id": int(group_id)})
    await NSFW_UNSPOILED_GROUPS.delete_one({"_id": int(group_id)})
    await DISABLED_CMDS.delete_one({"_id": group_id})
    await AIRING_GROUPS.delete_one({"_id": group_id})
    await HEADLINES_GROUPS.delete_one({"_id": group_id})
    await MAL_HEADLINES_GROUPS.delete_one({"_id": group_id})
    await CRUNCHY_GROUPS.delete_one({"_id": group_id})
    await TOPIC_GROUPS.delete_one({"_id": group_id})
    await GROUPS.delete_one({"_id": group_id})
    invalidate_sfw_cache(group_id)
    invalidate_spoiler_cache(group_id)
    invalidate_disabled_cmds_cache(group_id)
    forget_known_group(group_id)


async def _prune_gone_groups(client: Client) -> list[str]:
    """Purge every group the bot can no longer reach; returns the removed group documents."""
    removed_groups: list[str] = []
    # Read each collection fully before the slow loop below (2s+ per entry):
    # a MongoDB cursor left idle that long times out, and deleting while a
    # cursor is open can skip documents.
    group_docs = [doc async for doc in GROUPS.find()]
    for group_doc in group_docs:
        group_id = group_doc["_id"]
        await asyncio.sleep(2)
        if await _is_gone(client.get_chat, group_id, _GONE_CHAT_ERRORS):
            removed_groups.append(str(group_doc))
            await _purge_group(group_id)
    return removed_groups


async def _auth_record_is_dead(client: Client, auth_doc: dict) -> bool:
    """A stale pending login, or a linked Telegram account that no longer exists."""
    user_id = auth_doc.get("id")
    if user_id == "pending":
        # A login still within its link lifetime may be in progress: keep it.
        return _is_stale_login(auth_doc)
    if user_id is None:
        return False
    await asyncio.sleep(2)
    return await _is_gone(client.get_users, user_id, _GONE_USER_ERRORS)


async def _prune_dead_auth_users(client: Client) -> int:
    """Delete dead authorization records; returns how many were removed."""
    removed_count = 0
    # Authorization records contain credentials; report only their removal count.
    # Only `id` is needed here, so AniList tokens and login codes are never loaded.
    auth_docs = [doc async for doc in AUTH_USERS.find({}, {"id": 1, "created_at": 1})]
    for auth_doc in auth_docs:
        if await _auth_record_is_dead(client, auth_doc):
            removed_count += 1
            await AUTH_USERS.delete_one({"_id": auth_doc["_id"]})
    return removed_count


async def _cleanup_summary(removed_count: int, ping_ms: float) -> str:
    """The /dbcleanup report: removed entries and the new collection sizes."""
    total_groups = await GROUPS.estimated_document_count()
    total_sfw_groups = await SFW_GROUPS.estimated_document_count()
    total_auth_users = await AUTH_USERS.estimated_document_count()

    if removed_count == 0:
        return (
            "Database seems to be accurate, no changes to be made!!!\n\n"
            f"**Groups:** `{total_groups}`\n"
            f"**SFW Groups:** `{total_sfw_groups}`\n"
            f"**Authorised Users:** `{total_auth_users}`\n"
            f"**Ping:** `{ping_ms:.2f} ms`"
        )
    return (
        f"{removed_count} entries removed from database!!!\n\n"
        "**New Data:**\n"
        f"    __Groups:__ `{total_groups}`\n"
        f"    __SFW Groups:__ `{total_sfw_groups}`\n"
        f"    __Authorised Users:__ `{total_auth_users}`\n\n"
        f"**Ping:** `{ping_ms:.2f} ms`"
    )


async def _send_removed_groups(status_msg: Message | None, removed_groups: list[str]) -> None:
    """List the removed groups under the status message, as a file when too long."""
    if not removed_groups or status_msg is None:
        return
    entries_text = "\n\n".join(removed_groups)
    if len(entries_text) > 4095:
        with io.BytesIO(entries_text.encode("utf-8")) as entries_buf:
            entries_buf.name = "entries.txt"
            await status_msg.reply_document(entries_buf)
    else:
        await status_msg.reply_text(entries_text)


@on_command("dbcleanup", only=OWNER_ONLY)
async def db_cleanup(client: Client, message: Message):
    """Prune unreachable groups and invalid/pending authorized users from MongoDB."""
    start_ts = time.perf_counter()
    status_msg = await message.reply_text("Starting database cleanup in 5 seconds")
    ping_ms = (time.perf_counter() - start_ts) * 1000
    await asyncio.sleep(5)

    await status_msg.edit_text("Checking 1st collection!!!")
    removed_groups = await _prune_gone_groups(client)

    await asyncio.sleep(5)
    await status_msg.edit_text("Checking 2nd collection!!!")
    removed_count = len(removed_groups) + await _prune_dead_auth_users(client)

    await asyncio.sleep(5)
    summary = await _cleanup_summary(removed_count, ping_ms)
    await _send_removed_groups(status_msg, removed_groups)

    with suppress(MessageNotModified):
        await status_msg.edit_text(summary)


_STATS_REPO = "lostb053/anibot2"


async def _stats_counts() -> dict[str, int]:
    """Estimated document counts of the collections /stats reports."""
    collections = {
        "users": USERS,
        "auth_users": AUTH_USERS,
        "groups": GROUPS,
        "sfw_groups": SFW_GROUPS,
        "lc_headlines": HEADLINES_GROUPS,
        "mal_headlines": MAL_HEADLINES_GROUPS,
        "airing": AIRING_GROUPS,
        "crunchyroll": CRUNCHY_GROUPS,
        "channels": CONNECTED_CHANNELS,
        "topic_groups": TOPIC_GROUPS,
        "banned": IGNORE,
    }
    counts = await asyncio.gather(*(coll.estimated_document_count() for coll in collections.values()))
    return dict(zip(collections, counts, strict=True))


async def _repo_metrics() -> dict:
    """GitHub's repository JSON for the bot's repo, or {} when unavailable."""
    try:
        session = await get_session()
        async with session.get(f"https://api.github.com/repos/{_STATS_REPO}") as resp:
            if resp.status != 200:
                return {}
            payload = await resp.json()
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _stats_text(counts: dict[str, int], stars: object, forks: object, ping_ms: float) -> str:
    return (
        "Stats:-\n\n"
        f"**Users:** {counts['users']}\n"
        f"**Authorised Users:** {counts['auth_users']}\n"
        f"**Groups:** {counts['groups']}\n"
        f"**Airing Groups:** {counts['airing']}\n"
        f"**Crunchyroll Groups:** {counts['crunchyroll']}\n"
        f"**LC Headline Groups:** {counts['lc_headlines']}\n"
        f"**MAL Headline Groups:** {counts['mal_headlines']}\n"
        f"**SFW Groups:** {counts['sfw_groups']}\n"
        f"**Feed Topic Groups:** {counts['topic_groups']}\n"
        f"**Connected Channels:** {counts['channels']}\n"
        f"**Banned Users:** {counts['banned']}\n"
        f"**Stargazers:** {stars}\n"
        f"**Forks:** {forks}\n"
        f"**Ping:** `{ping_ms:.2f} ms`"
    )


def _stat_count(value: object) -> str:
    return f"{value:,}" if isinstance(value, int) else rich.esc(value)


def _counts_table(title: str, rows: list[tuple[str, object]]) -> str:
    return rich.table(
        [(label, _stat_count(value)) for label, value in rows],
        header=(title, "Count"),
        align=(None, "right"),
    )


def _stats_html(counts: dict[str, int], stars: object, forks: object, ping_ms: float) -> str:
    return rich.join(
        rich.heading("Bot stats", 2),
        _counts_table(
            "People",
            [
                ("Users", counts["users"]),
                ("Authorised users", counts["auth_users"]),
                ("Banned users", counts["banned"]),
            ],
        ),
        _counts_table(
            "Chats",
            [
                ("Groups", counts["groups"]),
                ("18+ filter on", counts["sfw_groups"]),
                ("Airing alerts", counts["airing"]),
                ("Crunchyroll feed", counts["crunchyroll"]),
                ("LiveChart headlines", counts["lc_headlines"]),
                ("MAL headlines", counts["mal_headlines"]),
                ("Feed topics", counts["topic_groups"]),
                ("Connected channels", counts["channels"]),
            ],
        ),
        rich.kv_table(
            [
                ("Repo", rich.link(f"https://github.com/{_STATS_REPO}", rich.esc(_STATS_REPO))),
                ("Stars", _stat_count(stars)),
                ("Forks", _stat_count(forks)),
                ("Ping", rich.code(f"{ping_ms:.2f} ms")),
            ]
        ),
    )


@on_command("stats", only=OWNER_ONLY)
async def stats_(_client: Client, message: Message):
    """Report database collection counts, GitHub repo metrics, and bot latency."""
    start_ts = time.perf_counter()
    status_msg = cast(Message, await message.reply_text("Collecting Stats!!!"))
    ping_ms = (time.perf_counter() - start_ts) * 1000

    counts = await _stats_counts()
    repo_data = await _repo_metrics()
    stars = repo_data.get("stargazers_count", "N/A")
    forks = repo_data.get("forks", "N/A")
    await rich.edit_rich(
        status_msg, _stats_html(counts, stars, forks, ping_ms), _stats_text(counts, stars, forks, ping_ms)
    )


@on_command("resetcache", only=OWNER_ONLY)
async def reset_cache_cmd(_client: Client, message: Message):
    """Owner-only: clear in-memory reference and guard caches; each refills on next use.

    Caches that hold the state behind buttons already sent (search pages, trace.moe
    and SauceNAO results) are kept, so those buttons keep working.
    """
    clear_reference_caches()
    clear_taxonomy_cache()  # the Mini App's fallback copy, used only without the shared cache
    clear_guard_caches()
    await message.reply_text(
        "Caches cleared. These are rebuilt from fresh data on next use:\n"
        "- AniList genre/tag lists (shared by /top and the Mini App)\n"
        "- Filler show index, airing schedules and group card styles\n"
        "- Ban, disabled-command, 18+ filter and group checks"
    )


###### credits to @NotThatMF on tg since he gave me the code for it ######

_EVAL_LOCK = asyncio.Lock()


async def _run_captured(code: str, client: Client, message: Message) -> str:
    """Run /eval code with stdout/stderr captured; returns the traceback, stderr, stdout or "Success"."""
    redirected_output = io.StringIO()
    redirected_error = io.StringIO()
    exc_trace = None
    # sys.stdout is process-wide: one /eval at a time, so overlapping runs can't
    # restore each other's StringIO as the real stream.
    async with _EVAL_LOCK:
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        sys.stdout = redirected_output
        sys.stderr = redirected_error
        try:
            await aexec(code, client, message)
        except Exception:
            exc_trace = traceback.format_exc()
        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr
    return exc_trace or redirected_error.getvalue() or redirected_output.getvalue() or "Success"


async def _reply_eval_output(reply_target: Message, code: str, evaluation: str) -> None:
    """Reply with the code and its output, as a file when too long for a message."""
    eval_stripped = evaluation.strip() or "Success"
    html_output = (
        f"<b>EVAL</b>: <code>{html.escape(code)}</code>\n\n"
        f"<b>OUTPUT</b>:\n<code>{html.escape(eval_stripped)}</code>"
    )
    if len(html_output) <= 4096:
        await reply_target.reply_text(html_output, parse_mode=ParseMode.HTML)
        return
    plain_output = f"EVAL:\n{code}\n\nOUTPUT:\n{eval_stripped}\n"
    with io.BytesIO(plain_output.encode("utf-8")) as out_file:
        out_file.name = "eval.txt"
        await reply_target.reply_document(
            document=out_file,
            caption=code[:1000],
            disable_notification=True,
        )


@on_command("eval", only=OWNER_ONLY)
async def eval_(client: Client, message: Message):
    """Execute Python code in an async context (bot owners only)."""
    raw_text = message.text or message.caption or ""
    parts = raw_text.split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("Usage: `/eval print('UwU')`")
        return

    status_message = await message.reply_text("Processing ...")
    code = parts[1]
    reply_target = message.reply_to_message or message
    evaluation = await _run_captured(code, client, message)
    await _reply_eval_output(reply_target, code, evaluation)

    with suppress(RPCError):
        await status_message.delete()


async def aexec(code: str, client: Client, message: Message):
    """Compile and await dynamic async function body for /eval."""
    namespace: dict = {}
    indented = "".join(f"\n    {line}" for line in code.split("\n"))
    exec(
        f"async def __aexec(client, message):{indented}",
        globals(),
        namespace,
    )
    return await namespace["__aexec"](client, message)
