"""Offline tests for the RSS feed processors (livechartme) and the filler list plugin."""

import inspect
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest import mock

from bs4 import BeautifulSoup
from test_core import async_test  # installs the offline dependency stubs first


def _feed(*items: str) -> BeautifulSoup:
    return BeautifulSoup(f"<rss><channel>{''.join(items)}</channel></rss>", features="xml")


def _mark(feed: BeautifulSoup, index: int) -> dict:
    item = feed.find_all("item")[index]
    return {"_id": str(item.find("title")), "guid": str(item.find("guid"))}


class TestUnseenItems(unittest.TestCase):
    def test_stops_before_title_mark_and_after_guid_mark(self):
        from anibot.plugins import livechartme

        feed = _feed(
            "<item><title>A</title><guid>ga</guid></item>",
            "<item><title>B</title><guid>gb</guid></item>",
            "<item><title>C</title><guid>gc</guid></item>",
        )
        seen = [(item.title.text, marked) for item, marked in livechartme._unseen_items(feed, _mark(feed, 1))]
        self.assertEqual(seen, [("A", False)])
        guid_only = {"_id": "nothing", "guid": _mark(feed, 1)["guid"]}
        seen = [(item.title.text, marked) for item, marked in livechartme._unseen_items(feed, guid_only)]
        self.assertEqual(seen, [("A", False), ("B", True)])
        no_match = {"_id": "nothing"}
        self.assertEqual(len(list(livechartme._unseen_items(feed, no_match))), 3)


class TestEpisodeEntries(unittest.TestCase):
    def test_new_episodes_stop_at_the_mark(self):
        from anibot.plugins import livechartme

        feed = _feed(
            "<item><title>Show A #12</title><guid>https://lc/12</guid></item>",
            "<item><title>Movie B</title><guid></guid></item>",
            "<item><title>Show A #11</title><guid>https://lc/11</guid></item>",
            "<item><title>Old #1</title><guid>https://lc/1</guid></item>",
        )
        self.assertEqual(livechartme._new_episode_entries(feed, _mark(feed, 3)), [
            (["Show A", "12"], "https://lc/12"),
            (["Show A", "11"], "https://lc/11"),
        ])


