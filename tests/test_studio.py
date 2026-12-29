import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from mcp.types import AudioContent, CallToolResult

from yt2llm import studio


class StudioTests(unittest.TestCase):
    @patch.dict(os.environ, {"YT2LLM_API_KEY": "secret-demo"}, clear=True)
    def test_health_and_mcp(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = studio.application(root, root / "state", "version1")
            asyncio.run(self.verify(app))

    async def verify(self, app):
        async with (app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=studio.URL, timeout=3) as client):
            status = await client.get("/health")
            self.assertTrue(status.json()["api_key"])
            self.assertNotIn("secret-demo", status.text)
            self.assertEqual(status.json()["release"], "version1")
            wrong = await client.get("/mcp", headers={"Host": "wrong.invalid"})
            self.assertEqual(wrong.status_code, 421)
            tools = await studio.rpc(client, "", {})
            self.assertEqual(len(tools), 27)
            self.assertIn("watch_next", tools)
            self.assertNotIn("upload", " ".join(tools))
            result = await studio.rpc(client, "get_progress", {})
            self.assertFalse(result.isError)
            self.assertEqual(studio.extract(result)[0], {"recent": []})

    def test_private_files(self):
        with TemporaryDirectory() as tmp, patch.object(studio, "DATA", Path(tmp)):
            audio = AudioContent(type="audio", mimeType="audio/wav", data="UklGRg==")
            saved = studio.extract(CallToolResult(content=[audio]))
            file = Path(saved[0]["path"])
            self.assertEqual(file.read_bytes(), b"RIFF")
            self.assertEqual(file.parent.stat().st_mode & 0o077, 0)
