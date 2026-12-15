"""Offline tests for bot, AniList and process handlers that the core suite leaves uncovered."""

import inspect
import unittest
from types import SimpleNamespace
from unittest import mock

from test_core import FAKE_BEARER, _patch_anilist, async_test  # installs the offline dependency stubs first


class TestBotCommands(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import bot

        self.bot = bot
        self.message = mock.MagicMock()
        self.message.reply_text = mock.AsyncMock()
        self.message.reply_to_message = None

    @async_test
    async def test_eval_reports_output_errors_and_long_results(self):
        eval_ = inspect.unwrap(self.bot.eval_)
        status = mock.MagicMock(delete=mock.AsyncMock())
        cases = [
            ("print('UwU')", "UwU"),
            ("import sys\nprint('warn', file=sys.stderr)\nprint('out')", "warn"),
            ("raise ValueError('nope')", "ValueError: nope"),
            ("x = 1", "Success"),
        ]
        for code, expected in cases:
            with self.subTest(code=code):
                self.message.text = f"/eval {code}"
                self.message.reply_text = mock.AsyncMock(side_effect=[status, None])
                await eval_(None, self.message)
                html_out = self.message.reply_text.await_args.args[0]
                self.assertIn(expected, html_out.split("<b>OUTPUT</b>")[1])
        self.message.text = "/eval print('x' * 5000)"
        self.message.reply_text = mock.AsyncMock(return_value=status)
        self.message.reply_document = mock.AsyncMock()
        await eval_(None, self.message)
        self.assertEqual(self.message.reply_document.await_args.kwargs["document"].name, "eval.txt")
        self.message.text = "/eval   "
        self.message.reply_text = mock.AsyncMock()
        await eval_(None, self.message)
        self.message.reply_text.assert_awaited_once_with("Usage: `/eval print('UwU')`")

    @async_test
    async def test_start_in_private_and_in_groups(self):
        from pyrogram.enums import ChatType

        start = inspect.unwrap(self.bot.start_)
        client = mock.MagicMock(me=SimpleNamespace(first_name="Ani"))
        users, groups = mock.AsyncMock(), mock.AsyncMock()
        users.find_one.return_value = None
        groups.find_one.return_value = None
        self.message.from_user.id = 7
        self.message.chat = SimpleNamespace(id=7, type=ChatType.PRIVATE)
        with (
            mock.patch.object(self.bot, "USERS", users),
            mock.patch.object(self.bot, "GROUPS", groups),
            mock.patch.object(self.bot, "OWNER", set()),
            mock.patch.object(self.bot, "clog", mock.AsyncMock()),
            mock.patch.object(self.bot, "_handle_start_deeplink", mock.AsyncMock(side_effect=[True, False])) as deep,
        ):
            self.message.text = "/start help extra"
            await start(client, self.message)
            deep.assert_awaited_once_with(client, self.message, 7, "help")
            self.message.reply_text.assert_not_awaited()
            users.insert_one.assert_awaited_once()

            self.message.text = "/start nothing"
            await start(client, self.message)
            self.assertIn("I'm Ani bot", self.message.reply_text.await_args.args[0])

            self.message.chat = SimpleNamespace(id=-100, type=ChatType.SUPERGROUP, title="G")
            await start(client, self.message)
            groups.insert_one.assert_awaited_once()
            self.message.reply_text.assert_awaited_with("Bot seems online!!!")

    @async_test
    async def test_enable_and_disable_commands(self):
        toggle = inspect.unwrap(self.bot.toggle_command_cmd)
        disabled = mock.AsyncMock()
        sent = []

        async def reply_temp(_message, text):
            sent.append(text)

        cases = [
            ("/disable", None, "No command specified to be disabled!!!"),
            ("/enable   ", None, "No command specified to be enabled!!!"),
            ("/disable notacommand", None, None),
            ("/enable anime", None, "Command already enabled!!!"),
            ("/disable anime anime", None, "Command disabled!!!"),
        ]
        for text, doc, expected in cases:
            with self.subTest(text=text):
                sent.clear()
                self.message.text = text
                self.message.reply_text = mock.AsyncMock()
                disabled.find_one.return_value = doc
                disabled.insert_one.reset_mock()
                with (
                    mock.patch.object(self.bot, "_is_chat_admin", mock.AsyncMock(return_value=True)),
                    mock.patch.object(self.bot, "DISABLED_CMDS", disabled),
                    mock.patch.object(self.bot, "reply_temp", reply_temp),
                ):
                    await toggle(None, self.message)
                if expected is None:
                    self.message.reply_text.assert_awaited_once_with("Hee, is that a command?!")
                else:
                    self.assertEqual(sent, [expected])
        disabled.insert_one.assert_awaited_once()
        self.assertEqual(disabled.insert_one.await_args.args[0]["cmd_list"], "anime")
        with (
            mock.patch.object(self.bot, "_is_chat_admin", mock.AsyncMock(return_value=False)),
            mock.patch.object(self.bot, "DISABLED_CMDS", disabled),
        ):
            disabled.find_one.reset_mock()
            await toggle(None, self.message)
        disabled.find_one.assert_not_awaited()


class TestTerminal(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import bot_owner

        self.bo = bot_owner
        self.handler = inspect.unwrap(bot_owner.terminal)

    def _message(self, text):
        return SimpleNamespace(text=text, caption=None, reply_text=mock.AsyncMock())

    @async_test
    async def test_usage(self):
        for text, usage in (("/term", "term"), ("/termwait@bot   ", "termwait")):
            message = self._message(text)
            await self.handler(None, message)
            message.reply_text.assert_awaited_once_with(f"Usage: `/{usage} echo owo`")

    @async_test
    async def test_timeout_and_spawn_error(self):
        proc = mock.MagicMock(communicate=mock.MagicMock())
        for stopped, outcome in ((True, "was terminated"), (False, "may still be running")):
            message = self._message("/term sleep 999")
            with (
                mock.patch.object(self.bo.asyncio, "create_subprocess_shell", mock.AsyncMock(return_value=proc)),
                mock.patch.object(self.bo.asyncio, "wait_for", mock.AsyncMock(side_effect=TimeoutError)),
                mock.patch.object(self.bo, "_stop_process_group", mock.AsyncMock(return_value=stopped)),
            ):
                await self.handler(None, message)
            self.assertIn(outcome, message.reply_text.await_args.args[0])
        message = self._message("/term ls")
        with mock.patch.object(self.bo.asyncio, "create_subprocess_shell", mock.AsyncMock(side_effect=OSError("no sh"))):
            await self.handler(None, message)
        self.assertIn("OSError: no sh", message.reply_text.await_args.args[0])

    def test_live_process_check_without_proc(self):
        with mock.patch.object(self.bo, "Path") as path:
            path.return_value.glob.return_value = []
            for error, alive in ((None, True), (ProcessLookupError(), False), (PermissionError(), True)):
                with mock.patch.object(self.bo.os, "killpg", side_effect=error):
                    self.assertEqual(self.bo._group_has_live_process(123), alive)

    def test_live_process_check_reads_proc_stat(self):
        def stat(text):
            return SimpleNamespace(read_text=mock.MagicMock(return_value=text))

        broken = SimpleNamespace(read_text=mock.MagicMock(side_effect=OSError))
        cases = (
            ([stat("1 (sh) S 1 123 123"), broken], True),
            ([stat("1 (sh) Z 1 123 123"), stat("2 (a b) S 1 9 9")], False),
            ([stat("garbage")], False),
        )
        for stats, alive in cases:
            with mock.patch.object(self.bo, "Path") as path:
                path.return_value.glob.return_value = stats
                self.assertEqual(self.bo._group_has_live_process(123), alive)


def _callback(data, *, photo=None, text=None):
    return SimpleNamespace(
        data=data, answer=mock.AsyncMock(), from_user=SimpleNamespace(id=7),
        message=SimpleNamespace(chat=SimpleNamespace(id=-100), photo=photo, text=text, id=1),
    )


class TestAniListButtons(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import anilist

        self.al = anilist

    @async_test
    async def test_page_button_fetches_the_right_search(self):
        page_btn = inspect.unwrap(self.al.page_btn)
        for media_type, fetcher_name in (("ANIME", "get_anilist"), ("MANGA", "get_manga"),
                                         ("CHARACTER", "get_character"), ("AIRING", "get_airing")):
            with self.subTest(media_type), \
                    _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")), \
                    _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=9)), \
                    _patch_anilist(fetcher_name, mock.AsyncMock(return_value=("pic", "cap", 1))) as fetch, \
                    _patch_anilist("is_sfw_chat", mock.AsyncMock(return_value=False)), \
                    mock.patch.object(self.al, "get_btns", return_value="BTNS") as btns, \
                    mock.patch.object(self.al, "_extract_media_photo_and_caption", return_value=("pic", "cap")), \
                    _patch_anilist("_edit_media_safe", mock.AsyncMock()) as edit:
                cq = _callback(f"page_{media_type}_key_2_True_42")
                await page_btn(None, cq)
                fetch.assert_awaited_once_with("key", 2, auth=True, user=9)
                self.assertNotIn("hide_adult", btns.call_args.kwargs)
                edit.assert_awaited_once_with(cq, "pic", "cap", reply_markup="BTNS",
                                              track_cache=media_type != "CHARACTER")
                cq.answer.assert_awaited_once_with()

    @async_test
    async def test_page_button_hides_adult_pages_and_handles_the_end(self):
        page_btn = inspect.unwrap(self.al.page_btn)
        with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")), \
                _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=9)), \
                _patch_anilist("get_anilist", mock.AsyncMock(side_effect=[("a", "b"), ["x"]])), \
                _patch_anilist("is_sfw_chat", mock.AsyncMock(return_value=True)), \
                _patch_anilist("_is_result_adult", return_value=True), \
                mock.patch.object(self.al, "get_btns", return_value="BTNS") as btns, \
                _patch_anilist("_edit_media_safe", mock.AsyncMock()) as edit:
            cq = _callback("page_ANIME_key_1_False_42")
            await page_btn(None, cq)
            self.assertTrue(btns.call_args.kwargs["hide_adult"])
            self.assertIn(edit.await_args.args[1], self.al.no_pic)
            cq = _callback("page_ANIME_key_9_False_42")
            await page_btn(None, cq)
            cq.answer.assert_awaited_once_with("No more results available!!!", show_alert=True)
        with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value=None)):
            cq = _callback("page_ANIME_key_1_False_42")
            await page_btn(None, cq)
            cq.answer.assert_awaited_once_with(self.al._QUERY_EXPIRED, show_alert=True)

    @async_test
    async def test_favourite_toggle_redraws_media_cards(self):
        fav = inspect.unwrap(self.al.toggle_favourites_btn)
        with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")), \
                _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=9)), \
                mock.patch.object(self.al, "toggle_favourites", mock.AsyncMock(side_effect=["ok", "ok", "err"])), \
                _patch_anilist("_fetch_media_result", mock.AsyncMock(return_value="R")) as fetch, \
                _patch_anilist("_refresh_media_message", mock.AsyncMock()) as refresh:
            await fav(None, _callback("fav_ANIME_5_42"))
            fetch.assert_awaited_once_with("ANIME", 5, None, None, 9, 42)
            await fav(None, _callback("fav_MANGA_5_key_3_42"))
            fetch.assert_awaited_with("MANGA", 5, "key", 3, 9, 42)
            refresh.assert_awaited_with(mock.ANY, "MANGA", "R", "key", 3, 42)
            cq = _callback("fav_CHARACTER_5_key_3_42")
            await fav(None, cq)
            cq.answer.assert_awaited_once_with("Failed to update!!!", show_alert=True)
        with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value=None)):
            cq = _callback("fav_MANGA_5_key_3_42")
            await fav(None, cq)
            cq.answer.assert_awaited_once_with(self.al._QUERY_EXPIRED, show_alert=True)

    @async_test
    async def test_featured_in_pages_and_switch(self):
        featured = inspect.unwrap(self.al.featured_in_switch_btn)
        with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")), \
                mock.patch.object(self.al, "get_featured_in_lists", mock.AsyncMock(
                    side_effect=[(("cap", 40), "pic"), (("cap", 10), "pic"), (False, None)])) as get, \
                _patch_anilist("_edit_media_safe", mock.AsyncMock()) as edit:
            await featured(None, _callback("lscm_9_1_key_2_True_42"))
            get.assert_awaited_with(9, "MAN", page=1)
            rows = [[(b.text, b.callback_data) for b in row] for row in edit.await_args.kwargs["reply_markup"].inline_keyboard]
            self.assertEqual(rows, [
                [("Back", "lscm_9_0_key_2_True_42"), ("Next", "lscm_9_2_key_2_True_42")],
                [("Anime", "lsca_9_0_key_2_True_42")],
                [("Back", "page_CHARACTER_key_2_True_42")],
            ])
            await featured(None, _callback("lsca_9_0_key_2_True_42"))
            rows = [[b.text for b in row] for row in edit.await_args.kwargs["reply_markup"].inline_keyboard]
            self.assertEqual(rows, [["Manga"], ["Back"]])
            cq = _callback("lsca_9_0_key_2_True_42")
            await featured(None, cq)
            cq.answer.assert_awaited_once_with("No Data Available!!!", show_alert=True)

    @async_test
    async def test_staff_view_tabs_and_message_kinds(self):
        staff = {"media_text": "<b>M</b>", "char_text": "C", "caption": "I" * 2000, "image": "img",
                 "id": 3, "is_fav": False, "page_info": None, "siteUrl": None}
        cases = [
            ("media", {"photo": object()}, None, "edit", "<b>M</b>"),
            ("info", {"photo": object()}, {"image": None}, "caption", "I" * 1024),
            ("char", {"text": "t"}, None, "text", "C"),
        ]
        for view, message, override, kind, text in cases:
            with self.subTest(view=view), \
                    _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")), \
                    mock.patch.object(self.al, "_staff_lookup", mock.AsyncMock(
                        return_value=({**staff, **(override or {})}, True))), \
                    _patch_anilist("_edit_media_safe", mock.AsyncMock()) as edit, \
                    mock.patch.object(self.al, "edit_caption_safe", mock.AsyncMock()) as caption, \
                    mock.patch.object(self.al, "edit_text_safe", mock.AsyncMock()) as edit_text:
                cq = _callback("stf", **message)
                self.assertTrue(await self.al._show_staff_view(cq, "key", view, 1, 42))
                called = {"edit": edit, "caption": caption, "text": edit_text}[kind]
                args = called.await_args.args
                self.assertEqual(args[2] if kind == "edit" else args[1], text)
        for lookup, alert in (((None, False), "No data found."),):
            with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")), \
                    mock.patch.object(self.al, "_staff_lookup", mock.AsyncMock(return_value=lookup)):
                cq = _callback("stf")
                self.assertFalse(await self.al._show_staff_view(cq, "key", "info", 1, 42))
                cq.answer.assert_awaited_once_with(alert, show_alert=True)
        with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value=None)):
            cq = _callback("stf")
            self.assertFalse(await self.al._show_staff_view(cq, "key", "info", 1, 42))

    @async_test
    async def test_progress_apply_and_plain_steps(self):
        prog = inspect.unwrap(self.al.progress_btn_cb)
        info = {"type": "ANIME", "progress": 3, "total": 12, "title": "T", "status": "CURRENT"}
        with _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=9)), \
                mock.patch.object(self.al, "update_media_progress", mock.AsyncMock(side_effect=[{"progress": 4}, None])), \
                mock.patch.object(self.al, "_redraw_saved_card", mock.AsyncMock(return_value=False)), \
                mock.patch.object(self.al, "_close_progress_picker", mock.AsyncMock()) as close:
            cq = _callback("progapply_ANIME_5_4_42")
            await prog(None, cq)
            close.assert_awaited_once_with(cq, "Saved: 4")
            cq.answer.assert_awaited_once_with("Saved: 4")
            cq = _callback("progapply_ANIME_5_4_42")
            await prog(None, cq)
            cq.answer.assert_awaited_once_with("Failed to update progress.", show_alert=True)

        with _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=9)), \
                mock.patch.object(self.al, "get_media_progress", mock.AsyncMock(side_effect=[info, None])), \
                mock.patch.object(self.al, "edit_text_safe", mock.AsyncMock()) as edit:
            cq = _callback("prog_ANIME_5_40_42")
            await prog(None, cq)
            cq.answer.assert_awaited_once_with("Pending: 12")  # capped at the episode count
            self.assertIn("12", edit.await_args.args[1])
            cq = _callback("prog_ANIME_5_4_42")
            await prog(None, cq)
            cq.answer.assert_awaited_once_with(self.al._PROGRESS_LOAD_FAILED, show_alert=True)