class TestCrunchyroll(unittest.TestCase):
    ITEMS = (
        ("<item><title>Photo news</title><link>https://cr.example/a</link><guid>ga</guid>"
        "<description>&lt;p&gt;Big &lt;b&gt;news&lt;/b&gt;&lt;/p&gt;</description>"
        '<enclosure url="https://img.example/a.jpg" type="image/jpeg"/></item>'),
        "<item><title>Text news</title><guid>https://cr.example/b</guid></item>",
        "<item><title>No url</title><link>ftp://x</link></item>",
        "<item><title>Old</title><guid>https://cr.example/old</guid></item>",
    )

    def test_entry_cleans_description_and_picks_http_url(self):
        from anibot.plugins import livechartme

        item = _feed(self.ITEMS[0]).find("item")
        body, url, image = livechartme._crunchyroll_entry(item, item.title, item.link, item.guid)
        self.assertEqual(body, "**Photo news**\n\nBig news")
        self.assertEqual((url, image), ("https://cr.example/a", "https://img.example/a.jpg"))

        long_item = _feed(
            f"<item><title>T</title><link>https://x</link><description>{'y' * 400}</description></item>"
        ).find("item")
        body, _, image = livechartme._crunchyroll_entry(long_item, long_item.title, long_item.link, None)
        self.assertEqual(body, f"**T**\n\n{'y' * 347}...")
        self.assertEqual(image, "")

        for xml in ("<item><title>T</title></item>", "<item><title></title><link>https://x</link></item>"):
            item = _feed(xml).find("item")
            self.assertIsNone(livechartme._crunchyroll_entry(item, item.title, item.link, item.guid))
        item = _feed(self.ITEMS[2]).find("item")
        self.assertIsNone(livechartme._crunchyroll_entry(item, item.title, item.link, item.guid))

    @async_test
    async def test_process_splits_photo_and_text_items_and_moves_the_seed(self):
        from anibot.plugins import livechartme

        feed = _feed(*self.ITEMS)
        with (
            mock.patch.object(livechartme, "_last_seen_mark", mock.AsyncMock(return_value=_mark(feed, 3))),
            mock.patch.object(livechartme, "_broadcast_photo_headlines", mock.AsyncMock()) as photos,
            mock.patch.object(livechartme, "_broadcast_text_feed", mock.AsyncMock()) as texts,
            mock.patch.object(livechartme, "_update_seed", mock.AsyncMock()) as seed,
        ):
            await livechartme._process_crunchyroll(feed)
        self.assertEqual(photos.await_args.kwargs["headlines"], [{
            "image_url": "https://img.example/a.jpg",
            "caption": "**Photo news**\n\nBig news",
            "info_url": "https://cr.example/a",
            "source_url": None,
        }])
        self.assertEqual(texts.await_args.args[1], [("**Text news**\n\n#Crunchyroll", "https://cr.example/b")])
        seed.assert_awaited_once_with(livechartme.CRUNCHY_TITLE_COLL, feed)

    @async_test
    async def test_process_does_nothing_without_a_mark_or_new_items(self):
        from anibot.plugins import livechartme

        feed = _feed(*self.ITEMS)
        for mark in (None, _mark(feed, 0)):
            with (
                mock.patch.object(livechartme, "_last_seen_mark", mock.AsyncMock(return_value=mark)),
                mock.patch.object(livechartme, "_broadcast_text_feed", mock.AsyncMock()) as texts,
                mock.patch.object(livechartme, "_update_seed", mock.AsyncMock()) as seed,
            ):
                await livechartme._process_crunchyroll(feed)
            texts.assert_not_awaited()
            seed.assert_not_awaited()

    @async_test
    async def test_process_logs_parse_errors(self):
        from anibot.plugins import livechartme

        feed = _feed(*self.ITEMS)
        with (
            mock.patch.object(livechartme, "_last_seen_mark", mock.AsyncMock(return_value={"_id": "x"})),
            mock.patch.object(livechartme, "_crunchyroll_entry", side_effect=ValueError),
            mock.patch.object(livechartme, "clog", mock.AsyncMock()) as clog,
            mock.patch.object(livechartme, "_update_seed", mock.AsyncMock()) as seed,
        ):
            await livechartme._process_crunchyroll(feed)
        clog.assert_awaited_once()
        seed.assert_not_awaited()


class TestHeadlineCollectors(unittest.TestCase):
    @async_test
    async def test_livechart_marks_an_edited_item_as_updated(self):
        from anibot.plugins import livechartme

        feed = _feed(
            "<item><title>New</title><guid>https://lc/1</guid><link>https://src/1</link>"
            '<enclosure url="https://img/1.jpg"/></item>',
            "<item><title>No image</title><guid>https://lc/2</guid><link>https://src/2</link></item>",
            "<item><title>Edited</title><guid>https://lc/3</guid><link>https://src/3</link>"
            '<enclosure url="https://img/3.jpg"/></item>',
            "<item><title>Older</title><guid>https://lc/4</guid><link>https://src/4</link>"
            '<enclosure url="https://img/4.jpg"/></item>',
        )
        mark = {"_id": "gone", "guid": _mark(feed, 2)["guid"]}
        with mock.patch.object(livechartme, "_last_seen_mark", mock.AsyncMock(return_value=mark)):
            headlines = await livechartme._collect_livechart_headlines(feed)
        self.assertEqual(headlines, [
            {"image_url": "https://img/1.jpg", "caption": "New",
             "info_url": "https://lc/1", "source_url": "https://src/1"},
            {"image_url": "https://img/3.jpg", "caption": "**[UPDATED]** Edited",
             "info_url": "https://lc/3", "source_url": "https://src/3"},
        ])
        with mock.patch.object(livechartme, "_last_seen_mark", mock.AsyncMock(return_value=None)):
            self.assertEqual(await livechartme._collect_livechart_headlines(feed), [])

    @async_test
    async def test_livechart_skips_items_with_empty_urls(self):
        from anibot.plugins import livechartme

        feed = _feed(
            "<item><title>T</title><guid></guid><link>https://src</link>"
            '<enclosure url="https://img.jpg"/></item>',
        )
        with mock.patch.object(livechartme, "_last_seen_mark", mock.AsyncMock(return_value={"_id": "x"})):
            self.assertEqual(await livechartme._collect_livechart_headlines(feed), [])

    @async_test
    async def test_mal_keeps_plain_description_text(self):
        from anibot.plugins import livechartme

        feed = _feed(
            "<item><title>News</title><guid>https://mal/1</guid>"
            "<description>&lt;b&gt;Bold&lt;/b&gt; text</description>"
            '<media:thumbnail xmlns:media="http://search.yahoo.com/mrss/" url="https://img/1.jpg"/></item>',
            "<item><title>No thumb</title><guid>https://mal/2</guid><description>d</description></item>",
            "<item><title>Seen</title><guid>https://mal/3</guid></item>",
        )
        with mock.patch.object(livechartme, "_last_seen_mark", mock.AsyncMock(return_value=_mark(feed, 2))):
            headlines = await livechartme._collect_mal_headlines(feed)
        self.assertEqual(headlines, [{
            "image_url": "https://img/1.jpg", "caption": "**News**\n\nBold text",
            "info_url": "https://mal/1", "source_url": None,
        }])

    @async_test
    async def test_collectors_log_parse_errors(self):
        from anibot.plugins import livechartme

        feed = _feed("<item><title>T</title></item>")
        for collect, helper in (
            (livechartme._collect_livechart_headlines, "_livechart_headline"),
            (livechartme._collect_mal_headlines, "_mal_headline"),
        ):
            with (
                mock.patch.object(livechartme, "_last_seen_mark", mock.AsyncMock(return_value={"_id": "x"})),
                mock.patch.object(livechartme, helper, side_effect=ValueError),
                mock.patch.object(livechartme, "clog", mock.AsyncMock()) as clog,
            ):
                self.assertEqual(await collect(feed), [])
            clog.assert_awaited_once()


