import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from yt2llm import upload
from yt2llm.demo import demo
from yt2llm.media import check

VID = "testVideo01"
CHANNEL = "UC" + "a" * 22
SESSION = upload.UPLOAD + "videos?upload_id=local"


class FakeYouTube:
    def __init__(self):
        self.requests = []
        self.saved = bytearray()
        self.captions = []
        self.complete = False
        self.privacy = "private"
        self.fail = None
        self.expired = False
        self.cover = 0
        self.sessions = 0
        self.offsets = []

    def __call__(self, req):
        self.requests.append(req.method)
        assert req.headers["authorization"] == "Bearer fake"
        url = str(req.url)
        route = req.url.path.split("/")[-1]
        if route == "channels":
            return httpx.Response(200, json={"items": [{"id": CHANNEL, "snippet": {"title": "demo"}}]})
        if url == SESSION:
            span = req.headers["content-range"]
            self.offsets.append(span)
            total = int(span.split("/")[1])
            if self.expired:
                return httpx.Response(410)
            if not span.startswith("bytes *"):
                start = int(span.split(" ")[1].split("-")[0])
                assert start == len(self.saved)
                self.saved.extend(req.content)
                self.complete = len(self.saved) == total
                if self.fail == "mid" or (self.complete and self.fail == "last"):
                    self.fail = None
                    raise httpx.ReadTimeout("response lost")
            if self.complete:
                return httpx.Response(201, json={"id": VID})
            return httpx.Response(308, headers={"Range": f"bytes=0-{len(self.saved)-1}"} if self.saved else {})
        if route == "videos" and req.method == "POST":
            self.sessions += 1
            body = json.loads(req.content)
            assert body["status"]["privacyStatus"] == "private" and "publishAt" not in body["status"]
            assert set(body["localizations"]) == {"ja", "en"}
            assert req.url.params["notifySubscribers"] == "false"
            assert req.url.params["uploadType"] == "resumable"
            return httpx.Response(200, headers={"location": SESSION})
        if route == "videos":
            assert self.complete
            row = {"id": VID, "snippet": {"channelId": CHANNEL},
                   "status": {"privacyStatus": self.privacy, "uploadStatus": "processed"}}
            return httpx.Response(200, json={"items": [row]})
        if route == "set":
            self.cover += 1
            assert req.content[:2] == b"\xff\xd8"
            return httpx.Response(200, json={"items": [{}]})
        if route == "captions" and req.method == "GET":
            return httpx.Response(200, json={"items": self.captions})
        if route == "captions":
            assert req.headers["content-type"].startswith("multipart/related")
            sn = json.loads(req.content.split(b"\r\n")[3])["snippet"]
            assert sn["videoId"] == VID and sn["isDraft"]
            assert b"00:00:00,200" in req.content
            obj = {"id": "sub-" + sn["language"], "snippet": sn}
            self.captions.append(obj)
            if self.fail == "caption":
                self.fail = None
                raise httpx.ReadTimeout("lost")
            return httpx.Response(200, json=obj)
        raise AssertionError("unexpected route")


class UploadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "sample"
        demo(cls.root)
        cls.report = check(cls.root)[0]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        mocks = [patch.dict(os.environ, {"YT2LLM_HOME": temp.name}),
                 patch.object(upload, "check", return_value=(self.report, {})),
                 patch.object(upload, "CHUNK", 8192)]
        for mock in mocks:
            mock.start()
            self.addCleanup(mock.stop)
        self.server = FakeYouTube()
        client = httpx.Client(transport=httpx.MockTransport(self.server))
        self.addCleanup(client.close)
        self.api = upload.Uploader(client, lambda: "fake")

    def send(self):
        return self.api.private(self.root, CHANNEL, self.report["fingerprint"])

    def test_wrong_confirmation(self):
        with self.assertRaises(ValueError):
            self.api.private(self.root, CHANNEL, "wrong")
        self.assertFalse(self.server.requests)
        with self.assertRaises(ValueError):
            self.api.private(self.root, "UC" + "b" * 22, self.report["fingerprint"])
        self.assertEqual(self.server.requests, ["GET"])

    def test_private_and_replay(self):
        first = self.send()
        self.assertEqual(first, self.send())
        self.assertEqual(self.server.sessions, 1)
        self.assertEqual(self.server.cover, 1)
        self.assertEqual(len(self.server.captions), 3)

    def test_lost_response(self):
        for failure in ["mid", "last", "caption"]:
            with self.subTest(failure=failure), TemporaryDirectory() as d, patch.dict(
                    os.environ, {"YT2LLM_HOME": d}):
                fake = FakeYouTube()
                fake.fail = failure
                with httpx.Client(transport=httpx.MockTransport(fake)) as client:
                    self.api = upload.Uploader(client, lambda: "fake")
                    with self.assertRaises(ValueError):
                        self.send()
                    self.assertEqual(self.send()["video_id"], VID)
                self.assertEqual(fake.sessions, 1)
                self.assertEqual(bytes(fake.saved), (self.root / "video.mp4").read_bytes())
                self.assertEqual(len(fake.captions), 3)
                self.assertEqual(fake.cover, 1)
                if failure != "caption":
                    self.assertTrue(any(x.startswith("bytes */") for x in fake.offsets))

    def test_expired_session(self):
        self.server.fail = "mid"
        with self.assertRaises(ValueError):
            self.send()
        self.server.expired = True
        with self.assertRaisesRegex(ValueError, "失效"):
            self.send()
        self.assertEqual(self.server.sessions, 1)

    def test_changed_privacy(self):
        self.server.privacy = "public"
        with self.assertRaises(ValueError):
            self.send()
        self.assertEqual(self.server.cover, 0)
        self.assertFalse(self.server.captions)

    def test_lock_and_session(self):
        path = upload.home() / "test.json"
        with upload.locked(path), self.assertRaises(ValueError), upload.locked(path):
            pass
        for value in ["https://evil.test/upload/youtube/v3/videos?a", "http://www.googleapis.com/upload/youtube/v3/videos?a"]:
            with self.assertRaises(ValueError):
                upload.session_url(value)

    def test_captions_ambiguous_no_duplicate(self):
        self.server.fail = "caption"
        with self.assertRaises(ValueError):
            self.send()
        self.server.captions.clear()
        with self.assertRaisesRegex(ValueError, "结果不明"):
            self.send()
        self.assertFalse(self.server.captions)
        self.assertEqual(self.server.sessions, 1)

    def test_same_video_different_metadata(self):
        self.send()
        changed = {**self.report, "fingerprint": "another"}
        with patch.object(upload, "check", return_value=(changed, {})), self.assertRaisesRegex(
                ValueError, "其他版本"):
            self.api.private(self.root, CHANNEL, "another")
        self.assertEqual(self.server.sessions, 1)