class TestAniListCommon(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import anilist_common

        self.ac = anilist_common

    async def _search(self, text, media_type, result, sfw_caption=None, sfw=False, adult=False):
        ac = self.ac
        message = SimpleNamespace(text=text, caption=None, chat=SimpleNamespace(id=-100))
        with (
            mock.patch.object(ac, "reply_temp", mock.AsyncMock()) as temp,
            mock.patch.object(ac, "resolve_users", mock.AsyncMock(return_value=(42, 9))),
            mock.patch.object(ac, "_is_user_authorized", mock.AsyncMock(return_value=True)),
            mock.patch.object(ac, "_store_query", mock.AsyncMock(return_value="key")),
            _patch_anilist("get_anilist", mock.AsyncMock(return_value=result)) as anime,
            _patch_anilist("get_airing", mock.AsyncMock(return_value=result)) as airing,
            mock.patch.object(ac, "is_sfw_chat", mock.AsyncMock(return_value=sfw)),
            mock.patch.object(ac, "_is_result_adult", return_value=adult),
            mock.patch.object(ac, "get_btns", return_value="BTNS") as btns,
            mock.patch.object(ac, "_reply_photo_safe", mock.AsyncMock()) as reply,
        ):
            await ac._handle_paginated_media_search(
                message, media_type=media_type, usage_text="usage", sfw_caption=sfw_caption
            )
        return SimpleNamespace(temp=temp, anime=anime, airing=airing, btns=btns, reply=reply)

    @async_test
    async def test_search_usage_no_result_and_card(self):
        calls = await self._search("/anime", "ANIME", None)
        calls.temp.assert_awaited_once_with(mock.ANY, "usage")
        calls = await self._search("/anime x", "ANIME", ["Not found"])
        calls.temp.assert_awaited_once_with(mock.ANY, "Not found")
        calls = await self._search("/anime Frieren", "ANIME", ("pic", ["cap"], 1))
        calls.anime.assert_awaited_once_with("key", 1, auth=True, user=9)
        calls.reply.assert_awaited_once_with(mock.ANY, "pic", "cap", reply_markup="BTNS", track_cache=True)
        calls = await self._search("/airing x", "AIRING", (("pic", "cap"), 1))
        calls.airing.assert_awaited_once()
        self.assertEqual(calls.reply.await_args.args[1:3], ("pic", "cap"))

    @async_test
    async def test_search_hides_adult_results_in_filtered_chats(self):
        calls = await self._search("/anime x", "ANIME", ("pic", ["cap"]), sfw_caption="18+", sfw=True, adult=True)
        self.assertTrue(calls.btns.call_args.kwargs["hide_adult"])
        self.assertEqual(calls.reply.await_args.args[2], "18+")
        calls = await self._search("/anime x", "ANIME", ("pic", ["cap"]), sfw=True, adult=True)
        self.assertEqual(calls.reply.await_args.args[2], "cap")

    async def _edit(self, side_effect, track=True):
        cq = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=-1)),
                             edit_message_media=mock.AsyncMock(side_effect=side_effect))
        with (
            mock.patch.object(self.ac, "_card_spoiler", mock.AsyncMock(return_value=False)),
            mock.patch.object(self.ac, "_track_pic_url") as tracked,
            mock.patch.object(self.ac, "clog", mock.AsyncMock()) as clog,
        ):
            await self.ac._edit_media_safe(cq, "https://img.example/a.jpg", "c" * 2000, track_cache=track,
                                           parse_mode=self.ac.ParseMode.HTML)
        return cq, tracked, clog

    @async_test
    async def test_photo_card_edits_and_fallbacks(self):
        from pyrogram.errors import MessageNotModified

        cq, tracked, clog = await self._edit(None)
        media = cq.edit_message_media.await_args.args[0]
        self.assertEqual((media.media, len(media.caption)), ("https://img.example/a.jpg", 1024))
        tracked.assert_called_once()
        cq, tracked, _ = await self._edit(MessageNotModified())
        tracked.assert_not_called()
        bad_url = self.ac.URL_MEDIA_ERRORS[0]()
        cq, tracked, clog = await self._edit([bad_url, MessageNotModified()])
        self.assertEqual(cq.edit_message_media.await_args.args[0].media, self.ac.failed_pic)
        clog.assert_awaited_once()
        tracked.assert_not_called()


