"""Short synthetic clips, no credentials or project data."""
import asyncio
import io
import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from yt2llm import media, viewing
from yt2llm.server import server


def fixture(folder, audio=True, still=False):
    folder.mkdir()
    source = "color=blue:s=320x180:r=16" if still else "testsrc2=s=320x180:r=16"
    args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=460:sample_rate=48000", "-c:a", "aac"]
    media.media_command([*args, "-t", "2", "-c:v", "libx264", "-threads", "2", str(folder / "video.mp4")])
    (folder / "en.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nFirst\n\n2\n00:00:01,000 --> 00:00:02,000\nSecond\n",
        encoding="utf-8")


class SamplingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name) / "bundles"
        cls.root.mkdir()
        cls.av = cls.root / "av"
        cls.mute = cls.root / "mute"
        fixture(cls.av)
        fixture(cls.mute, False, True)

    def test_wav_header_and_last_frame(self):
        for start, seconds, expected in [(0, 2, 32000), (1.5, 4, 8000), (1.99, 1, 160)]:
            samples = media.sample(self.av, start, seconds, 2, True)
            self.assertEqual(samples.audio["status"], "available")
            raw = samples[-1][2]
            self.assertEqual(int.from_bytes(raw[4:8], "little"), len(raw) - 8)
            self.assertEqual(int.from_bytes(raw[40:44], "little"), expected * 2)
            with wave.open(io.BytesIO(raw)) as audio:
                self.assertEqual(audio.getparams()[:4], (1, 2, 16000, expected))
                self.assertEqual(len(audio.readframes(expected)), 2 * expected)
        self.assertEqual([s[0] for s in samples], ["jpeg", "wav"])
        self.assertEqual(samples.frame_times, [{"pts_s": 1.9375, "requested_s": [1.9925, 1.9975]}])

    def test_no_audio_track_and_still_frames(self):
        samples = media.sample(self.mute, 0, 2, 2, True)
        self.assertEqual(samples.audio["status"], "no_audio")
        self.assertEqual([s[1] for s in samples], [0.5, 1.5])
        self.assertEqual(samples[0][2], samples[1][2])
        self.assertEqual(media.sample(self.mute, 0, 1, 1, False).audio["status"], "not_requested")
        self.assertFalse(media.sample(self.mute, 0, 1, 0, True).can_advance)

    def test_no_audio_and_decode_error_through_mcp(self):
        with tempfile.TemporaryDirectory() as state:
            asyncio.run(self.verify(Path(state)))

    async def verify(self, state):
        app = server(self.root, state)
        progress = viewing.Progress(state)
        args = {"video": "local:mute", "seconds": 2, "frames": 2, "audio": True, "language": "en"}
        for tool, options in [("read_local_media", {"episode": "mute", "seconds": 2, "frames": 2, "audio": True}),
                              ("watch_next", {**args, "save": False})]:
            blocks = await app.call_tool(tool, options)
            self.assertEqual([b.type for b in blocks], ["text", "text", "image", "text", "image"])
            report = json.loads(blocks[0].text)
            self.assertEqual(report["audio"]["status"], "no_audio")
        self.assertEqual(len(report["cues"]), 2)
        blocks = await app.call_tool("watch_next", {**args, "frames": 0})
        self.assertEqual(len(blocks), 1)
        self.assertFalse(json.loads(blocks[0].text)["saved"])

        original = media.media_command

        def fail_audio(command):
            if "s16le" in command:
                raise ValueError("fixture decoder error")
            return original(command)

        with patch.object(media, "media_command", side_effect=fail_audio):
            blocks = await app.call_tool("watch_next", {**args, "video": "local:av"})
        report = json.loads(blocks[0].text)
        self.assertEqual(report["audio"]["status"], "error")
        self.assertFalse(report["done"] or report["saved"])
        self.assertEqual(len(report["cues"]), 2)
        self.assertEqual(sum(b.type == "image" for b in blocks), 2)
        self.assertEqual(progress.read(), [])

    def test_pcm_alignment(self):
        for data in (b"", b"\0", b"\x10\x20\x30"):
            with self.assertRaises(ValueError):
                media.encode_wav(data)
        self.assertEqual(len(media.encode_wav(b"\0\0")), 46)
