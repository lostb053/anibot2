"""Offline tests for command and button handlers that the core suite leaves uncovered."""

import inspect
import unittest
from types import SimpleNamespace
from unittest import mock

from test_core import async_test  # installs the offline dependency stubs first


class TestReverseSearch(unittest.TestCase):
    ENTRY = {"anilist": {"id": 21, "title": {"romaji": "OP"}, "isAdult": False}, "similarity": 0.9,
             "episode": 5, "video": "https://v.example/clip.mp4"}

    def setUp(self):
        from anibot.plugins import tracemoepy

        self.tm = tracemoepy
        self.handler = inspect.unwrap(tracemoepy.reverse_search_cmd)
        self.status = mock.MagicMock()
        self.status.edit_text = mock.AsyncMock()
        self.status.delete = mock.AsyncMock()
        self.message = mock.MagicMock()
        self.message.reply_text = mock.AsyncMock(return_value=self.status)
        self.message.chat.id = -100
        self.message.from_user.id = 42

    def _patches(self, searched, rich_sent=False, send_error=None):
        tm = self.tm
        return (
            mock.patch.object(tm, "_search_replied_media", mock.AsyncMock(return_value=searched)),
            mock.patch.object(tm, "_is_blocked_nsfw", mock.AsyncMock(return_value=False)),
            mock.patch.object(tm, "_match_spoiler", mock.AsyncMock(return_value=False)),
            mock.patch.object(tm, "_cache_trace_results", mock.AsyncMock(return_value="key")),
            mock.patch.object(tm, "_send_trace_rich", mock.AsyncMock(return_value=rich_sent, side_effect=send_error)),
            mock.patch.object(tm, "_send_trace_result", mock.AsyncMock()),
            mock.patch.object(tm, "_report_trace_failure", mock.AsyncMock()),
            mock.patch.object(tm.asyncio, "sleep", mock.AsyncMock()),
        )

    async def _run(self, searched, **kwargs):
        patches = self._patches(searched, **kwargs)
        mocks = [p.start() for p in patches]
        try:
            await self.handler(None, self.message)
        finally:
            for p in patches:
                p.stop()
        return dict(zip(("search", "blocked", "spoil", "cache", "rich", "plain", "failure", "sleep"), mocks))

    @async_test
    async def test_asks_for_a_reply(self):
        self.message.reply_to_message = None
        mocks = await self._run(None)
        self.status.edit_text.assert_awaited_once_with("Reply to some media !")
        self.status.delete.assert_awaited_once()
        mocks["search"].assert_not_awaited()

    @async_test
    async def test_stops_when_search_gave_up_or_found_nothing(self):
        mocks = await self._run(None)
        mocks["cache"].assert_not_awaited()
        mocks = await self._run(([], []))
        self.status.edit_text.assert_awaited_with("No matching anime scene found!!!")
        mocks["cache"].assert_not_awaited()

    @async_test
    async def test_falls_back_to_a_plain_reply_with_the_frame_label(self):
        mocks = await self._run(([[self.ENTRY], [self.ENTRY]], ["f1", None]))
        caption, preview, blocked, markup = mocks["plain"].await_args.args[1:]
        self.assertTrue(caption.startswith(f"**{self.tm._FRAME_ORDINALS[0]}**\n\n**Title**: OP"))
        self.assertEqual((preview, blocked), ("https://v.example/clip.mp4", False))
        self.assertIn("tracech_0_1_key_42", [b.callback_data for row in markup.inline_keyboard for b in row])
        self.status.delete.assert_awaited_once()

    @async_test
    async def test_rich_reply_and_send_failure(self):
        mocks = await self._run(([[self.ENTRY]], [None]), rich_sent=True)
        mocks["plain"].assert_not_awaited()
        self.status.delete.assert_awaited_once()
        mocks = await self._run(([[self.ENTRY]], [None]), send_error=RuntimeError("boom"))
        mocks["failure"].assert_awaited_once()


