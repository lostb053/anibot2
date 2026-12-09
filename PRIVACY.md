# Privacy Policy

_Last updated: 8 December 2026_

This policy covers the Telegram bot built from this repository ("the bot"), including the public instance [@klein_anibot](https://t.me/klein_anibot). The bot is a hobby project run by its maintainer ([lostb053](https://github.com/lostb053)). It is not affiliated with AniList, Telegram, or any other service it uses.

The short version: the bot stores only what it needs to work. It does not sell data, show ads, or build profiles of users.

## What the bot stores

The bot keeps a small MongoDB database with the following data.

| Data | When it is stored | Why |
| --- | --- | --- |
| Your Telegram user ID and username (or first name) | When you /start the bot in a private chat | To know who has started the bot, for basic usage counts |
| Your AniList access token, linked to your Telegram user ID | When you link your AniList account with /auth | To read and update your AniList list, progress, scores, and favourites when you ask the bot to |
| Temporary login data (OAuth state, pending link) | While you are linking your AniList account | To make sure the login completes for the person who started it. It is deleted automatically after 10 minutes. |
| Connected channel ID and your Telegram user ID | When you use /connect in a channel | So that posts in that channel can act on your linked AniList account |
| Group ID and group title or username | When the bot is used in a group | To keep per-group settings |
| Group settings | When an admin changes them | Saved settings: 18+ filter, disabled commands, feed subscriptions (airing, Crunchyroll, LiveChart.me, MyAnimeList), forum topic, and title style |
| Button state for search results | When you use buttons that need it | So that buttons keep working. It is deleted automatically after 24 hours. |
| Mini App settings, linked to your Telegram user ID | When you change a setting in the Mini App (`/app`) | To remember your choices, such as whether to show 18+ content |
| Blocked user IDs | When a user is blocked for spamming (more than 10 actions in 10 seconds) or by the owner | To ignore that user |

The bot does **not** store the text of your messages, your search history, or any media you send.

## Media you send

When you use `/reverse` or `/sauce`, the bot downloads the image, GIF, sticker, or video you replied to. It sends that media, or frames taken from it, to [trace.moe](https://trace.moe) or [SauceNAO](https://saucenao.com) to find a match. The downloaded files are deleted once the search finishes.

## Third-party services

To answer your requests, the bot sends queries to these services. Each one has its own privacy policy.

- **Telegram**: delivers all messages ([Telegram Privacy Policy](https://telegram.org/privacy)).
- **AniList**: search queries, plus, if you linked your account, requests made with your access token ([AniList Terms and Privacy](https://anilist.co/terms)).
- **trace.moe** and **SauceNAO**: media you submit for reverse search.
- **Chiaki**, **AnimeFillerList**, **AnimeChan**, **LiveChart.me**, **Crunchyroll** and **MyAnimeList**: watch orders, filler lists, quotes, and news feeds. The bot only sends these services the search terms you type, never anything about you.
- **Google Translate**: some descriptions may be sent for translation if the operator has set a preferred language.

## Error logs

If a command fails, the bot sends an error report to a private log channel that only the maintainer can see. The report can include your Telegram user ID, the message that caused the error, and the replied-to media. It is used only to fix bugs.

Error reports are kept indefinitely and **cannot be deleted on request**. They are spread across a very large number of log messages, so finding every report that mentions a particular user isn't practical.

## Keeping and deleting your data

- **/logout** (in a private chat with the bot) deletes your AniList access token right away. You can also revoke the bot's access at any time in your AniList settings, under Apps.
- **/disconnect** in a connected channel removes the link to your account.
- Temporary login data expires after 10 minutes, and button state after 24 hours.
- Groups the bot can no longer reach are removed when the maintainer runs a database cleanup.
- To have all of your other data deleted (except error reports, see above), open an issue at [github.com/lostb053/anibot2/issues](https://github.com/lostb053/anibot2/issues). Do not include private details in the issue. The maintainer will reply there.

## Children

The bot is not aimed at children. Adult (18+) titles can be hidden in groups with `/settings`.

## Self-hosted copies

Anyone can run their own copy of this bot. This policy covers only the maintainer's public instance. Whoever runs another copy is responsible for its data.

## Changes

If this policy changes, the new version will be published at this same address, with a new "Last updated" date.

## Contact

Open an issue at [github.com/lostb053/anibot2/issues](https://github.com/lostb053/anibot2/issues).
