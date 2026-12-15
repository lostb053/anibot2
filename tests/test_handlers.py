"""Offline tests for media frame extraction and temporary-file cleanup."""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_core import async_test  # installs the offline dependency stubs first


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

    @staticmethod
    def _shots(good_ts):
        """take_screen_shot stand-in that writes a frame only at the timestamps in good_ts."""

        async def shot(_video, ts, out_jpg):
            if ts in good_ts:
                Path(out_jpg).write_bytes(b"jpg")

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
            Path(out_jpg).write_bytes(b"jpg")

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


if __name__ == "__main__":
    unittest.main()