class _GraphQLResponse:
    def __init__(self, status, body=None, retry_after=None):
        self.status = status
        self.headers = {} if retry_after is None else {"Retry-After": retry_after}
        self._body = body

    async def json(self, content_type=None):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class TestAniListGraphQL(unittest.TestCase):
    @async_test
    async def test_retries_once_with_a_bounded_delay_and_sends_the_token(self):
        from anibot.utils import helper

        responses = [_GraphQLResponse(429, retry_after="60"), _GraphQLResponse(200, {"data": {"x": 1}})]
        session = SimpleNamespace(post=mock.MagicMock(side_effect=responses))
        auth_users = mock.AsyncMock()
        auth_users.find_one.return_value = {"token": FAKE_BEARER}
        with (
            mock.patch.object(helper, "get_session", mock.AsyncMock(return_value=session)),
            mock.patch.object(helper, "AUTH_USERS", auth_users),
            mock.patch.object(helper.asyncio, "sleep", mock.AsyncMock()) as sleep,
        ):
            result = await helper.query_anilist_graphql("q", {"a": 1}, auth=True, user="5")
        self.assertEqual(result, {"data": {"x": 1}})
        sleep.assert_awaited_once_with(5)
        self.assertEqual(session.post.call_args.kwargs["headers"]["Authorization"], f"Bearer {FAKE_BEARER}")
        auth_users.find_one.assert_awaited_once_with({"id": 5})

    @async_test
    async def test_second_failure_is_returned_and_no_token_without_auth(self):
        from anibot.utils import helper

        responses = [_GraphQLResponse(503, retry_after="soon"), _GraphQLResponse(503, {"errors": ["down"]})]
        session = SimpleNamespace(post=mock.MagicMock(side_effect=responses))
        with (
            mock.patch.object(helper, "get_session", mock.AsyncMock(return_value=session)),
            mock.patch.object(helper.asyncio, "sleep", mock.AsyncMock()) as sleep,
        ):
            result = await helper.query_anilist_graphql("q", {}, auth=False, user=5)
        self.assertEqual(result, {"errors": ["down"]})
        sleep.assert_awaited_once_with(2)
        self.assertNotIn("Authorization", session.post.call_args.kwargs["headers"])
        self.assertEqual([helper._retry_delay(v) for v in ("0", "3", "9", "x")], [1, 3, 5, 2])


