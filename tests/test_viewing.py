import asyncio
import base64
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from yt2llm import viewing, youtube
from yt2llm.demo import demo
from yt2llm.media import media_command

VID = "jNQXAC9IVRw"


class ApiTests(unittest.TestCase):
    def test_timestamp(self):
        for url, t in [(VID, None), ("https://youtu.be/" + VID + "?t=2h3m4s", 7384),
                       (f"youtube.com/watch?v={VID}#t=31", 31),
                       (f"youtube.com/embed/{VID}?start=0", 0)]:
            self.assertEqual(viewing.reference(url), (VID, "yt-" + VID, t))
        for url in ["local:../video", "local:", f"youtu.be/{VID}?t=a",
                    f"youtu.be/{VID}?t=1&start=2"]:
            with self.assertRaises(ValueError):
                viewing.reference(url)

    @patch.dict(os.environ, {"YT2LLM_API_KEY": "example"}, clear=True)
    def test_channel_captions(self):
        def handle(req):
            self.assertNotIn("example", str(req.url))
            if req.url.path.endswith("/channels"):
                self.assertEqual(req.url.params["forHandle"], "@Elm")
                self.assertEqual(req.headers["X-Goog-Api-Key"], "example")
                return httpx.Response(200, json={"items": [{"id": "UC" + "q"*22,
                    "snippet": {"title": "Elm"},
                    "contentDetails": {"relatedPlaylists": {"uploads": "UU"}}}]})
            if req.url.path.endswith("/captions"):
                return httpx.Response(200, json={"items": [{"id": "test_12-",
                    "snippet": {"videoId": VID, "language": "zh"}}]})
            self.assertEqual(req.headers["Authorization"], "Bearer temporary")
            self.assertEqual(req.url.params["tfmt"], "srt")
            return httpx.Response(200, content=(
                "1\n00:00:00,000 --> 00:00:02,000\n第一句\n\n"
                "2\n00:00:01,000 --> 00:00:03,000\n第二句\n").encode())

        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            self.assertEqual(youtube.public("channel", "@Elm", client=client)["items"][0]["uploads"], "UU")
            self.assertEqual(youtube.captions(VID, client=client)["tracks"][0]["language"], "zh")
            with self.assertRaisesRegex(ValueError, "OAuth"):
                youtube.captions(VID, "test_12-", client=client)
            os.environ["YT2LLM_CAPTION_TOKEN"] = "temporary"
            with self.assertRaises(ValueError):
                youtube.captions(VID, "../other", client=client)
            result = youtube.captions(VID, "test_12-", 2, 1, "二", client=client)
            self.assertEqual(result["cues"], [{"start_ms": 1000, "end_ms": 3000, "text": "第二句"}])

    @patch.dict(os.environ, {"YT2LLM_API_KEY": "example"}, clear=True)
    def test_disabled_comments(self):
        reply = {"error": {"errors": [{"reason": "commentsDisabled"}], "message": "example"}}
        transport = httpx.MockTransport(lambda req: httpx.Response(403, json=reply))
        with httpx.Client(transport=transport) as c, self.assertRaisesRegex(
                ValueError, "^YouTube HTTP 403 commentsDisabled$"):
            youtube.public("comments", VID, client=c)

    @patch.dict(os.environ, {"YT2LLM_API_KEY": "private\nvalue"}, clear=True)
    def test_credential_error_redacted(self):
        with self.assertRaisesRegex(ValueError, "^请检查观看服务凭据格式$"):
            youtube.public("search", "demo")


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "bundles"
        self.root.mkdir()
        self.state = Path(temp.name) / "state"
        self.progress = viewing.Progress(self.state)

    def test_reopen_conflict(self):
        self.assertEqual(self.progress.current(VID)["revision"], 0)
        saved = self.progress.save(VID, 12.5, False, 0)
        other = viewing.Progress(self.state)
        self.assertEqual(other.current(VID)["position"], 12.5)
        with self.assertRaises(ValueError):
            self.progress.save(VID, 13, False, 0)
        for bad in [float("nan"), float("inf"), -1]:
            with self.assertRaises(ValueError):
                other.save(VID, bad, False, None)
        self.assertEqual(other.read()[0]["revision"], saved["revision"])
        self.assertEqual(viewing.locate(self.root, VID, other)["start"], 12.5)

    def test_forget_one(self):
        first = self.progress.save(VID, 17, False, 0)
        self.progress.save("local:demo", 3, False, 0)
        self.progress.forget(VID, first["revision"])
        self.assertEqual([r["video"] for r in self.progress.read()], ["local:demo"])
        self.progress.save(VID, 2, False, 0)
        with self.assertRaises(ValueError):
            self.progress.forget(VID, first["revision"])
        self.assertEqual(self.progress.current(VID)["position"], 2)

    def test_unpaired(self):
        result = viewing.watch(self.root, self.progress, VID, 30, 2, 3, True, "", True, list)
        self.assertIn("&t=30s", json.loads(result[0])["player"])
        self.assertEqual(self.progress.read(), [])

    def test_decode_error_does_not_advance(self):
        root = self.root / "sample"
        demo(root)
        for opts in [(9, ""), (1, "de")]:
            with self.assertRaises(ValueError):
                viewing.watch(self.root, self.progress, "local:sample", None, 2, opts[0],
                              True, opts[1], True, list)
        self.assertEqual(self.progress.read(), [])

    def test_stdio_watch_and_resume(self):
        path = self.root / ("yt-" + VID)
        demo(path)
        # Synthetic test tone so an empty WAV or silence fails the assertion.
        media_command(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25",
                       "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000",
                       "-t", "4", "-c:v", "libx264", "-threads", "2", "-c:a", "aac",
                       "-y", str(path / "video.mp4")])
        asyncio.run(self.session(False))
        asyncio.run(self.session(True))

    async def session(self, resume):
        proc = StdioServerParameters(command=sys.executable, args=[
            "-m", "yt2llm", "serve", "--root", str(self.root), "--progress-dir", str(self.state)])
        async with (
            asyncio.timeout(45),
            stdio_client(proc) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            args = {"video": VID, "seconds": 2, "frames": 2, "language": "zh"}
            if not resume:
                preview = await session.call_tool("watch_next", {**args, "save": False})
                self.assertFalse(preview.isError)
                self.assertEqual(self.progress.read(), [])
            result = await session.call_tool("watch_next", args)
            self.assertFalse(result.isError, str(result.content)[:240])
            self.assertEqual([c.type for c in result.content],
                             ["text", "text", "image", "text", "image", "text", "audio"])
            report = json.loads(result.content[0].text)
            self.assertEqual(report["start"], 2 if resume else 0)
            self.assertEqual(report["done"], resume)
            self.assertEqual(report["cues"][0]["start_ms"], 2000 if resume else 200)
            self.assertNotEqual(result.content[2].data, result.content[4].data)
            wav = base64.b64decode(result.content[-1].data)
            self.assertTrue(wav.startswith(b"RIFF"))
            self.assertGreater(len(set(wav[128:])), 50)
            self.assertEqual(self.progress.current(VID)["position"], 4 if resume else 2)
            if resume:
                end = await session.call_tool("watch_next", args)
                self.assertFalse(json.loads(end.content[0].text)["saved"])
                reset = await session.call_tool("set_progress", {"video": VID, "position": 0})
                self.assertFalse(reset.isError)
                self.assertEqual(self.progress.current(VID)["position"], 0)
