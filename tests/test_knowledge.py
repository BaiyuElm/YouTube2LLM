"""Offline acceptance: real npm server, simulated downloader, generated local media."""
import asyncio
import json
import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from yt2llm import knowledge, viewing
from yt2llm.server import server

VID = "Fixture1234"
PROJECT = Path(__file__).resolve().parents[1]

# Runs in a temporary PATH only. No network, no cookies and no credentials.
FIXTURE = """#!/usr/bin/python3
import json, os, sys, subprocess
from pathlib import Path
args = sys.argv[1:]
assert not any(k.startswith(("YT2LLM_", "YOUTUBE_MCP_COOKIES")) for k in os.environ)
if "--version" in args:
    print("2026.12.12")
elif "-j" in args:
    print(json.dumps(dict(id="Fixture1234", title="Synthetic", channel="Test", duration=4)))
elif "--download-sections" in args:
    out = Path(args[args.index("-o")+1].replace("%(ext)s", "mp4"))
    start,end = args[args.index("--download-sections")+1][1:].split("-")
    assert start.endswith("02.000") and end.endswith("04.000")
    subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i","testsrc2=s=320x180:r=25",
                    "-f","lavfi","-i","sine=frequency=420","-t","2","-c:v","libx264","-threads","2",
                    "-c:a","aac",str(out)],check=True)
    print(json.dumps(dict(title="Synthetic", filepath=str(out))))
else:
    sys.exit(1)
"""


class KnowledgeTests(unittest.TestCase):
    def test_optional(self):
        with TemporaryDirectory() as tmp:
            api = knowledge.Knowledge(tmp)
            self.assertFalse(api.installed())
            with self.assertRaises(ValueError):
                api.params()

    def test_no_credential_forwarding(self):
        with (TemporaryDirectory() as tmp, patch.dict(os.environ, {"YT2LLM_API_KEY": "private-value"}),
              patch.object(knowledge.Knowledge, "installed", return_value=True)):
            api = knowledge.Knowledge(tmp)
            params = api.params()
            self.assertNotIn("YT2LLM_API_KEY", params.env)
            self.assertEqual(params.env["HOME"], str(api.home))
            self.assertNotIn("private-value", str(params))

    @unittest.skipUnless(knowledge.Knowledge(PROJECT).installed(), "requires Studio Knowledge package")
    def test_real_upstream(self):
        with TemporaryDirectory() as tmp:
            asyncio.run(self.run_case(Path(tmp)))

    async def run_case(self, root):
        api = knowledge.Knowledge(PROJECT)
        api.home = root / "private/knowledge"
        tools = await api.describe()
        self.assertTrue({"get_transcript", "extract_frames", "extract_audio_clip",
                         "search_library", "extract_clip"} <= set(tools["tools"]))
        await api.call("save_to_library", {"videoId": VID, "title": "Fixture",
                                           "content": "Synthetic studio check"})
        item = await api.call("get_library_item", {"videoId": VID})
        self.assertIn("Synthetic studio check", item.structuredContent["summary"])
        saved_bin = api.bin
        api.bin = root / "fixture"
        api.bin.mkdir()
        (api.bin / "node").symlink_to(saved_bin / "node")
        fake = api.bin / "yt-dlp"
        fake.write_text(FIXTURE)
        fake.chmod(0o700)
        folder = api.home / ".youtube-knowledge/transcripts"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{VID}.zh.json").write_text(json.dumps({
            "version": 2, "videoId": VID, "language": "zh",
            "fetchedAt": datetime.now(UTC).isoformat(),
            "segments": [{"start": 2.1, "end": 3.2, "text": "测试音"}]}))
        state = root / "progress"
        app = server(root, state, api)
        p = viewing.Progress(state)
        args = {"video": VID, "start": 2, "seconds": 2, "frames": 2, "language": "zh"}
        blocks = await app.call_tool("knowledge_watch", args)
        self.assertEqual([b.type for b in blocks],
                         ["text", "text", "image", "text", "image", "text", "audio"])
        report = json.loads(blocks[0].text)
        self.assertEqual(report["cues"][0]["text"], "测试音")
        self.assertEqual(blocks[1].text, "jpeg @ 2.480s")
        self.assertEqual(report["frame_times"][0], {"pts_s": 2.48, "requested_s": [2.5]})
        self.assertEqual(report["audio"]["samples"], 32000)
        self.assertEqual(blocks[-2].text, "wav @ 2.000s")
        self.assertNotEqual(blocks[2].data, blocks[4].data)
        self.assertEqual(report["timeline"][0]["cue_indices"], [0])
        self.assertEqual(report["timeline"][0]["audio_index"], 0)
        self.assertEqual(report["timeline"][1]["cue_indices"], [])
        self.assertEqual(report["audio"]["levels"][0]["start_s"], 2)
        cov = report["progress"]["coverage"]
        self.assertEqual(cov["frame_windows"]["gaps_s"], [[0, 2]])
        self.assertEqual(cov["audio"]["ranges_s"], [[2, 4]])
        self.assertEqual(cov["subtitle_cues"]["ranges_s"], [[2.1, 3.2]])
        self.assertTrue(p.current(VID)["done"])
        self.assertEqual(p.current(VID)["position"], 4)
        self.assertFalse(list(api.home.glob("tmp*/video.mp4")))
        fake.write_text(FIXTURE.replace('"-c:a","aac"', '"-an"'))
        before = p.current(VID)
        muted = await app.call_tool("knowledge_watch", {**args, "save": False})
        self.assertEqual([b.type for b in muted], ["text", "text", "image", "text", "image"])
        muted_report = json.loads(muted[0].text)
        self.assertEqual(muted_report["audio"]["status"], "no_audio")
        self.assertEqual(muted_report["cues"], report["cues"])
        self.assertEqual(p.current(VID), before)
        with self.assertRaises(ValueError):
            await knowledge.watch(api, p, VID, 0, 31, 1, True, "", True, list)
        self.assertEqual(p.current(VID)["position"], 4)