class TestProcessLifecycle(unittest.TestCase):
    @async_test
    async def test_main_shuts_everything_down_even_when_steps_fail(self):
        import anibot.__main__ as entry

        runner = mock.MagicMock(cleanup=mock.AsyncMock(side_effect=RuntimeError("cleanup")))
        user = mock.MagicMock(stop=mock.AsyncMock(side_effect=ConnectionError()))
        with (
            mock.patch.object(entry, "init_db", mock.AsyncMock()),
            mock.patch.object(entry, "_start_oauth_server", mock.AsyncMock(return_value=runner)),
            mock.patch.object(entry.anibot, "start", mock.AsyncMock(), create=True),
            mock.patch.object(entry.anibot, "stop", mock.AsyncMock(side_effect=RuntimeError("stop")), create=True)
            as bot_stop,
            mock.patch.object(entry, "_start_user_client", mock.AsyncMock(return_value=user)),
            mock.patch.object(entry, "start_helper_scheduler"),
            mock.patch.object(entry, "start_livechart_scheduler"),
            mock.patch.object(entry, "stop_helper_scheduler") as stop_helper,
            mock.patch.object(entry, "stop_livechart_scheduler") as stop_feeds,
            mock.patch.object(entry, "idle", mock.AsyncMock(side_effect=KeyboardInterrupt)),
            mock.patch.object(entry, "close_session", mock.AsyncMock(side_effect=RuntimeError("http"))) as close,
            mock.patch.object(entry, "_close_db", side_effect=RuntimeError("db")) as close_db,
            self.assertLogs(entry.logger, "ERROR") as logs,
            self.assertRaises(KeyboardInterrupt),
        ):
            await entry.main()
        stop_helper.assert_called_once()
        stop_feeds.assert_called_once()
        runner.cleanup.assert_awaited_once()
        user.stop.assert_awaited_once()
        bot_stop.assert_awaited_once()
        close.assert_awaited_once()
        close_db.assert_called_once()
        self.assertEqual(len(logs.records), 4)  # the lost user connection is not an error

    @async_test
    async def test_main_skips_what_never_started(self):
        import anibot.__main__ as entry

        with (
            mock.patch.object(entry, "init_db", mock.AsyncMock(side_effect=RuntimeError("no db"))),
            mock.patch.object(entry.anibot, "stop", mock.AsyncMock(), create=True) as bot_stop,
            mock.patch.object(entry, "stop_helper_scheduler"),
            mock.patch.object(entry, "stop_livechart_scheduler"),
            mock.patch.object(entry, "close_session", mock.AsyncMock()),
            mock.patch.object(entry, "_close_db"),
            self.assertRaises(RuntimeError),
        ):
            await entry.main()
        bot_stop.assert_not_awaited()

    def test_restart_updates_requirements_and_closes_handles(self):
        from anibot.utils import misc

        handles = [SimpleNamespace(fd=1), SimpleNamespace(fd=7), SimpleNamespace(fd=8), SimpleNamespace()]
        proc = mock.MagicMock()
        proc.open_files.return_value = handles[:2]
        proc.net_connections.side_effect = misc.psutil.Error()
        with (
            mock.patch.object(misc.subprocess, "run") as run,
            mock.patch.object(misc.psutil, "Process", return_value=proc),
            mock.patch.object(misc.os, "close", side_effect=OSError) as close,
            mock.patch.object(misc.os, "execl") as execl,
        ):
            misc.restart_anibot(update_req=True)
        self.assertEqual(run.call_count, 2)
        close.assert_called_once_with(7)
        self.assertEqual(execl.call_args.args[-2:], ("-m", "anibot"))
        with mock.patch.object(misc.os, "kill") as kill, mock.patch.object(misc.os, "execl") as execl:
            misc.restart_anibot(hard=True)
        kill.assert_called_once()
        execl.assert_not_called()


