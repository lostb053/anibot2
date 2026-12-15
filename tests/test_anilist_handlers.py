"""Offline tests for the AniList button handlers, shared AniList helpers and the GraphQL retry."""

import inspect
import unittest
from types import SimpleNamespace
from unittest import mock

from test_core import (  # installs the offline dependency stubs first
    FAKE_BEARER,
    _patch_anilist,
    _patch_helper,
    async_test,
)


def _callback(data, *, photo=None, text=None):
    return SimpleNamespace(
        data=data, answer=mock.AsyncMock(), from_user=SimpleNamespace(id=7),
        message=SimpleNamespace(chat=SimpleNamespace(id=-100), photo=photo, text=text, id=1),
    )


class TestAniListButtons(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import (
            anilist,
            anilist_info,
            anilist_progress,
            anilist_staff,
            anilist_user,
        )

        self.al = anilist
        self.al_info = anilist_info
        self.al_progress = anilist_progress
        self.al_staff = anilist_staff
        self.al_user = anilist_user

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
        fav = inspect.unwrap(self.al_user.toggle_favourites_btn)
        with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")), \
                _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=9)), \
                mock.patch.object(self.al_user, "toggle_favourites", mock.AsyncMock(side_effect=["ok", "ok", "err"])), \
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
        featured = inspect.unwrap(self.al_info.featured_in_switch_btn)
        with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")), \
                mock.patch.object(self.al_info, "get_featured_in_lists", mock.AsyncMock(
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
                    mock.patch.object(self.al_staff, "_staff_lookup", mock.AsyncMock(
                        return_value=({**staff, **(override or {})}, True))), \
                    _patch_anilist("_edit_media_safe", mock.AsyncMock()) as edit, \
                    mock.patch.object(self.al_staff, "edit_caption_safe", mock.AsyncMock()) as caption, \
                    mock.patch.object(self.al_staff, "edit_text_safe", mock.AsyncMock()) as edit_text:
                cq = _callback("stf", **message)
                self.assertTrue(await self.al_staff._show_staff_view(cq, "key", view, 1, 42))
                called = {"edit": edit, "caption": caption, "text": edit_text}[kind]
                args = called.await_args.args
                self.assertEqual(args[2] if kind == "edit" else args[1], text)
        for lookup, alert in (((None, False), "No data found."),):
            with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value="q")), \
                    mock.patch.object(self.al_staff, "_staff_lookup", mock.AsyncMock(return_value=lookup)):
                cq = _callback("stf")
                self.assertFalse(await self.al_staff._show_staff_view(cq, "key", "info", 1, 42))
                cq.answer.assert_awaited_once_with(alert, show_alert=True)
        with _patch_anilist("_ensure_cached_query", mock.AsyncMock(return_value=None)):
            cq = _callback("stf")
            self.assertFalse(await self.al_staff._show_staff_view(cq, "key", "info", 1, 42))

    @async_test
    async def test_progress_apply_and_plain_steps(self):
        prog = inspect.unwrap(self.al_progress.progress_btn_cb)
        info = {"type": "ANIME", "progress": 3, "total": 12, "title": "T", "status": "CURRENT"}
        with _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=9)), \
                mock.patch.object(self.al_progress, "update_media_progress", mock.AsyncMock(side_effect=[{"progress": 4}, None])), \
                mock.patch.object(self.al_progress, "_redraw_saved_card", mock.AsyncMock(return_value=False)), \
                mock.patch.object(self.al_progress, "_close_progress_picker", mock.AsyncMock()) as close:
            cq = _callback("progapply_ANIME_5_4_42")
            await prog(None, cq)
            close.assert_awaited_once_with(cq, "Saved: 4")
            cq.answer.assert_awaited_once_with("Saved: 4")
            cq = _callback("progapply_ANIME_5_4_42")
            await prog(None, cq)
            cq.answer.assert_awaited_once_with("Failed to update progress.", show_alert=True)

        with _patch_anilist("_resolve_auth_user", mock.AsyncMock(return_value=9)), \
                mock.patch.object(self.al_progress, "get_media_progress", mock.AsyncMock(side_effect=[info, None])), \
                mock.patch.object(self.al_progress, "edit_text_safe", mock.AsyncMock()) as edit:
            cq = _callback("prog_ANIME_5_40_42")
            await prog(None, cq)
            cq.answer.assert_awaited_once_with("Pending: 12")  # capped at the episode count
            self.assertIn("12", edit.await_args.args[1])
            cq = _callback("prog_ANIME_5_4_42")
            await prog(None, cq)
            cq.answer.assert_awaited_once_with(self.al_progress._PROGRESS_LOAD_FAILED, show_alert=True)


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
            _patch_helper("get_session", mock.AsyncMock(return_value=session)),
            _patch_helper("AUTH_USERS", auth_users),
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
            _patch_helper("get_session", mock.AsyncMock(return_value=session)),
            mock.patch.object(helper.asyncio, "sleep", mock.AsyncMock()) as sleep,
        ):
            result = await helper.query_anilist_graphql("q", {}, auth=False, user=5)
        self.assertEqual(result, {"errors": ["down"]})
        sleep.assert_awaited_once_with(2)
        self.assertNotIn("Authorization", session.post.call_args.kwargs["headers"])
        self.assertEqual([helper._retry_delay(v) for v in ("0", "3", "9", "x")], [1, 3, 5, 2])


if __name__ == "__main__":
    unittest.main()
