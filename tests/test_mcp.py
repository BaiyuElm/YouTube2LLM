import asyncio
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from yt2llm.demo import demo


class ProtocolTests(unittest.TestCase):
    def test_read_only_stdio(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            demo(root / "sample")
            (root / "link").symlink_to(root / "sample", target_is_directory=True)
            asyncio.run(self.probe(root))

    async def probe(self, root):
        proc = StdioServerParameters(command=sys.executable,
            args=["-m", "yt2llm", "serve", "--root", str(root)])
        async with (
            asyncio.timeout(45),
            stdio_client(proc) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = await session.list_tools()
            self.assertEqual({t.name for t in tools.tools}, {
                "youtube_info", "youtube_feed", "youtube_search", "youtube_details",
                "youtube_open", "youtube_channel", "youtube_captions",
                "youtube_comments", "review_episode", "read_local_media", "read_subtitles"})
            for name in ["../sample", "link"]:
                blocked = await session.call_tool("review_episode", {"episode": name})
                self.assertTrue(blocked.isError)
            result = await session.call_tool("read_local_media", {
                "episode": "sample", "seconds": 0.5, "frames": 1, "audio": True})
            self.assertFalse(result.isError, str(result.content)[:250])
            self.assertEqual([c.type for c in result.content], ["text", "text", "image", "text", "audio"])
            self.assertEqual(json.loads(result.content[0].text)["audio"]["status"], "silent")
            result = await session.call_tool("read_subtitles", {
                "episode": "sample", "language": "ja", "keyword": "ニレ"})
            self.assertFalse(result.isError)
            self.assertIn("ニレ", result.content[0].text)