class TestTraceButton(unittest.TestCase):
    ENTRY = TestReverseSearch.ENTRY

    def setUp(self):
        from anibot.plugins import tracemoepy

        self.tm = tracemoepy
        self.handler = inspect.unwrap(tracemoepy.tracemoe_btn)

    def _cq(self, data):
        return SimpleNamespace(
            data=data, message=SimpleNamespace(chat=SimpleNamespace(id=-100)),
            answer=mock.AsyncMock(), edit_message_media=mock.AsyncMock(),
        )

    @async_test
    async def test_alerts(self):
        cases = [
            ("tracech_x", None, "Invalid callback data."),
            ("tracech_0_0_key_42", None, "Query Expired!!!\nCreate new one"),
            ("tracech_a_0_key_42", [[self.ENTRY]], "Invalid page."),
            ("tracech_0_3_key_42", [[self.ENTRY]], "No more frames available."),
            ("tracech_5_0_key_42", [[self.ENTRY]], "No more results available."),
            ("tracech_1_key_42", {"result": [self.ENTRY]}, "No more results available."),
        ]
        for data, cached, alert in cases:
            with self.subTest(data=data):
                cq = self._cq(data)
                with mock.patch.object(self.tm, "_load_trace_cache", mock.AsyncMock(return_value=cached)):
                    await self.handler(None, cq)
                cq.answer.assert_awaited_once_with(alert, show_alert=True)

    @async_test
    async def test_rich_card_is_redrawn_with_the_frame(self):
        cq = self._cq("tracech_1_0_key_42")
        cached = [[self.ENTRY, self.ENTRY], [self.ENTRY]]
        with (
            mock.patch.object(self.tm, "_load_trace_cache", mock.AsyncMock(return_value=cached)),
            mock.patch.object(self.tm, "_is_blocked_nsfw", mock.AsyncMock(return_value=False)),
            mock.patch.object(self.tm, "_match_spoiler", mock.AsyncMock(return_value=True)),
            mock.patch.object(self.tm.rich, "is_rich", return_value=True),
            mock.patch.object(self.tm, "_load_frame_ids", mock.AsyncMock(return_value=["fid", None])),
            mock.patch.object(self.tm, "_edit_trace_rich", mock.AsyncMock()) as edit,
        ):
            await self.handler(None, cq)
        _, layouts, caption, markup, media = edit.await_args.args
        self.assertIn("Match 2 of 2", layouts[0])
        self.assertIsNotNone(media)
        self.assertTrue(caption.startswith(f"**{self.tm._FRAME_ORDINALS[0]}**"))
        callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn("tracech_0_0_key_42", callbacks)
        self.assertIn("tracech_0_1_key_42", callbacks)
        cq.answer.assert_awaited_once_with()


class TestExtractFrames(unittest.TestCase):
    def setUp(self):
        import tempfile

        from anibot.utils import frames

        self.frames = frames
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.status = mock.MagicMock()
        self.status.edit_text = mock.AsyncMock()
        self.video = SimpleNamespace(video=object(), animation=None, sticker=None)

    def _downloaded(self):
        import os

        path = os.path.join(self.tmp.name, "clip.mp4")
        with open(path, "wb") as fh:
            fh.write(b"v")
        return path

    def _shots(self, good_ts):
        """take_screen_shot stand-in that writes a frame only at the timestamps in good_ts."""

        async def shot(_video, ts, out_jpg):
            if ts in good_ts:
                with open(out_jpg, "wb") as fh:
                    fh.write(b"jpg")

        return shot

    async def _extract(self, duration, good_ts, replied=None):
        import os

        video = self._downloaded()
        with (
            mock.patch.object(self.frames, "DOWN_PATH", self.tmp.name),
            mock.patch.object(self.frames, "_download_video", mock.AsyncMock(return_value=video)),
            mock.patch.object(self.frames, "probe_duration", mock.AsyncMock(return_value=duration)),
            mock.patch.object(self.frames, "take_screen_shot", self._shots(good_ts)),
        ):
            result = await self.frames.extract_frames(None, None, self.status, replied or self.video)
        self.assertFalse(os.path.exists(video))
        return result

    @async_test
    async def test_static_media_gives_one_image(self):
        replied = SimpleNamespace(video=None, animation=None, sticker=SimpleNamespace(is_video=False))
        for single, expected in (("img.jpg", ["img.jpg"]), (None, [])):
            with mock.patch.object(self.frames, "media_to_image", mock.AsyncMock(return_value=single)):
                self.assertEqual(await self.frames.extract_frames(None, None, self.status, replied), expected)

    @async_test
    async def test_failed_download(self):
        with mock.patch.object(self.frames, "_download_video", mock.AsyncMock(return_value=None)):
            self.assertEqual(await self.frames.extract_frames(None, None, self.status, self.video), [])

    @async_test
    async def test_video_frames_and_first_frame_fallback(self):
        self.assertEqual(len(await self._extract(3.0, {0.0, 1.0, 2.0, 2.9})), 4)
        self.assertEqual(len(await self._extract(0.5, {0.0})), 1)  # midpoint gave nothing
        self.status.edit_text.assert_not_awaited()
        self.assertEqual(await self._extract(0.5, set()), [])
        self.status.edit_text.assert_awaited_once_with("Failed to extract image frames from media.")

    @async_test
    async def test_a_failing_screenshot_leaves_no_files(self):
        import os

        async def shot(_video, ts, out_jpg):
            if ts > 0:
                raise RuntimeError("ffmpeg died")
            with open(out_jpg, "wb") as fh:
                fh.write(b"jpg")

        video = self._downloaded()
        with (
            mock.patch.object(self.frames, "DOWN_PATH", self.tmp.name),
            mock.patch.object(self.frames, "_download_video", mock.AsyncMock(return_value=video)),
            mock.patch.object(self.frames, "probe_duration", mock.AsyncMock(return_value=3.0)),
            mock.patch.object(self.frames, "take_screen_shot", shot),
            self.assertRaises(RuntimeError),
        ):
            await self.frames.extract_frames(None, None, self.status, self.video)
        self.assertEqual(os.listdir(self.tmp.name), [])