class _JsonResponse:
    def __init__(self, status=200, body=None, error=None):
        self.status = status
        self._body = body
        self._error = error

    async def json(self, content_type=None):
        if self._error:
            raise self._error
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class TestAnimeQuotes(unittest.TestCase):
    @async_test
    async def test_fetch_quote_shapes(self):
        from anibot.plugins import animequotes

        good = {"data": {"content": " Hi ", "character": {"name": "Rin"}, "anime": {"name": None}}}
        cases = [
            (_JsonResponse(body=good), {"quote": "Hi", "character": "Rin", "anime": "Unknown"}),
            (_JsonResponse(body={"data": {"content": "x", "character": "?", "anime": {"name": "A"}}}),
             {"quote": "x", "character": "Unknown", "anime": "A"}),
            (_JsonResponse(status=429), None),
            (_JsonResponse(error=ValueError()), None),
            (_JsonResponse(body=["not", "a", "dict"]), None),
            (_JsonResponse(body={"data": "nope"}), None),
            (_JsonResponse(body={"data": {"content": "  "}}), None),
        ]
        for response, expected in cases:
            session = SimpleNamespace(get=mock.MagicMock(return_value=response))
            with self.subTest(expected=expected), \
                    mock.patch.object(animequotes, "get_session", mock.AsyncMock(return_value=session)):
                self.assertEqual(await animequotes._fetch_quote(), expected)


