# Anibot2

![Python](https://img.shields.io/badge/Python-3.15%2B-blue?logo=python&logoColor=white)
![Kurigram](https://img.shields.io/badge/Telegram-Kurigram-26A5E4?logo=telegram&logoColor=white)
![License](https://img.shields.io/github/license/lostb053/anibot2)
[![Live Bot](https://img.shields.io/badge/Bot-%40klein__anibot-26A5E4?logo=telegram&logoColor=white)](https://t.me/klein_anibot)
[![Codacy Badge](https://app.codacy.com/project/badge/Grade/2403bbb5cd3642918727e065b3d17544)](https://app.codacy.com/gh/lostb053/anibot2/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_grade)
[![CodeFactor](https://www.codefactor.io/repository/github/lostb053/anibot2/badge)](https://www.codefactor.io/repository/github/lostb053/anibot2)

**AniList, inside Telegram.** Search anything, read everything, and manage your own list without ever leaving the chat.

Anibot2 aims to be a near-complete AniList client for Telegram: anime, manga, characters, staff, studios, seasons, rankings, airing times and user profiles on one side, and your own AniList account (list status, progress, scores, favourites, stats, activity) on the other. On top of that it does reverse scene search, artwork source lookup, filler guides, and anime news feeds for groups.

Built on **Python 3.15+**, **Kurigram** (MTProto), **MongoDB** (`motor`), and **aiohttp** (with a built-in AniList OAuth callback server).

Live bot: [@klein_anibot](https://t.me/klein_anibot)

## Why use it

- **Everything is one tap away.** Every card links onward: anime to its characters, relations, recommendations, synopsis and streaming sites; characters to their appearances and voice actors; staff to their credits and roles. You can explore AniList's graph without typing another command.
- **Your list, right where you talk about anime.** Link your AniList account once and every search result gets buttons to favourite, set list status, update progress, and score it.
- **Works everywhere.** Private chat, groups, forum topics, channels and inline mode (`@klein_anibot anime <query>` in any chat).
- **Group-friendly.** Per-group 18+ filter and 18+ spoilers, per-command disabling, and forum-topic binding for alerts.
- **Rich cards.** Results use Telegram's rich messages: the cover on top, tables, collapsible sections and tap-to-reveal spoilers, with the buttons inside the card. The selected tab is highlighted in blue, and « » jump to the first or last page of any list. Older clients that can't show rich messages get the classic photo card instead.

## Features

### Search and browse AniList
- `/anime <name or id>`: full anime card with score, status, genres, tags, trailer, relations (prequel/sequel buttons) and recommendations. A collapsible **External links** section ends the card: **Where to watch** buttons for the official streaming sites AniList records, and a table of other links (AniList, MyAnimeList, official site, socials).
- `/anilist <name>`: browse several matches for a query.
- `/manga`, `/character`, `/staff <name or id>`, `/studio <name>`: detailed cards. Staff cards show credits and voiced characters; character cards show appearances and voice actors.
- `/archive [season] [year]`: everything from a season (e.g. `/archive spring 2020`).
- `/airing <name>`: countdown to the next episode.
- `/browse`: trending, upcoming, or currently airing anime.
- `/top <genre or tag>`: top anime by genre or tag. `/getgenres` and `/gettags` list what's available.
- `/birthdays`: the most-favourited characters whose birthday is today (adult titles hidden in SFW groups).
- `/user <username>`: an AniList user's profile and stats.

### Your AniList account
- `/auth` links your account through AniList OAuth (with a confirm step), and `/logout` unlinks it.
- `/connect` links channels or groups to your account, so posts sent as that chat (or by its anonymous admins) use your account. Give it one or more chat IDs (up to 10 at once), or send it without an ID inside a group to connect that group. `/connected` lists every link with its chat title, and `/disconnect <id>` removes one (or the current chat, without an ID). The person who made a link, the chat's owner or a bot owner can remove it.
- Linked accounts get **Favourite**, **List status**, **Progress** and **Score** buttons on search results. The list, progress and score pickers open inside the card itself and swap back when you're done, without reloading the card from AniList. Character, staff and studio cards show "❤️ In your favourites" when you have favourited them, and staff cards get an Add/Remove from Favs button.
- `/progress <anime|manga> <id> <num>`: set episodes watched or chapters read.
- `/score <anime|manga> <id> <0-10>`: set your score (works with any AniList score format; `0` clears it).
- `/flex`: your AniList stats card. `/me` or `/activity`: recent activity. `/favourites`: your favourite anime, manga, characters, staff and studios.

### Mini App (`/app`)
A Telegram Mini App for browsing without typing commands:
- **Discover**: search anime or manga and narrow it down by several genres and tags at once. Tap a genre or tag once to require it, twice to exclude it. You can also filter by format, status, season, year range and minimum score.
- **Details**: synopsis, tags, where to watch, characters, related titles and recommendations, with an inline editor for your list status, progress and score. Tap the episode or chapter count to type a number instead of stepping with - and +, and use **Delete from list** to remove the title from your list.
- **Schedule**: the next 7 days of episodes, shown in your own timezone.
- **My List**: your AniList profile card (the same one `/flex` shows) and your anime or manga list. **All** (the default) shows every entry, most recently updated first, with its status; the status chips narrow it down. Each row has a one-tap **+1** button for progress.
- **Settings** (your picture, top right): opt in to 18+ titles, genres and tags. It's off by default and saved per Telegram user. 18+ covers stay blurred until you tap them.

The app is served by the built-in web server at `/app`. Its API checks Telegram's signed `initData` on every call, so only the fixed operations the app needs are available and your AniList token never leaves the server. Set `WEBAPP_URL` to its public HTTPS address, or leave it empty to use the host of your own `ANILIST_REDIRECT_URL`. With the AniList PIN default there is no host to use, so set `WEBAPP_URL` yourself. To pin it to the chat's menu button, use BotFather's `/setmenubutton`.

### Inline mode
Type `@klein_anibot anime|manga|character|staff|flex|user <query>` in any chat to search and share cards without adding the bot. Results are sent as rich cards with their buttons inside.

### Reverse search
- `/reverse`: reply to a screenshot, GIF, sticker or video to find the anime and episode via trace.moe. The match shows its preview clip, a details table and a collapsible view of the frame that was searched. Videos are sampled at several frames (Prev/Next Frame), and the result links straight to the bot's anime card.
- `/sauce`: reply to an image, GIF, sticker or video to find artwork or manga sources via SauceNAO, with the same collapsible searched frame and frame switching for videos.
- An 18+ match's clip or thumbnail is sent behind a spoiler (see **Spoiler NSFW** below). The frame you searched with is never spoilered.

### Watching guides
- `/schedule`: episodes airing each weekday, with times (UTC) and links to each anime card.
- `/fillers <anime>`: canon and filler episode lists.
- `/quote`: a random anime quote.

### News feeds and alerts for groups
Turn these on from `/settings` in a group:
- **Airing notifications** when new episodes air.
- **Headlines** from LiveChart.me, MyAnimeList and Crunchyroll news (under the Headlines button).

`/settopic` sends alerts to a specific forum topic (`/settopic clear` resets it).

### Group controls
- `/settings`: **Filter NSFW** (hide 18+ results), **Spoiler NSFW** (blur 18+ pictures and clips until tapped; on by default), airing notifications and Headlines. Switches read ON or OFF and are blue while on. Private chats and inline results always blur 18+ media.
- `/disable <cmd...>`, `/enable <cmd...>`, `/disabled`: manage commands per group.

### Help and support
- `/help`: help in private chat, grouped into Search, Tools, Account, Groups and Connect.
- `/feedback`: where to report bugs or ask for help (the `SUPPORT_CHAT`).
- `/ping`: check that the bot is responding.

### Owner commands
Only the IDs in `OWNER_ID` can use these:
- `/stats`: database counts, repo stats and latency.
- `/ban`, `/unban`: block or unblock a user from the bot, by reply or user ID.
- `/dbcleanup`: remove groups the bot can no longer reach and stale linked accounts.
- `/resetcache`: clear the in-memory caches; they refill on next use.
- `/eval`, `/term`, `/termwait`: run Python or a shell command on the server. `sudo` is opt-in: it works when `ALLOW_SUDO=true`, which the Docker image sets and backs with passwordless sudo for the bot user, so `/termwait sudo apt-get update && sudo apt-get install -y htop` works (use `-y`, since there is no prompt to answer). Packages installed this way last until the container is removed; add them to the `Dockerfile` to keep them. Build with `--build-arg ALLOW_SUDO=false` to leave sudo out of the image. Outside Docker, `/term` refuses `sudo` unless you set `ALLOW_SUDO=true`.
- `/restart`, `/gitpull`, `/git`, `/generatesession`: see [Updating](#updating) and [User session](#user-session-generatesession).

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
3. In the bot's private chat, as the owner, tell it where to pull updates from (see [Updating](#updating)):
   ```
   /git repo owner/name
   /git token TOKEN      (only for a private repo)
   /gitpull
   ```

## Updating

The container pulls new code by itself, so a rebuild is rarely needed.

- On every container start (`docker restart`, a crash restart, a reboot) and on every `/restart`, the bot fetches the configured branch and moves to it. If `requirements.txt` changed, it reinstalls the requirements before starting.
- `/gitpull` pulls now and restarts only when new code arrived. `/gitpull force` always restarts.
- A failed pull is reported, and the bot starts with the code it already has.
- Changes to the `Dockerfile` or to system packages (apt) still need a rebuild. The self-update only changes the code inside the container, so first update the folder you build from (`git pull` on the host), then `docker build` and a new `docker run`.
- If reinstalling requirements fails, the updater tries (best effort) to move the code back to the previous commit (on a fresh container, the code that came with the image) and the previous requirements are reinstalled, so the bot starts on code that matches its packages; the next start or `/gitpull` tries again.
- If the log shows `Rollback failed`, the code and its packages may not match. Recreate the container from a known-good image: `docker rm -f anibot2`, rebuild with `docker build -t anibot2 .` from a working checkout, and start it again with the same `docker run` command plus `-e AUTO_UPDATE=false`, so the new container keeps the image's code instead of pulling the failing update again. Once the branch is fixed, recreate it without that flag to turn updates back on. Nothing is lost, because settings and the session live in MongoDB.
- If tracked files were edited inside the checkout, or it holds a local commit that is not on the remote branch, the pull is skipped rather than overwriting them.

Owner commands. `/git` works only in the bot's private chat; `/gitpull` and `/restart` work in any chat:

| Command | What it does |
| --- | --- |
| `/git` | Shows help and the stored repo, branch and whether a token is set, noting any that `.env` overrides |
| `/git repo <owner/name or https URL>` | Repo to pull from |
| `/git token <TOKEN>` | GitHub token for a private repo. A fine-grained token with *Contents: Read-only* on that one repo is enough. The message is deleted right away |
| `/git branch <name>` | Branch to pull (default `main`) |
| `/git clear token\|repo\|branch\|all` | Removes a stored value |
| `/gitpull`, `/restart` | Pull now; `/restart` always restarts |

These are stored in MongoDB (`BOT_CONFIG` collection). With no repo stored, the bot keeps pulling from the checkout's current `origin`, which is the last repo it pulled from. `GIT_REPO`, `GIT_BRANCH` and `GIT_TOKEN` in `.env` override them. The token is sent to git as an HTTP header for that one command; it is never written to `.git/config` or the logs. Set `AUTO_UPDATE=false` to turn pulling off.

A container built from an image that predates self-update has no update step yet, so rebuild it once.

## User session (`/generatesession`)

The optional user account refreshes Telegram link previews of AniList covers. To set it up from Telegram instead of pasting a session string into `.env`:

1. Send `/generatesession` to the bot in its private chat (owner only).
2. Send the account's phone number, like `+491701234567`.
3. Send the login code **with spaces between the digits**, like `1 2 3 4 5`. Telegram cancels a code that is sent unchanged through a chat; the bot strips the spaces.
4. If the account has two-step verification, send its password.

Each answer is deleted as soon as the bot reads it. The session is saved in MongoDB (`BOT_CONFIG`) and the bot restarts to start the user account and the preview-cache job. `/cancel` stops the login, and it times out after 5 minutes of silence.

At startup the bot uses the session saved by `/generatesession` first, and `USER_SESSION` from `.env` second. If the saved one stops working (for example after logging that device out), it falls back to `USER_SESSION`. `/generatesession status` shows which account is saved, and `/generatesession clear` removes it and restarts.

Anyone who can read your MongoDB can use this session, the same as anyone who can read your `.env`.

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
| `SUPPORT_CHAT` | Optional | Support chat `@username` or `https://t.me/…` link shown by `/feedback` and the spam-ban notice (default: `@fools_club`) |
| `SAUCENAO_API_KEY` | Optional | SauceNAO API key for `/sauce` |
| `TRIGGERS` | Optional | Command prefixes (default: `/ !`) |
| `PREFERRED_LANGUAGE` | Optional | Target translation language code |
| `USER_SESSION` | Optional | Pyrogram user session string for preview cache. A session saved with `/generatesession` takes precedence |
| `GIT_REPO` | Optional | Repo the bot pulls updates from (`owner/name` or https URL). Overrides `/git repo` |
| `GIT_BRANCH` | Optional | Branch to pull (default: `main`). Overrides `/git branch` |
| `GIT_TOKEN` | Optional | GitHub token for a private repo. Overrides `/git token` |
| `AUTO_UPDATE` | Optional | Set to `false` to stop pulling code on start and `/restart` (default: `true`) |
| `ALLOW_SUDO` | Optional | Set to `true` to let `/term` run `sudo` (default: `false`; the Docker image sets `true`) |
| `WEBAPP_URL` | Optional | Public HTTPS URL of the Mini App (default: the host of your own `ANILIST_REDIRECT_URL` + `/app`). With the PIN default there is no host to derive, so set it to your server's `https://…/app` to enable `/app` |
| `PORT` | Optional | Built-in OAuth HTTP server port (default: `5000`) |
| `RICH_MESSAGES` | Optional | Set to `false` to send classic photo and text messages instead of rich cards (default: `true`) |
| `RICH_BUTTONS` | Optional | Set to `false` to keep buttons under rich cards instead of inside them (default: `true`) |

## Testing

```bash
python -W error -m compileall -q anibot tests
python -W error -m unittest discover -s tests -v
```

## Credits

- **[lostb053](https://github.com/lostb053)** — Author and maintainer ([anibot](https://github.com/lostb053/anibot))
- **Antigravity (Google Deepmind)** — Python 3.15 / Kurigram modernization, refactoring, and built-in OAuth server
- **Claude (Anthropic)** — Stability and reliability review, readability refactor, OAuth hardening, where-to-watch, `/birthdays`, `/score`, the AniList-based `/schedule`, and rich message cards
- **Userge-X / @deleteduser420 & Phyco-Ninja** — Original plugin inspirations
- **APIs & Libraries** — [Kurigram](https://github.com/KurimuzonAkuma/kurigram), [AniList](https://anilist.co), [trace.moe](https://trace.moe), [SauceNAO](https://saucenao.com), [AnimeChan](https://animechan.io), [AnimeFillerList](https://www.animefillerlist.com)

## Privacy

See [PRIVACY.md](PRIVACY.md) for what the bot stores and how to delete it.

## License

Licensed under the [MIT License](LICENSE) — free to use, modify, and distribute, provided the copyright and license notices are preserved.
