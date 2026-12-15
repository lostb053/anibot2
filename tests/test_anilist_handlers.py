"""Offline tests for AniList photo-card fallbacks and GraphQL retry/auth boundaries."""

import unittest
from types import SimpleNamespace
from unittest import mock

from test_core import (  # installs the offline dependency stubs first
    FAKE_BEARER,
    _patch_helper,
    async_test,
)


class TestAniListMediaEdits(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import anilist_common

        self.ac = anilist_common

    async def _edit(self, side_effect, track=True):
        cq = SimpleNamespace(
            message=SimpleNamespace(chat=SimpleNamespace(id=-1)),
            edit_message_media=mock.AsyncMock(side_effect=side_effect),
        )
        with (
            mock.patch.object(self.ac, "_card_spoiler", mock.AsyncMock(return_value=False)),
            mock.patch.object(self.ac, "_track_pic_url") as tracked,
            mock.patch.object(self.ac, "clog", mock.AsyncMock()) as clog,
        ):
            await self.ac._edit_media_safe(
                cq,
                "https://img.example/a.jpg",
                "c" * 2000,
                track_cache=track,
                parse_mode=self.ac.ParseMode.HTML,
            )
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