class TestProgressAndInitData(unittest.TestCase):
    def test_progress_status_transitions(self):
        from anibot.utils.data_parser import users

        cases = [
            ((None, 12, 0), "CURRENT"),
            (("PLANNING", 12, 0), "PLANNING"),
            (("PLANNING", 12, 3), "CURRENT"),
            (("PAUSED", 12, 3), "PAUSED"),
            (("CURRENT", 12, 12), "COMPLETED"),
            (("CURRENT", 0, 5), "CURRENT"),
            (("REPEATING", None, 99), "REPEATING"),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(users._status_for_progress(*args), expected)

    def test_init_data_user_fields(self):
        from anibot import webapp

        cases = [
            ({"auth_date": "5", "user": '{"id": 7}'}, (5, {"id": 7})),
            ({"user": '{"id": 7}'}, (0, {"id": 7})),
            ({"auth_date": "soon", "user": '{"id": 7}'}, None),
            ({"auth_date": "5", "user": "{not json"}, None),
            ({"auth_date": "5"}, None),
            ({"auth_date": "5", "user": '{"id": "7"}'}, None),
            ({"auth_date": "5", "user": "[7]"}, None),
        ]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                self.assertEqual(webapp._auth_date_and_user(fields), expected)


if __name__ == "__main__":
    unittest.main()