class TestPhotoBroadcast(unittest.TestCase):
    @async_test
    async def test_sends_each_item_to_live_groups_and_skips_dead_ones(self):
        from anibot.plugins import livechartme

        grps = mock.MagicMock()
        grps.find_one = mock.AsyncMock(return_value={"_id": -1})
        grps.find.return_value.__aiter__.return_value = [{"_id": -1}, {"_id": -2}]
        headlines = [
            {"image_url": "https://img/1.jpg", "caption": "one", "info_url": "https://i/1", "source_url": None},
            {"image_url": "file:///etc/passwd", "caption": "two", "info_url": "https://i/2",
             "source_url": "https://s/2"},
        ]
        calls = []

        async def fake_send(send, _coll, chat_id, _tag, _topics):
            calls.append((chat_id, send.keywords["photo_source"], send.keywords["caption"]))
            return chat_id == -2  # the second group turns out dead

        stream = BytesIO(b"img")
        with (
            mock.patch.object(livechartme, "_load_topic_ids", mock.AsyncMock(return_value={})),
            mock.patch.object(livechartme, "_send_with_topic_retry", fake_send),
            mock.patch.object(livechartme, "pic_dl", mock.AsyncMock(side_effect=[stream, None])),
            mock.patch.object(livechartme.asyncio, "sleep", mock.AsyncMock()),
        ):
            await livechartme._broadcast_photo_headlines(grps, headlines, "#Tag", "LOG", "LINK", preload_bytes=True)
        self.assertEqual(calls, [
            (-1, stream, "one\n\n#Tag"),
            (-2, stream, "one\n\n#Tag"),
            (-1, livechartme.failed_pic, "two\n\n#Tag"),
        ])
        self.assertTrue(stream.closed)
        self.assertEqual(livechartme._ACTIVE_TOPIC_MAPS, [])

    @async_test
    async def test_skips_when_nothing_to_send(self):
        from anibot.plugins import livechartme

        grps = mock.MagicMock()
        grps.find_one = mock.AsyncMock(return_value=None)
        with mock.patch.object(livechartme, "_load_topic_ids", mock.AsyncMock()) as load:
            await livechartme._broadcast_photo_headlines(grps, [{"image_url": ""}], "#T", "L", "LL")
            await livechartme._broadcast_photo_headlines(grps, [], "#T", "L", "LL")
        load.assert_not_awaited()


class _Chunks:
    def __init__(self, chunks):
        self._parts = chunks

    async def iter_chunked(self, _size):
        for chunk in self._parts:
            yield chunk


