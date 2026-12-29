"""Synthetic cut, text and audio acceptance. No account or network."""

import json
import tempfile
import unittest
from pathlib import Path

from yt2llm import media, viewing
from yt2llm.server import server


def fixture(path):
    path.mkdir()
    media.media_command(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=black:size=960x540:rate=16:d=2,drawtext=text='SPACE 274':fontcolor=white:fontsize=80:x=200:y=180",
            "-f",
            "lavfi",
            "-i",
            "color=white:size=960x540:rate=16:d=2,drawtext=text='MOON 628':fontcolor=black:fontsize=80:x=200:y=180",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=460:duration=2,apad=pad_dur=2",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-map",
            "2:a",
            "-threads",
            "2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(path / "video.mp4"),
        ]
    )
    (path / "en.srt").write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nLanding\n\n2\n00:00:02,000 --> 00:00:04,000\nMoonwalk\n",
        encoding="utf-8",
    )


class ExtensionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "db"
        self.app = server(self.root, self.state)
        self.video = "local:demo"

    async def call(self, name, **args):
        args.setdefault("video", self.video)
        value = await self.app.call_tool(name, args)
        if isinstance(value, tuple):
            return value[1]
        return json.loads(value[0].text)

    async def test_shots(self):
        fixture(self.root / "demo")
        data = await self.call("scene_changes", seconds=4)
        self.assertEqual([c["at"] for c in data["cuts"]], [2])
        result = await self.call("watch_next", start=0, smart=True, frames=6, seconds=4, audio=False)
        self.assertEqual(result["cuts_s"], [2])
        self.assertEqual([r["pts_s"] for r in result["frame_times"]], [1, 3])
        self.assertEqual((await self.call("video_coverage"))["frame_count"], 2)
        result = await self.call("watch_next", start=0, smart=True, frames=6, seconds=1, save=False)
        self.assertEqual(len(result["frame_times"]), 1)
        self.assertTrue(result["next_args"]["smart"])
        self.assertFalse(result["next_args"]["save"])
        self.assertEqual((await self.call("video_coverage"))["frame_count"], 2)

    async def test_ocr_index_timeline(self):
        fixture(self.root / "demo")
        data = await self.call(
            "scan_text", start=2, seconds=2, step=1, keyword="628", region=[0.1, 0.2, 1, 0.8]
        )
        self.assertEqual(data["ocr"][0]["at"], 2)
        self.assertIn("628", data["ocr"][0]["lines"][0]["text"])
        for _ in range(2):
            report = await self.call("index_video", seconds=4, language="en", step=1)
            self.assertEqual(report["counts"]["cut"], 1)
            self.assertIsNone(report["next_start"])
        hits = await self.call("search_video", keyword="moon", kind="ocr")
        self.assertEqual([r["start"] for r in hits["items"]], [2, 3])
        self.assertEqual(len((await self.call("search_video", kind="subtitle"))["items"]), 2)
        rows = await self.call("video_timeline", seconds=4, step=2)
        self.assertTrue(any(r["kind"] == "cut" for r in rows["bins"][1]["items"]))
        self.assertFalse(any(r["kind"] == "cut" for r in rows["bins"][0]["items"]))
        self.assertEqual((await self.call("get_progress"))["revision"], 0)
        self.assertGreater((await self.call("clear_index"))["removed"], 0)
        self.assertFalse((await self.call("search_video"))["items"])

    async def test_features(self):
        fixture(self.root / "demo")
        sound = (await self.call("audio_features", start=1, seconds=3))["audio"]
        self.assertTrue(-30 < sound["peak_dbfs"] < 0)
        self.assertEqual(sound["levels"][0]["start_s"], 1)
        self.assertEqual(sound["events"][-1]["kind"], "quiet")
        self.assertAlmostEqual(sound["events"][-1]["at"], 2, delta=0.11)

    async def test_spectrogram(self):
        fixture(self.root / "demo")
        blocks = await self.app.call_tool("audio_features", {"video": self.video, "chart": True})
        self.assertEqual([b.type for b in blocks], ["text", "image"])
        self.assertEqual(blocks[-1].mimeType, "image/png")
        self.assertIn("events", json.loads(blocks[0].text)["audio"])

    async def test_invalid_arguments(self):
        for tool, kwargs in [
            ("scan_text", {"step": 0.2, "seconds": 30}),
            ("scan_text", {"region": [0, 0, 2, 3]}),
            ("audio_features", {"remote": True}),
            ("scene_changes", {"hz": 40}),
            ("index_video", {"language": "../"}),
            ("video_timeline", {"step": 0}),
            ("search_memory", {"limit": 99}),
        ]:
            with self.assertRaisesRegex(Exception, "检查|24|在线|最多"):
                await self.call(tool, **kwargs)

    async def test_shelf_and_links(self):
        await self.call("video_shelf", action="save", title="Test space", tags=["mars", "mars"])
        await self.call("video_shelf", action="favorite")
        saved = await self.call("video_shelf", status="favorite", keyword="MARS")
        self.assertEqual(saved["items"][0]["tags"], ["mars"])
        added = await self.call("edit_memory", action="add", start=1.4, text="看火星")
        ident = added["note_id"]
        await self.call("edit_memory", action="link", note_id=ident, memory_id="self:fixture")
        self.app = server(self.root, self.state)
        data = await self.call("search_memory", video="", memory_id="self:fixture", keyword="space 火星")
        self.assertEqual(data["items"][0]["start"], 1.4)
        self.assertEqual((await self.call("video_memory"))["notes"]["items"][0]["note_id"], ident)
        with self.assertRaisesRegex(Exception, "检查"):
            await self.call("edit_memory", action="delete", video="local:other", note_id=ident)
        await self.call("edit_memory", action="update", text="修改", note_id=ident)
        await self.call("edit_memory", action="unlink", note_id=ident)
        self.assertEqual((await self.call("search_video", kind="note"))["items"][0]["text"], "修改")
        self.assertFalse((await self.call("search_memory", memory_id="self:fixture"))["items"])
        await self.call("video_shelf", action="remove")
        self.assertTrue((await self.call("search_memory"))["items"])
        await self.call("edit_memory", action="delete", note_id=ident)
        self.assertFalse((await self.call("search_memory"))["items"])
        self.assertEqual(viewing.Progress(self.state).read(), [])
