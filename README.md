# Anibot2

![Python](https://img.shields.io/badge/Python-3.15%2B-blue?logo=python&logoColor=white)
![Kurigram](https://img.shields.io/badge/Telegram-Kurigram-26A5E4?logo=telegram&logoColor=white)
![License](https://img.shields.io/github/license/lostb053/anibot2)
[![Live Bot](https://img.shields.io/badge/Bot-%40klein__anibot-26A5E4?logo=telegram&logoColor=white)](https://t.me/klein_anibot)
[![Codacy Badge](https://app.codacy.com/project/badge/Grade/2403bbb5cd3642918727e065b3d17544)](https://app.codacy.com/gh/lostb053/anibot2/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_grade)

Modern Telegram bot for anime, manga, characters, staff, seasonal archives, reverse scene/artwork search, and AniList account management.

Built on **Python 3.15+**, **Kurigram** (MTProto), **MongoDB** (`motor`), and **aiohttp** (with a built-in AniList OAuth callback server).

Live bot: [@klein_anibot](https://t.me/klein_anibot)

## Features

- **AniList Search & Info**: `/anime`, `/anilist`, `/manga`, `/character`, `/staff`, `/archive`, `/airing`, `/top`, `/browse`, `/user`, `/studio`, `/getgenres`, `/gettags`
- **AniList Account & Tracking**: `/auth`, `/logout`, `/progress`, `/flex`, `/me`, `/activity`, `/favourites`, plus inline `Add to Favs`, `Add to List` / `Update in List`, and `Progress` buttons
- **Telegram Inline Mode**: `@your_bot anime|manga|character|staff|flex|user <query>`
- **Reverse Search**: `/reverse` (multi-frame `trace.moe` scene search for videos, GIFs, stickers, and images) and `/sauce` (SauceNAO artwork/manga search)
- **Schedules, Watch Order & Fillers**: `/schedule`, `/watch`, `/fillers`, `/quote`
- **Group & Forum Topics**: `/settings`, `/settopic`, `/disable`, `/enable`, `/disabled`
- **Built-in OAuth Callback Server**: Serves `/` and `/anilist` on `0.0.0.0:${PORT:-5000}` inside the same process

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
| `ANILIST_CLIENT` | Optional | AniList OAuth client ID |
| `ANILIST_SECRET` | Optional | AniList OAuth client secret |
| `ANILIST_REDIRECT_URL` | Optional | OAuth redirect URL (e.g. `https://your-domain/anilist`) |
| `SAUCENAO_API_KEY` | Optional | SauceNAO API key for `/sauce` |
| `TRIGGERS` | Optional | Command prefixes (default: `/ !`) |
| `PREFERRED_LANGUAGE` | Optional | Target translation language code |
| `USER_SESSION` | Optional | Pyrogram user session string for preview cache |
| `PORT` | Optional | Built-in OAuth HTTP server port (default: `5000`) |

## Testing

```bash
python -W error -m compileall -q anibot tests
python -W error -m unittest discover -s tests -v
```

## Credits

- **[lostb053](https://github.com/lostb053)** — Author and maintainer ([Ani-Info](https://github.com/lostb053/Ani-Info))
- **Antigravity (Google Deepmind)** — Python 3.15 / Kurigram modernization, refactoring, and built-in OAuth server
- **Userge-X / @deleteduser420 & Phyco-Ninja** — Original plugin inspirations
- **APIs & Libraries** — [Kurigram](https://github.com/KurimuzonAkuma/kurigram), [AniList](https://anilist.co), [trace.moe](https://trace.moe), [SauceNAO](https://saucenao.com), [Chiaki](https://chiaki.vercel.app), [Jikan](https://jikan.moe), [AnimeChan](https://animechan.io), [AnimeFillerList](https://www.animefillerlist.com)

## License

Licensed under the [MIT License](LICENSE) — free to use, modify, and distribute, provided the copyright and license notices are preserved.