class _Response:
    def __init__(self, status=200, chunks=(b"data",), length=None):
        self.status = status
        self.content_length = length
        self.content = _Chunks(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class TestPicDownload(unittest.TestCase):
    @staticmethod
    def _session(response):
        return SimpleNamespace(get=mock.MagicMock(return_value=response))

    @async_test
    async def test_downloads_into_a_named_buffer(self):
        from anibot.plugins import livechartme

        session = self._session(_Response(chunks=(b"ab", b"cd")))
        with mock.patch.object(livechartme, "get_session", mock.AsyncMock(return_value=session)):
            stream = await livechartme.pic_dl("https://img.example/pic.webp")
        self.assertEqual(stream.getvalue(), b"abcd")
        self.assertEqual(stream.name, "pic.webp.jpg")

    @async_test
    async def test_rejects_bad_urls_statuses_sizes_and_errors(self):
        import aiohttp

        from anibot.plugins import livechartme

        big = livechartme._PIC_DL_MAX_BYTES + 1
        cases = {
            "status": _Response(status=404),
            "declared size": _Response(length=big),
            "streamed size": _Response(chunks=(b"x" * big,)),
            "empty": _Response(chunks=()),
        }
        for name, response in cases.items():
            with self.subTest(name), mock.patch.object(
                livechartme, "get_session", mock.AsyncMock(return_value=self._session(response))
            ):
                self.assertIsNone(await livechartme.pic_dl("https://img.example/a.jpg"))
        with mock.patch.object(livechartme, "get_session", mock.AsyncMock(side_effect=aiohttp.ClientError)):
            self.assertIsNone(await livechartme.pic_dl("https://img.example/a.jpg"))
        self.assertIsNone(await livechartme.pic_dl("file:///etc/passwd"))


class TestFillerButton(unittest.TestCase):
    def setUp(self):
        from anibot.plugins import animefillerslist

        self.plugin = animefillerslist
        self.handler = inspect.unwrap(animefillerslist.filler_btn)
        self.cq = mock.MagicMock()
        self.cq.answer = mock.AsyncMock()
        animefillerslist.FILLERS.clear()

    async def _press(self, data, cached=None, parsed=None, parse_error=None):
        self.cq.data = data
        with (
            mock.patch.object(self.plugin, "cache_get", mock.AsyncMock(return_value=cached)),
            mock.patch.object(self.plugin, "parse_filler", mock.AsyncMock(return_value=parsed,
                                                                          side_effect=parse_error)) as parse,
            mock.patch.object(self.plugin.rich, "edit_rich", mock.AsyncMock()) as edit,
        ):
            await self.handler(None, self.cq)
        return parse, edit

    @async_test
    async def test_indexed_entry_from_the_shared_cache(self):
        parse, edit = await self._press("fill_k_1_42", cached=[["s0", "Zero"], ["s1", "One"]], parsed={})
        parse.assert_awaited_once_with("s1")
        self.assertIn("One", edit.await_args.args[2])
        self.assertEqual(self.plugin.FILLERS["k"], [["s0", "Zero"], ["s1", "One"]])
        self.cq.answer.assert_awaited_once_with()

    @async_test
    async def test_legacy_entry(self):
        self.plugin.FILLERS["k"] = ["slug", "Title"]
        parse, _ = await self._press("fill_k_42", parsed={})
        parse.assert_awaited_once_with("slug")

    @async_test
    async def test_errors_answer_with_an_alert(self):
        import aiohttp

        cases = [
            ("fill_k", None, None, "Invalid callback data."),
            ("fill_k_0_42", None, None, "Query expired, please search again."),
            ("fill_k_9_42", [["s", "t"]], None, "Invalid selection."),
            ("fill_k_x_42", [["s", "t"]], None, "Invalid selection."),
            ("fill_k_42", [1, 2, 3], None, "Query expired, please search again."),
            ("fill_k_0_42", [["s", "t"]], aiohttp.ClientError(), "Could not fetch filler details right now."),
        ]
        for data, cached, error, alert in cases:
            with self.subTest(data=data, cached=cached):
                self.plugin.FILLERS.clear()
                self.cq.answer.reset_mock()
                _, edit = await self._press(data, cached=cached, parse_error=error)
                self.cq.answer.assert_awaited_once_with(alert, show_alert=True)
                edit.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