SAUCE_PAYLOAD = {
    "header": {"short_remaining": 3, "long_remaining": 90},
    "results": [
        {"header": {"similarity": "92.1", "index_name": "Pixiv", "thumbnail": "https://t.example/1.jpg"},
         "data": {"title": "Art", "ext_urls": ["https://a.example"]}},
        {"header": {"similarity": "80"}, "data": {"title": "Other"}},
    ],
}


class TestSauceCommand(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import saucenao

        self.sn = saucenao
        self.handler = inspect.unwrap(saucenao.sauce_cmd)
        self.status = mock.MagicMock()
        self.status.edit_text = mock.AsyncMock()
        self.status.delete = mock.AsyncMock()
        self.message = mock.MagicMock()
        self.message.reply_text = mock.AsyncMock(return_value=self.status)
        self.message.reply_photo = mock.AsyncMock()
        self.message.chat.id = -100
        self.message.from_user.id = 42

    async def _run(self, frames=("f.jpg",), searched=([SAUCE_PAYLOAD], ["fid"], None), rich_sent=False,
                   key="KEY"):
        sn = self.sn
        with (
            mock.patch.object(sn, "SAUCENAO_API_KEY", "key"),
            mock.patch.object(sn, "extract_frames", mock.AsyncMock(return_value=list(frames))),
            mock.patch.object(sn, "_search_sauce_frames", mock.AsyncMock(
                return_value=(searched[0], ["f.jpg"] * len(searched[0]), searched[2]))),
            mock.patch.object(sn, "upload_frames", mock.AsyncMock(return_value=searched[1])),
            mock.patch.object(sn, "_remove_files") as remove,
            mock.patch.object(sn, "rand_key", return_value=key),
            mock.patch.object(sn, "cache_set", mock.AsyncMock()) as cache_set,
            mock.patch.object(sn, "_reply_sauce_rich", mock.AsyncMock(return_value=rich_sent)),
            mock.patch.object(sn, "nsfw_spoiler", mock.AsyncMock(return_value=False)),
        ):
            await self.handler(None, self.message)
        return remove, cache_set

    @async_test
    async def test_needs_api_key_and_a_reply(self):
        with mock.patch.object(self.sn, "SAUCENAO_API_KEY", ""):
            await self.handler(None, self.message)
        self.message.reply_text.assert_awaited_once_with("SAUCENAO_API_KEY is not configured.")
        self.message.reply_to_message = None
        with mock.patch.object(self.sn, "SAUCENAO_API_KEY", "key"):
            await self.handler(None, self.message)
        self.assertIn("Reply to an image", self.message.reply_text.await_args.args[0])

    @async_test
    async def test_no_frames_or_no_match(self):
        _, cache_set = await self._run(frames=())
        cache_set.assert_not_awaited()
        _, cache_set = await self._run(searched=([], [], {"header": {"message": "limit"}}))
        self.status.edit_text.assert_awaited_once_with("SauceNAO error: limit")
        cache_set.assert_not_awaited()

    @async_test
    async def test_caches_results_and_replies_with_the_thumbnail(self):
        remove, cache_set = await self._run()
        remove.assert_called_once_with(["f.jpg"])
        self.assertEqual(self.sn.SAUCE_CACHE["KEY"], [SAUCE_PAYLOAD])
        self.assertEqual(self.sn.SAUCE_FRAMES["KEY"], ["fid"])
        self.assertEqual([c.args[0] for c in cache_set.await_args_list], ["sauce:KEY", "sauce_frames:KEY"])
        self.status.delete.assert_awaited_once()
        self.assertEqual(self.message.reply_photo.await_args.args[0], "https://t.example/1.jpg")

    @async_test
    async def test_rich_reply_and_thumbnail_fallback(self):
        await self._run(rich_sent=True, searched=([SAUCE_PAYLOAD], [None], None), key="K2")
        self.message.reply_photo.assert_not_awaited()
        self.assertNotIn("K2", self.sn.SAUCE_FRAMES)
        self.message.reply_photo.side_effect = self.sn.URL_MEDIA_ERRORS[0]()
        self.message.reply_text.reset_mock()
        await self._run()
        self.assertIn("**Title:** `Art`", self.message.reply_text.await_args.args[0])


class TestSauceButton(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import saucenao

        self.sn = saucenao
        self.handler = inspect.unwrap(saucenao.sauce_cb)

    def _cq(self, data, photo=True):
        return SimpleNamespace(
            data=data, message=SimpleNamespace(photo=object() if photo else None, chat=SimpleNamespace(id=-1)),
            answer=mock.AsyncMock(), edit_message_media=mock.AsyncMock(), edit_message_text=mock.AsyncMock(),
        )

    @async_test
    async def test_alerts(self):
        cases = [
            ("sauce_x", "Invalid callback data."),
            ("sauce_0_0_gone_42", "Query expired, please search again."),
            ("sauce_a_0_key_42", "Invalid pagination state."),
            ("sauce_0_4_key_42", "No more frames available."),
            ("sauce_9_0_key_42", "No more results available."),
        ]
        for data, alert in cases:
            with self.subTest(data=data), mock.patch.dict(self.sn.SAUCE_CACHE, {"key": [SAUCE_PAYLOAD]}), \
                    mock.patch.object(self.sn, "cache_get", mock.AsyncMock(return_value=None)):
                cq = self._cq(data)
                await self.handler(None, cq)
                cq.answer.assert_awaited_once_with(alert, show_alert=True)

    async def _press(self, cq, is_rich=False, rich_ok=True):
        sn = self.sn
        with (
            mock.patch.dict(sn.SAUCE_CACHE, {"key": [SAUCE_PAYLOAD]}),
            mock.patch.object(sn, "nsfw_spoiler", mock.AsyncMock(return_value=True)),
            mock.patch.object(sn.rich, "is_rich", return_value=is_rich),
            mock.patch.object(sn, "_load_sauce_frames", mock.AsyncMock(return_value=None)),
            mock.patch.object(sn.rich, "try_edit_rich", mock.AsyncMock(return_value=rich_ok)) as try_edit,
            mock.patch.object(sn.rich, "edit_rich", mock.AsyncMock()) as edit_rich,
        ):
            await self.handler(None, cq)
        cq.answer.assert_awaited_once_with()
        return try_edit, edit_rich

    @async_test
    async def test_photo_text_and_rich_cards(self):
        cq = self._cq("sauce_1_0_key_42")
        await self._press(cq)
        media = cq.edit_message_media.await_args.args[0]
        self.assertEqual(media.media, self.sn.failed_pic)  # match 2 has no thumbnail
        self.assertIn("`Other`", media.caption)

        cq = self._cq("sauce_0_key_42", photo=False)
        await self._press(cq)
        self.assertIn("`Art`", cq.edit_message_text.await_args.args[0])

        cq = self._cq("sauce_0_0_key_42")
        try_edit, edit_rich = await self._press(cq, is_rich=True)
        try_edit.assert_awaited_once()
        edit_rich.assert_not_awaited()
        cq = self._cq("sauce_0_0_key_42")
        _, edit_rich = await self._press(cq, is_rich=True, rich_ok=False)
        self.assertEqual(edit_rich.await_args.kwargs["disable_preview"], True)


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


if __name__ == "__main__":
    unittest.main()
