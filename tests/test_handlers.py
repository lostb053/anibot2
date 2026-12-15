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


if __name__ == "__main__":
    unittest.main()
