import asyncio
import os
import re
from contextlib import suppress

from aiohttp import ClientSession, ClientTimeout
from dotenv import load_dotenv
from pyrogram import Client

from .client import HanabiClient

load_dotenv()

_REQUIRED_ENV = (
    "API_ID",
    "API_HASH",
    "BOT_TOKEN",
    "DATABASE_URL",
    "LOG_CHANNEL_ID",
    "OWNER_ID",
)


def _require_env(name: str) -> str:
    """Read a required environment variable or fail fast with setup instructions."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Missing required environment variable: {name}. "
            "Copy .env.example to .env and fill in your credentials."
        )
    return value


def _require_int_env(name: str) -> int:
    """Read and parse a required integer environment variable with a clear error."""
    raw = _require_env(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"Environment variable {name} must be an integer, got {raw!r}."
        ) from exc


def _parse_owner_ids(raw: str) -> list[int]:
    """Parse space- or comma-separated owner user IDs into a non-empty int list."""
    tokens = raw.replace(",", " ").split()
    owners: list[int] = []
    for token in tokens:
        try:
            uid = int(token)
        except ValueError as exc:
            raise RuntimeError(
                f"Environment variable OWNER_ID must contain integer user IDs, got {token!r}."
            ) from exc
        if uid and uid not in owners:
            owners.append(uid)
    if not owners:
        raise RuntimeError("Environment variable OWNER_ID must specify at least one valid user ID.")
    return owners


TRIGGERS = os.environ.get("TRIGGERS", "").split() or ["/", "!"]
API_HASH = _require_env("API_HASH")
BOT_TOKEN = _require_env("BOT_TOKEN")
_raw_bot_name = os.environ.get("BOT_NAME", "").strip()
BOT_NAME = (
    f"@{_raw_bot_name}"
    if _raw_bot_name and not _raw_bot_name.startswith("@")
    else _raw_bot_name
)
DB_URL = _require_env("DATABASE_URL")
ANILIST_CLIENT = os.environ.get("ANILIST_CLIENT", "").strip()
ANILIST_SECRET = os.environ.get("ANILIST_SECRET", "").strip()
# AniList's own pin page shows the code for /code when no callback server is configured.
ANILIST_PIN_REDIRECT_URL = "https://anilist.co/api/v2/oauth/pin"
ANILIST_REDIRECT_URL = (
    os.environ.get("ANILIST_REDIRECT_URL", "").strip() or ANILIST_PIN_REDIRECT_URL
)
SAUCENAO_API_KEY = os.environ.get("SAUCENAO_API_KEY", "").strip()


def _default_webapp_url() -> str:
    """The Mini App is served by the same web server as the OAuth callback, at /app."""
    configured = os.environ.get("WEBAPP_URL", "").strip()
    if configured:
        return configured
    redirect = os.environ.get("ANILIST_REDIRECT_URL", "").strip()
    match = re.match(r"^(https://[^/]+)", redirect)
    if not match or match.group(1) == "https://anilist.co":
        return ""  # the PIN page is AniList's host, not ours
    return f"{match.group(1)}/app"


WEBAPP_URL = _default_webapp_url()
API_ID = _require_int_env("API_ID")
LOG_CHANNEL_ID = _require_int_env("LOG_CHANNEL_ID")
OWNER = _parse_owner_ids(_require_env("OWNER_ID"))

DOWN_PATH = "anibot/downloads/"
HELP_DICT: dict[str, str] = {}

_session: ClientSession | None = None


async def get_session() -> ClientSession:
    """Return a shared aiohttp ClientSession bound to the active event loop."""
    global _session
    running_loop = asyncio.get_running_loop()
    if (
        _session is None
        or _session.closed
        or getattr(_session, "_loop", running_loop) is not running_loop
    ):
        if _session is not None and not _session.closed:
            # A broken old session must not block opening a new one.
            with suppress(Exception):
                await _session.close()
        _session = ClientSession(timeout=ClientTimeout(total=20))
    return _session


async def close_session() -> None:
    """Close the shared aiohttp ClientSession if open."""
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


plugins = {"root": "anibot/plugins"}
anibot = HanabiClient(
    "anibot",
    bot_token=BOT_TOKEN,
    api_id=API_ID,
    api_hash=API_HASH,
    plugins=plugins,
)

has_user: bool = False
user: Client | None = None
_user_session = os.environ.get("USER_SESSION", "").strip()
if _user_session:
    has_user = True
    user = Client(
        "user",
        session_string=_user_session,
        api_id=API_ID,
        api_hash=API_HASH,
        in_memory=True,
    )
    anibot.user_client = user

HELP_DICT["Misc"] = """**Group & Utility Commands**

/settings - Toggle 18+ results, feed alerts, and UI style in this group.
/settopic - Bind feed alerts to this forum topic (`/settopic clear` to reset).
/disable `<cmd...>` - Disable one or more commands in this group.
/enable `<cmd...>` - Re-enable disabled commands in this group.
/disabled - Show all disabled commands in this group.
"""

HELP_DICT["Additional"] = """**Extra Tools**

/app - Open the AniList app: search with genre/tag filters, schedule, and your list.
/reverse - Find anime episode from a screenshot, GIF, or video (reply to media).
/sauce - Find artwork/manga source via SauceNAO (reply to an image).
/schedule - View airing anime by weekday.
/watch `<anime>` - Get watch order for a series.
/fillers `<anime>` - List canon and filler episodes.
/quote - Get a random anime quote.
"""

HELP_DICT["Anilist"] = """**AniList Search Commands**

/anime `<name or id>` - Detailed anime info with prequel/sequel buttons.
/anilist `<name>` - Browse multiple anime matches for a query.
/manga `<name>` - Search manga info.
/character `<name>` - Search character info.
/staff `<name or id>` - Search staff, voice actors, credits, and roles.
/archive `[season] [year]` - Browse anime by season (e.g. `/archive spring 2020`).
/airing `<name>` - Check next episode airing countdown.
/top `<genre or tag>` - Top anime by genre/tag (`/getgenres`, `/gettags`).
/user `<username>` - View an AniList user profile.
/browse - View trending, upcoming, or currently airing anime.
/birthdays - Characters whose birthday is today.
"""

HELP_DICT["Connect"] = """**Connect a channel or group**

When you post as a channel, or as an anonymous group admin, Telegram hides \
who you are. Connecting that chat tells me it is you, so posts sent as it \
use your AniList login, its buttons work for you, and it can open /settings.

/connect - Send in a group you own (not as anonymous) to connect it.
/connect `<id> [<id>...]` - Connect channels or groups by ID, e.g. from my PM.
/connected - List the chats you have connected.
/disconnect `[id]` - Remove a connection. With no ID, the current chat.

IDs look like `-1001234567890`. You must own the chat and I must be an admin there. \
Each chat links to one person; you can connect as many as you like.
"""

HELP_DICT["Oauth"] = """**AniList Account Commands**

/auth - Link your AniList account.
/logout - Unlink your AniList account.
/progress `<anime|manga> <id> <num>` - Update episodes watched or chapters read.
/score `<anime|manga> <id> <0-10>` - Set your score (0 clears it).
/flex - Show your AniList stats card.
/me or /activity - Show your recent AniList activity.
/favourites - View your AniList favourites.

Linking your account also adds Favourite, List Status, Progress, and Score buttons to search results.
"""
