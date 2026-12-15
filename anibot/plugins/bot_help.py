"""Interactive /help menu, topic cards, and owner command summary."""

import re

from natsort import natsorted
from pyrogram import Client
from pyrogram.enums import ChatType
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .. import HELP_DICT, OWNER, TRIGGERS
from ..utils import rich
from ..utils.helper import callback_text, on_button, on_command

_HELP_INTRO_TEXT = (
    "I look up anime, manga, characters, staff, and studios on AniList, "
    "and can update your own AniList list.\n\n"
    f"Commands start with {' or '.join(TRIGGERS)} and work in groups too.\n"
    "/ping - Check that I'm online.\n"
    "/feedback - Message the bot owner (in my PM).\n\n"
    "Pick a topic below for its commands."
)

_OWNER_HELP_TEXT = (
    "Owners / Sudos can also use\n\n"
    "- __/term__ `to run a cmd in terminal (60s timeout; /termwait for no timeout; sudo works when ALLOW_SUDO=true, e.g. sudo apt-get install -y htop)`\n"
    "- __/eval__ `to run a python code like `__/eval print('UwU')__` `\n"
    "- __/stats__ `to get stats on bot like no. of users, grps and authorised users`\n"
    "- __/dbcleanup__ `to remove obsolete/useless entries in database`\n"
    "- __/resetcache__ `to clear in-memory caches so they are rebuilt from fresh data`\n"
    "- __/ban__, __/unban__ `to block or unblock a user from the bot, by reply or user ID`\n"
    "- __/gitpull__ `to pull new code and restart if any arrived (/gitpull force always restarts)`\n"
    "- __/restart__ `to pull new code and restart`\n"
    "- __/git__ `to set the repo, branch and token for updates (in my PM only)`\n"
    "- __/generatesession__ `to log in the user account for link previews; status or clear manage it (in my PM only)`\n\n"
    "Apart from above shown cmds"
)

_HELP_CMD_LINE = re.compile(r"^(?P<cmd>/\S.*?) - (?P<desc>.+)$")
_HELP_TABLE_HEADER = ("Command", "What it does")


def _help_rich_html(help_text: str) -> str:
    """Render a Markdown help topic as a heading plus a Command / What it does table.

    Lines shaped `/cmd args - description` become table rows; other lines stay
    paragraphs, so a topic's notes keep their place above or below its commands.
    """
    blocks: list[str] = []
    rows: list[tuple[str, str]] = []

    def flush_rows() -> None:
        if rows:
            blocks.append(rich.table(list(rows), header=_HELP_TABLE_HEADER))
            rows.clear()

    for idx, line in enumerate(help_text.strip().split("\n")):
        line = line.strip()
        if not line:
            continue
        title = re.fullmatch(r"\*\*(.+?)\*\*(.*)", line)
        if idx == 0 and title:
            blocks.append(rich.heading(rich.md_to_html(title.group(1)), 3))
            if title.group(2).strip():
                blocks.append(rich.paragraph(f"<i>{rich.md_to_html(title.group(2).strip())}</i>"))
            continue
        command = _HELP_CMD_LINE.match(line)
        if command:
            rows.append((rich.md_to_html(command["cmd"]), rich.md_to_html(command["desc"])))
            continue
        flush_rows()
        blocks.append(rich.paragraph(rich.md_to_html(line)))
    flush_rows()
    return rich.join(*blocks)


def _help_intro_rich_html() -> str:
    """The /help landing page: what the bot does, two always-useful commands, and a hint."""
    return rich.join(
        rich.heading("How to use me", 2),
        rich.paragraph(
            "I look up anime, manga, characters, staff, and studios on AniList, "
            "and can update your own AniList list."
        ),
        rich.paragraph(
            "Commands start with "
            + " or ".join(rich.code(trigger) for trigger in TRIGGERS)
            + " and work in groups too."
        ),
        rich.table(
            [
                ("/ping", "Check that I'm online."),
                ("/feedback", "Message the bot owner (in my PM)."),
            ],
            header=_HELP_TABLE_HEADER,
        ),
        rich.footer("Pick a topic below for its commands."),
    )


