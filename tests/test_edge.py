import asyncio
import base64
import hashlib
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx

from yt2llm import authorization as auth
from yt2llm import edge, studio


class EdgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = auth.Grants(self.root)
        self.up = studio.server(self.root).streamable_http_app()
        app = edge.application(self.root, None, httpx.ASGITransport(app=self.up))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=auth.ORIGIN)
        self.addAsyncCleanup(self.client.aclose)
        self.verifier = "p" * 50
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("=")
        )
        self.params = {
            "client_id": auth.CLIENT,
            "state": "state",
            "scope": auth.SCOPE,
            "resource": auth.RESOURCE,
            "code_challenge": challenge,
            "response_type": "code",
            "code_challenge_method": "S256",
            "redirect_uri": auth.CALLBACK,
        }

    async def redeem(self):
        self.store.issue("pair", "sample", 1200, auth.GRANT)
        page = await self.client.get("/youtube/authorize", params=self.params)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["referrer-policy"], "same-origin")
        nonce = re.search('name="nonce" value="([^"]+)"', page.text)[1]
        data = {"nonce": nonce, "pair": "sample"}
        post = self.client.post
        self.assertEqual((await post("/youtube/consent", data=data)).status_code, 403)
        null = await post("/youtube/consent", data=data, headers={"Origin": "null"})
        self.assertEqual(null.status_code, 403)
        headers = {"Origin": auth.ORIGIN}
        bad = await post("/youtube/consent", data={**data, "pair": "wrong"}, headers=headers)
        self.assertEqual(bad.status_code, 403)
        result = await post("/youtube/consent", data=data, headers=headers)
        self.assertEqual(result.status_code, 303)
        self.assertIsNone(self.store.read("pair", "sample"))
        target = result.headers["location"]
        self.assertEqual(target.split("?")[0], auth.CALLBACK)
        query = parse_qs(urlsplit(target).query)
        self.assertEqual(query["iss"], [auth.ISSUER])
        self.assertEqual(query["state"], ["state"])
        return {
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "client_id": auth.CLIENT,
            "resource": auth.RESOURCE,
            "redirect_uri": auth.CALLBACK,
            "code_verifier": self.verifier,
        }

    async def test_discovery(self):
        unauth = await self.client.post("/youtube/mcp")
        self.assertEqual(unauth.status_code, 401)
        self.assertIn(auth.ORIGIN + auth.META, unauth.headers["www-authenticate"])
        self.assertEqual((await self.client.get(auth.META)).json()["resource"], auth.RESOURCE)
        config = (await self.client.get("/.well-known/oauth-authorization-server/youtube")).json()
        self.assertEqual(config["issuer"], auth.ISSUER)
        self.assertEqual(config["code_challenge_methods_supported"], ["S256"])
        for path in ("/health", "/mcp", "/youtube/health"):
            self.assertEqual((await self.client.get(path)).status_code, 404)
        for name in ("redirect_uri", "client_id", "resource", "scope", "code_challenge_method"):
            res = await self.client.get("/youtube/authorize", params={**self.params, name: "wrong"})
            self.assertEqual(res.status_code, 400)

    async def test_pkce(self):
        data = await self.redeem()
        data["code_verifier"] = "q" * 50
        result = await self.client.post("/youtube/token", data=data)
        self.assertEqual(result.status_code, 400)
        self.assertNotIn("access_token", result.json())

    async def test_oauth_to_real_mcp(self):
        async with self.up.router.lifespan_context(self.up):
            await self.mcp_flow()

    async def test_rotation_survives_restart_and_one_concurrent_use(self):
        first = await self.client.post("/youtube/token", data=await self.redeem())
        previous = first.json()["refresh_token"]
        ready = threading.Barrier(2)

        def attempt():
            async def send():
                app = edge.application(self.root, None)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=auth.ORIGIN) as c:
                    ready.wait(timeout=8)
                    response = await c.post("/youtube/token", data={
                        "grant_type": "refresh_token", "client_id": auth.CLIENT, "refresh_token": previous})
                    return response.status_code
            return asyncio.run(send())

        outcomes = await asyncio.gather(asyncio.to_thread(attempt), asyncio.to_thread(attempt))
        self.assertEqual(sorted(outcomes), [200, 400])

    async def test_unexpected_catalog_never_passes_through(self):
        self.store.issue("access", "fixture", 60, auth.GRANT)
        for mime, raw in [("text/event-stream", b"data: hidden"), ("application/json", b"hidden"),
                          ("application/json", b'{"jsonrpc":"2.0","result":{"tools":"hidden"}}')]:
            mock = httpx.MockTransport(lambda req, mime=mime, raw=raw:
                                       httpx.Response(200, headers={"content-type": mime}, content=raw))
            adapter = edge.application(self.root, None, mock)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=adapter), base_url=auth.ORIGIN) as c:
                r = await c.post("/youtube/mcp", headers={"Authorization": "Bearer fixture"},
                                 json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(r.status_code, 502)
                self.assertNotIn("hidden", r.text)

    async def test_complete_web_catalog(self):
        backend = AsyncMock()
        backend.describe.return_value = {
            "version": "3.1.1", "count": 3, "tools": ["get_transcript", "delete_video", "get_video_info"]}
        self.up = studio.server(self.root, self.root / "progress", backend).streamable_http_app()
        app = edge.application(self.root, None, httpx.ASGITransport(app=self.up))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=auth.ORIGIN)
        self.addAsyncCleanup(self.client.aclose)
        async with self.up.router.lifespan_context(self.up):
            await self.mcp_flow(full=True)

    async def mcp_flow(self, full=False):
        data = await self.redeem()
        post = self.client.post
        self.assertEqual(
            (await post("/youtube/token", data={**data, "resource": "wrong"})).status_code, 400
        )
        result = await post("/youtube/token", data=data)
        self.assertEqual(result.status_code, 200, result.json().get("error"))
        self.assertEqual((await post("/youtube/token", data=data)).status_code, 400)
        token = result.json()
        refresh = {
            "client_id": auth.CLIENT,
            "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
        }
        renewed = await post("/youtube/token", data=refresh)
        self.assertEqual(renewed.status_code, 200)
        self.assertNotEqual(renewed.json()["refresh_token"], token["refresh_token"])
        self.assertEqual((await post("/youtube/token", data=refresh)).status_code, 400)
        self.client.headers.update(
            {
                "Authorization": "Bearer " + renewed.json()["access_token"],
                "Accept": "application/json, text/event-stream",
            }
        )
        init = {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }

        async def rpc(method, params):
            return await post(
                "/youtube/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            )

        probe = await rpc("server/discover", {})
        self.assertEqual(probe.status_code, 200)
        self.assertEqual(probe.json()["error"]["code"], -32601)
        result = await rpc("initialize", init)
        self.assertEqual(result.json()["result"]["serverInfo"]["name"], "YouTube2LLM")
        self.client.headers["MCP-Protocol-Version"] = result.json()["result"]["protocolVersion"]
        notified = await post("/youtube/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(notified.status_code, 202)
        listing = (await rpc("tools/list", {})).json()["result"]["tools"]
        self.assertEqual(len(listing), 30 if full else 11)
        self.assertEqual(len(listing), len({t["name"] for t in listing}))
        if full:
            self.assertEqual({t["name"] for t in listing}, edge.TOOLS)
            by_name={t["name"]:t for t in listing}
            for name in ["watch_next","knowledge_watch"]:
                self.assertIn("smart",by_name[name]["inputSchema"]["properties"])
            self.assertTrue(by_name["scan_text"]["annotations"]["readOnlyHint"])
            self.assertFalse(by_name["index_video"]["annotations"]["readOnlyHint"])
            self.assertTrue(by_name["edit_memory"]["annotations"]["destructiveHint"])
            for name, args in [("video_shelf",{"action":"save","video":"local:demo"}),
                               ("edit_memory",{"video":"local:demo","action":"add","text":"Test"}),
                               ("search_video",{"video":"local:demo","keyword":"Test"})]:
                response=await rpc("tools/call",{"name":name,"arguments":args})
                self.assertFalse(response.json()["result"].get("isError"))
            self.assertIn("Test",response.text)
            result = await rpc("tools/call", {"name": "knowledge_tools", "arguments": {}})
            self.assertNotIn("delete_video", result.text)
            catalog = json.loads(result.json()["result"]["content"][0]["text"])
            self.assertEqual(catalog["tools"], list(edge.WEB_KNOWLEDGE))
            denied = await rpc("tools/call", {"name": "knowledge_tools", "arguments": {"tool": "delete_video"}})
            self.assertEqual(denied.status_code, 403)
        else:
            self.assertNotIn("knowledge_watch", [t["name"] for t in listing])
        self.assertIn("youtube_info", [t["name"] for t in listing])
        info = next(t for t in listing if t["name"] == "youtube_info")
        self.assertTrue(info["annotations"]["readOnlyHint"])
        self.assertEqual(info["securitySchemes"][0]["scopes"], [auth.SCOPE])
        self.assertEqual(info["_meta"]["securitySchemes"], info["securitySchemes"])
        self.assertIn("tools/list 200", edge.diagnostics())
        with patch("yt2llm.youtube.lookup", return_value={"title": "sample"}):
            result = await rpc(
                "tools/call", {"name": "youtube_info", "arguments": {"video": "PexiTeH-hZs"}}
            )
            self.assertEqual(json.loads(result.json()["result"]["content"][0]["text"])["title"], "sample")
        for args in (
            {"tool": "delete_video"},
            {"tool": "get_video_info", "arguments": {"video": "file:///tmp"}},
        ):
            denied = await rpc("tools/call", {"name": "knowledge_call", "arguments": args})
            self.assertIn(denied.status_code, (400, 403))
        self.store.revoke()
        self.assertEqual((await rpc("tools/list", {})).status_code, 401)
