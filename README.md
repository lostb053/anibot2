# Anibot2

![Python](https://img.shields.io/badge/Python-3.15%2B-blue?logo=python&logoColor=white)
![Kurigram](https://img.shields.io/badge/Telegram-Kurigram-26A5E4?logo=telegram&logoColor=white)
![License](https://img.shields.io/github/license/lostb053/anibot2)
[![Live Bot](https://img.shields.io/badge/Bot-%40klein__anibot-26A5E4?logo=telegram&logoColor=white)](https://t.me/klein_anibot)

[![Codacy Badge](https://app.codacy.com/project/badge/Grade/2403bbb5cd3642918727e065b3d17544)](https://app.codacy.com/gh/lostb053/anibot2/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_grade)
[![CodeFactor](https://www.codefactor.io/repository/github/lostb053/anibot2/badge)](https://www.codefactor.io/repository/github/lostb053/anibot2)
[![Scrutinizer Code Quality](https://scrutinizer-ci.com/g/lostb053/anibot2/badges/quality-score.png?b=main)](https://scrutinizer-ci.com/g/lostb053/anibot2/?branch=main)
[![Scrutinizer Coverage](https://scrutinizer-ci.com/g/lostb053/anibot2/badges/coverage.png?b=main)](https://scrutinizer-ci.com/g/lostb053/anibot2/?branch=main)
[![Codacy Coverage](https://app.codacy.com/project/badge/Coverage/2403bbb5cd3642918727e065b3d17544)](https://app.codacy.com/gh/lostb053/anibot2/dashboard)
[![Tests](https://github.com/lostb053/anibot2/actions/workflows/tests.yml/badge.svg)](https://github.com/lostb053/anibot2/actions/workflows/tests.yml)
[![Lint](https://github.com/lostb053/anibot2/actions/workflows/lint.yml/badge.svg)](https://github.com/lostb053/anibot2/actions/workflows/lint.yml)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=lostb053_anibot2&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=lostb053_anibot2)
[![Scrutinizer Build](https://scrutinizer-ci.com/g/lostb053/anibot2/badges/build.png?b=main)](https://scrutinizer-ci.com/g/lostb053/anibot2/build-status/main)

[![DeepSource](https://app.deepsource.com/gh/lostb053/anibot2.svg/?label=active+issues&show_trend=true)](https://app.deepsource.com/gh/lostb053/anibot2/)
![Lines of code](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Flostb053%2Fanibot2%2Fbadges%2Floc.json)
![Files](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Flostb053%2Fanibot2%2Fbadges%2Ffiles.json)
![Code size](https://img.shields.io/github/languages/code-size/lostb053/anibot2)
![Last commit](https://img.shields.io/github/last-commit/lostb053/anibot2)

A Telegram bot for AniList. Look up anime, manga, characters and staff, and manage your own AniList list without leaving the chat. It also does reverse scene search, artwork source lookup, filler guides and news alerts for groups.

Try it: [@klein_anibot](https://t.me/klein_anibot). It works in private chats, groups, forum topics, channels and inline mode.

## Commands

**Search**
- `/anime`, `/manga`, `/character`, `/staff <name or id>`, `/studio <name>`: info cards. Buttons on each card lead to characters, relations, recommendations and where to watch.
- `/anilist <name>`: pick from several matches.
- `/airing <name>`: time until the next episode.
- `/archive [season] [year]`, `/browse`, `/top <genre or tag>`: seasonal, trending and top lists. `/getgenres` and `/gettags` list the options.
- `/birthdays`: characters whose birthday is today.
- `/user <username>`: an AniList profile.
- Inline: `@klein_anibot anime|manga|character|staff|flex|user <query>` in any chat.

**Your AniList account**
- `/auth` to link your account, `/logout` to unlink. Once linked, cards get Favourite, List status, Progress and Score buttons.
- `/progress <anime|manga> <id> <num>` and `/score <anime|manga> <id> <0-10>`.
- `/flex` (stats), `/me` or `/activity` (recent activity), `/favourites`.
- `/connect`, `/connected`, `/disconnect`: let a channel or group post through your account.
- `/app`: a Mini App for searching with filters, a 7-day schedule, and editing your list.

**Tools**
- `/reverse`: reply to a screenshot, GIF, sticker or video to find the anime and episode (trace.moe).
- `/sauce`: reply to an image to find the artwork source (SauceNAO).
- `/schedule`, `/fillers <anime>`, `/quote`.

**Groups**
- `/settings`: 18+ filter, 18+ spoilers, airing alerts and news headlines.
- `/settopic`: send alerts to a forum topic (`/settopic clear` resets it).
- `/disable`, `/enable`, `/disabled`: turn commands off per group.

**Other**: `/help`, `/feedback`, `/ping`.

**Owner only** (IDs in `OWNER_ID`): `/stats`, `/ban`, `/unban`, `/dbcleanup`, `/resetcache`, `/eval`, `/term`, `/termwait`, `/restart`, `/gitpull`, `/git`, `/generatesession`.

## Running your own

You need Telegram API credentials from [my.telegram.org](https://my.telegram.org), a bot token from @BotFather, a MongoDB database, and an [AniList API client](https://anilist.co/settings/developer).

### Docker

```bash
cp .env.example .env   # fill it in
docker build -t anibot2 .
docker run -d --name anibot2 --restart unless-stopped --env-file .env -p 5000:5000 anibot2
```

### Without Docker

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
python -m anibot
```

The bot runs a small web server on port 5000 for the AniList login callback and the Mini App.

### Updates

The bot pulls new code from git on every start and on `/restart`, and reinstalls requirements when they change. Point it at a repo from the bot's private chat:

```
/git repo owner/name
/git token TOKEN      (private repos only)
/gitpull
```

Send `/git` for the other options. Set `AUTO_UPDATE=false` to turn this off. Changes to the `Dockerfile` still need a rebuild.

### User session (optional)

A user account lets the bot refresh Telegram link previews. Run `/generatesession` in the bot's private chat and follow the prompts. Type the login code with spaces between digits (`1 2 3 4 5`), or Telegram will cancel it. You can also put a session string in `USER_SESSION`.

## Environment variables

| Variable | Required | Description |
| --- | --- | --- |
| `API_ID`, `API_HASH` | Yes | From my.telegram.org |
| `BOT_TOKEN` | Yes | From @BotFather |
| `DATABASE_URL` | Yes | MongoDB connection URI |
| `LOG_CHANNEL_ID` | Yes | Chat ID for logs |
| `OWNER_ID` | Yes | Owner user IDs, space separated |
| `ANILIST_CLIENT`, `ANILIST_SECRET` | Yes | AniList API client ID and secret |
| `ANILIST_REDIRECT_URL` | Yes | Must match your AniList client, e.g. `https://your-domain/anilist`. The default PIN URL makes users paste a code with `/code` |
| `BOT_NAME` | Recommended | The bot's `@username` |
| `WEBAPP_URL` | Optional | Public HTTPS URL for `/app`. Defaults to your redirect URL's host + `/app`; required with the PIN redirect |
| `SUPPORT_CHAT` | Optional | Shown by `/feedback` (default `@fools_club`) |
| `SAUCENAO_API_KEY` | Optional | Needed for `/sauce` |
| `TRIGGERS` | Optional | Command prefixes (default `/ !`) |
| `PREFERRED_LANGUAGE` | Optional | Translation target language |
| `USER_SESSION` | Optional | User session string (see above) |
| `GIT_REPO`, `GIT_BRANCH`, `GIT_TOKEN` | Optional | Override the `/git` settings |
| `AUTO_UPDATE` | Optional | `false` stops pulling updates (default `true`) |
| `ALLOW_SUDO` | Optional | `true` lets `/term` use sudo (the Docker image sets it) |
| `PORT` | Optional | Web server port (default `5000`) |
| `RICH_MESSAGES` | Optional | `false` sends classic photo cards instead of rich messages |
| `RICH_BUTTONS` | Optional | `false` puts buttons under rich cards instead of inside |

## Testing

```bash
python -W error -m unittest discover -s tests -v
```

## Credits

- [lostb053](https://github.com/lostb053), author ([original anibot](https://github.com/lostb053/anibot))
- Antigravity (Google DeepMind) and Claude (Anthropic) helped with the rewrite
- Userge-X / @deleteduser420 and Phyco-Ninja for the original plugin ideas
- [Kurigram](https://github.com/KurimuzonAkuma/kurigram), [AniList](https://anilist.co), [trace.moe](https://trace.moe), [SauceNAO](https://saucenao.com), [AnimeChan](https://animechan.io), [AnimeFillerList](https://www.animefillerlist.com)

## Privacy and license

See [PRIVACY.md](PRIVACY.md) for what the bot stores. MIT licensed, see [LICENSE](LICENSE).