def _owner_help_rich_html() -> str:
    rows = [
        (
            "/term",
            (
                "Run a shell command (60s timeout; /termwait has none). sudo works when "
                "<code>ALLOW_SUDO=true</code>, e.g. <code>sudo apt-get install -y htop</code>"
            ),
        ),
        ("/eval", "Run Python code, e.g. <code>/eval print('UwU')</code>"),
        ("/stats", "Users, groups and authorised users, repo stats and ping"),
        ("/dbcleanup", "Remove obsolete entries from the database"),
        ("/resetcache", "Clear in-memory caches so they are rebuilt from fresh data"),
        ("/ban, /unban", "Block or unblock a user from the bot, by reply or user ID"),
        ("/gitpull", "Pull new code and restart if any arrived; <code>/gitpull force</code> always restarts"),
        ("/restart", "Pull new code and restart"),
        ("/git", "Set the repo, branch and token for updates. In my PM only"),
        (
            "/generatesession",
            (
                "Log in the user account for link previews; <code>status</code> or "
                "<code>clear</code> manage it. In my PM only"
            ),
        ),
    ]
    return rich.join(
        rich.heading("Owner commands", 3),
        rich.table(rows, header=_HELP_TABLE_HEADER),
        rich.footer("On top of everyone's commands."),
    )


def help_btns(user_id: int | str) -> InlineKeyboardMarkup:
    """Build 2-column inline keyboard for HELP_DICT topics."""
    row: list[InlineKeyboardButton] = []
    rows: list[list[InlineKeyboardButton]] = []
    for topic in natsorted(HELP_DICT.keys()):
        row.append(
            InlineKeyboardButton(topic, callback_data=f"help_{topic}_{user_id}")
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def _send_help(client: Client, message: Message) -> None:
    """Render interactive help menu in PM (or for owners) or a PM redirect link in groups."""
    chat_id = message.chat.id
    bot_username = (client.me or await client.get_me()).username
    help_pm_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Help", url=f"https://t.me/{bot_username}?start=help")]]
    )

    user_info = {"id": message.from_user.id} if message.from_user else None
    if not user_info or "id" not in user_info:
        await message.reply_text(
            text="Help opens in my PM. Tap below.",
            reply_markup=help_pm_markup,
        )
        return

    user_id = user_info["id"]
    buttons = help_btns(user_id)
    if user_id in OWNER:
        await rich.reply_rich(message, _help_intro_rich_html(), _HELP_INTRO_TEXT, reply_markup=buttons)
        await rich.reply_rich(message, _owner_help_rich_html(), _OWNER_HELP_TEXT)
    elif message.chat.type == ChatType.PRIVATE or chat_id == user_id:
        await rich.reply_rich(message, _help_intro_rich_html(), _HELP_INTRO_TEXT, reply_markup=buttons)
    else:
        await message.reply_text(
            "Help opens in my PM. Tap below.",
            reply_markup=help_pm_markup,
        )


@on_command("help")
async def help_(client: Client, message: Message):
    """Display interactive help menu."""
    await _send_help(client, message)


@on_button(r"^help_(.*)")
async def help_dicc_parser(_client: Client, cq: CallbackQuery):
    """Show help text for a selected category."""
    parts = callback_text(cq).split("_")
    if len(parts) < 3:
        await cq.answer()
        return
    _, category, user_id = parts[0], parts[1], parts[-1]
    help_text = HELP_DICT.get(category)
    if not help_text:
        await cq.answer("Help topic not found.", show_alert=True)
        return
    await cq.answer()
    back_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Back", callback_data=f"hlplist_{user_id}")]]
    )
    await rich.edit_rich(cq, _help_rich_html(help_text), help_text, reply_markup=back_markup)


@on_button(r"^hlplist_(.*)")
async def help_list_parser(_client: Client, cq: CallbackQuery):
    """Return to the main help category keyboard."""
    await cq.answer()
    user_id = callback_text(cq).split("_")[-1]
    buttons = help_btns(user_id)
    await rich.edit_rich(cq, _help_intro_rich_html(), _HELP_INTRO_TEXT, reply_markup=buttons)
