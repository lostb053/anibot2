# Anibot2

![Python](https://img.shields.io/badge/Python-3.15%2B-blue?logo=python&logoColor=white)
![Kurigram](https://img.shields.io/badge/Telegram-Kurigram-26A5E4?logo=telegram&logoColor=white)
![License](https://img.shields.io/github/license/lostb053/anibot2)
[![Live Bot](https://img.shields.io/badge/Bot-%40klein__anibot-26A5E4?logo=telegram&logoColor=white)](https://t.me/klein_anibot)
[![Codacy Badge](https://app.codacy.com/project/badge/Grade/2403bbb5cd3642918727e065b3d17544)](https://app.codacy.com/gh/lostb053/anibot2/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_grade)

**AniList, inside Telegram.** Search anything, read everything, and manage your own list without ever leaving the chat.

Anibot2 aims to be a near-complete AniList client for Telegram: anime, manga, characters, staff, studios, seasons, rankings, airing times and user profiles on one side, and your own AniList account (list status, progress, scores, favourites, stats, activity) on the other. On top of that it does reverse scene search, artwork source lookup, watch orders, filler guides, and anime news feeds for groups.

Built on **Python 3.15+**, **Kurigram** (MTProto), **MongoDB** (`motor`), and **aiohttp** (with a built-in AniList OAuth callback server).

Live bot: [@klein_anibot](https://t.me/klein_anibot)

## Why use it

- **Everything is one tap away.** Every card links onward: anime to its characters, relations, recommendations, synopsis and streaming sites; characters to their appearances and voice actors; staff to their credits and roles. You can explore AniList's graph without typing another command.
- **Your list, right where you talk about anime.** Link your AniList account once and every search result gets buttons to favourite, set list status, update progress, and score it.
- **Works everywhere.** Private chat, groups, forum topics, channels and inline mode (`@klein_anibot anime <query>` in any chat).
- **Group-friendly.** Per-group 18+ filter, per-command disabling, forum-topic binding for alerts, and a choice of title styles.

## Features

### Search and browse AniList
- `/anime <name or id>`: full anime card with score, status, genres, tags, trailer, relations (prequel/sequel buttons), recommendations, and a **Where to watch** link that lists the official streaming sites AniList records.
- `/anilist <name>`: browse several matches for a query.
- `/manga`, `/character`, `/staff <name or id>`, `/studio <name>`: detailed cards. Staff cards show credits and voiced characters; character cards show appearances and voice actors.
- `/archive [season] [year]`: everything from a season (e.g. `/archive spring 2020`).
- `/airing <name>`: countdown to the next episode.
- `/browse`: trending, upcoming, or currently airing anime.
- `/top <genre or tag>`: top anime by genre or tag. `/getgenres` and `/gettags` list what's available.
- `/birthdays`: the most-favourited characters whose birthday is today (adult titles hidden in SFW groups).
- `/user <username>`: an AniList user's profile and stats.

### Your AniList account
- `/auth` links your account through AniList OAuth (with a confirm step), and `/logout` unlinks it. `/connect` links a channel or group you own to you, so posts sent as that chat (or by its anonymous admins) use your account; `/connected` lists your links and `/disconnect` removes one.
- Linked accounts get **Favourite**, **List status**, **Progress** and **Score** buttons on search results.
- `/progress <anime|manga> <id> <num>`: set episodes watched or chapters read.
- `/score <anime|manga> <id> <0-10>`: set your score (works with any AniList score format; `0` clears it).
- `/flex`: your AniList stats card. `/me` or `/activity`: recent activity. `/favourites`: your favourites.

### Mini App (`/app`)
A Telegram Mini App for browsing without typing commands:
- **Discover**: search anime or manga and narrow it down by several genres and tags at once. Tap a genre or tag once to require it, twice to exclude it. You can also filter by format, status, season, year range and minimum score.
- **Details**: synopsis, tags, where to watch, characters, related titles and recommendations, with an inline editor for your list status, progress and score.
- **Schedule**: the next 7 days of episodes, shown in your own timezone.
- **My List**: your anime or manga list by status, with a one-tap **+1** button for progress.
- **Settings** (your picture, top right): opt in to 18+ titles, genres and tags. It's off by default and saved per Telegram user.

The app is served by the built-in web server at `/app`. Its API checks Telegram's signed `initData` on every call, so only the fixed operations the app needs are available and your AniList token never leaves the server. Set `WEBAPP_URL` to its public HTTPS address, or leave it empty to use the host of your own `ANILIST_REDIRECT_URL`. With the AniList PIN default there is no host to use, so set `WEBAPP_URL` yourself. To pin it to the chat's menu button, use BotFather's `/setmenubutton`.

### Inline mode
Type `@klein_anibot anime|manga|character|staff|flex|user <query>` in any chat to search and share cards without adding the bot.

### Reverse search
- `/reverse`: reply to a screenshot, GIF, sticker or video to find the anime and episode via trace.moe. Videos are sampled at several frames, and the result links straight to the bot's anime card.
- `/sauce`: reply to an image to find artwork or manga sources via SauceNAO.

### Watching guides
- `/schedule`: episodes airing each weekday, with times (UTC) and links to each anime card.
- `/watch <anime>`: watch order for a franchise.
- `/fillers <anime>`: canon and filler episode lists.
- `/quote`: a random anime quote.

### News feeds and alerts for groups
Turn these on from `/settings` in a group:
- **Airing notifications** when new episodes air.
- **Crunchyroll news**.
- **Headlines** from LiveChart.me and MyAnimeList news.

`/settopic` sends alerts to a specific forum topic (`/settopic clear` resets it).

### Group controls
- `/settings`: 18+ filter, feed toggles, and title style.
- `/disable <cmd...>`, `/enable <cmd...>`, `/disabled`: manage commands per group.

### Built-in OAuth callback server
Serves `/` and `/anilist` on `0.0.0.0:${PORT:-5000}` inside the same process, so no separate web service is needed for AniList login.

## Quick Start (Docker)

1. Copy `.env.example` to `.env` and fill in your credentials:
   ```bash
   cp .env.example .env
   ```
2. Build and run:
   ```bash
   docker build -t anibot2 .
   docker run -d --name anibot2 --restart unless-stopped --env-file .env -p 5000:5000 anibot2
   ```

## Local Setup

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
python -m anibot
```

## Environment Variables

| Variable | Required | Description |
| --- | --- | --- |
| `API_ID` | Yes | Telegram API ID from `my.telegram.org` |
| `API_HASH` | Yes | Telegram API Hash from `my.telegram.org` |
| `BOT_TOKEN` | Yes | Bot token from `@BotFather` |
| `DATABASE_URL` | Yes | MongoDB connection URI |
| `LOG_CHANNEL_ID` | Yes | Private log channel/group ID |
| `OWNER_ID` | Yes | Space-separated owner Telegram user IDs |
| `BOT_NAME` | Recommended | Bot `@username` for deep links and group commands |
| `ANILIST_CLIENT` | Yes | AniList OAuth client ID |
| `ANILIST_SECRET` | Yes | AniList OAuth client secret |
| `ANILIST_REDIRECT_URL` | Yes | OAuth redirect URL, which must match the one set on your AniList client (e.g. `https://your-domain/anilist`). Default: `https://anilist.co/api/v2/oauth/pin`, where AniList shows a code that users send with `/code` |
| `SAUCENAO_API_KEY` | Optional | SauceNAO API key for `/sauce` |
| `TRIGGERS` | Optional | Command prefixes (default: `/ !`) |
| `PREFERRED_LANGUAGE` | Optional | Target translation language code |
| `USER_SESSION` | Optional | Pyrogram user session string for preview cache |
| `WEBAPP_URL` | Optional | Public HTTPS URL of the Mini App (default: the host of your own `ANILIST_REDIRECT_URL` + `/app`). With the PIN default there is no host to derive, so set it to your server's `https://…/app` to enable `/app` |
| `PORT` | Optional | Built-in OAuth HTTP server port (default: `5000`) |

## Testing

```bash
python -W error -m compileall -q anibot tests
python -W error -m unittest discover -s tests -v
```

## Credits

- **[lostb053](https://github.com/lostb053)** — Author and maintainer ([anibot](https://github.com/lostb053/anibot))
- **Antigravity (Google Deepmind)** — Python 3.15 / Kurigram modernization, refactoring, and built-in OAuth server
- **Claude (Anthropic)** — Stability and reliability review, readability refactor, OAuth hardening, where-to-watch, `/birthdays`, `/score`, and the AniList-based `/schedule`
- **Userge-X / @deleteduser420 & Phyco-Ninja** — Original plugin inspirations
- **APIs & Libraries** — [Kurigram](https://github.com/KurimuzonAkuma/kurigram), [AniList](https://anilist.co), [trace.moe](https://trace.moe), [SauceNAO](https://saucenao.com), [Chiaki](https://chiaki.vercel.app), [AnimeChan](https://animechan.io), [AnimeFillerList](https://www.animefillerlist.com)

## Privacy

See [PRIVACY.md](PRIVACY.md) for what the bot stores and how to delete it.

## License

Licensed under the [MIT License](LICENSE) — free to use, modify, and distribute, provided the copyright and license notices are preserved.
