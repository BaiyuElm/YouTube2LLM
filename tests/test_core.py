import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from yt2llm import media, youtube
from yt2llm.demo import demo

VID = "jNQXAC9IVRw"


class PublicTests(unittest.TestCase):
    def test_urls(self):
        for url in [VID, f"https://youtu.be/{VID}?t=12", f"m.youtube.com/watch?v={VID}&t=20",
                    f"youtube.com/shorts/{VID}", f"https://www.youtube-nocookie.com/embed/{VID}",
                    f"https://youtube.com/live/{VID}"]:
            self.assertEqual(youtube.video_id(url), VID)

    def test_reject_external_and_ambiguous(self):
        for url in [f"https://youtube.com.bad.test/watch?v={VID}",
                    f"https://localhost@youtube.com/watch?v={VID}", "abc",
                    f"https://www.youtube.com/watch?v={VID}&v={VID}", "file:///etc/hosts"]:
            with self.assertRaises(ValueError):
                youtube.video_id(url)

    def test_info(self):
        def handle(req):
            self.assertEqual(req.url.host, "www.youtube.com")
            self.assertEqual(req.url.params["url"], "https://www.youtube.com/watch?v=" + VID)
            return httpx.Response(200, json={"title": "Hi", "author_name": "Elm"})
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            self.assertEqual(youtube.lookup(VID, client=client)["author"], "Elm")

    @patch.dict(os.environ, {"YT2LLM_API_KEY": "demo"})
    def test_public_calls(self):
        def handle(req):
            self.assertEqual(req.headers["x-goog-api-key"], "demo")
            self.assertNotIn("demo", str(req.url))
            sn = {"title": "A &amp; B", "channelTitle": "author", "publishedAt": "today"}
            if req.url.path.endswith("/search"):
                self.assertEqual(req.url.params["pageToken"], "abc")
                item = {"snippet": sn, "id": {"videoId": VID}}
            elif req.url.path.endswith("/videos"):
                item = {"snippet": sn, "id": VID, "contentDetails": {"duration": "PT4S"}}
            else:
                self.assertEqual(req.url.params["textFormat"], "plainText")
                sn.update(textDisplay="hello", authorDisplayName="Elm")
                item = {"snippet": {"topLevelComment": {"snippet": sn, "id": "c"}}}
            return httpx.Response(200, json={"items": [item], "nextPageToken": "xyz"})
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            result = youtube.public("search", "s", page="abc", client=client)
            self.assertEqual(result["items"][0]["title"], "A & B")
            self.assertEqual(result["next_page"], "xyz")
            self.assertEqual(youtube.public("details", VID, client=client)["items"][0]["duration"], "PT4S")
            self.assertEqual(youtube.public("comments", VID, client=client)["items"][0]["text"], "hello")

    def test_key_required(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            youtube.public("search", "query")


class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.root = Path(cls.temp.name) / "demo"
        demo(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_review(self):
        report, _ = media.check(self.root)
        self.assertEqual(report["media"]["duration"], 4)
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["captions"], {"zh": 2, "en": 2, "ja": 2})
        self.assertEqual(report["metadata"]["status"]["privacyStatus"], "private")

    def test_keyword_and_window(self):
        matches = media.window(self.root, "ja", 0, 4, "ニレ")
        self.assertEqual(len(matches), 1)
        self.assertFalse(media.window(self.root, "ja", 1.8, 0.2))

    def test_chinese_subtitle_keyword(self):
        matches = media.window(self.root, "zh", 0, 4, "星星")
        self.assertEqual(matches, [
            {"start_ms": 2000, "end_ms": 3900, "text": "今晚，一起看星星吧。"},
        ])

    def test_invalid_tracks(self):
        path = self.root / "bad.srt"
        for body in ["", "invalid", "1\n00:00:03,900 --> 00:00:04,001\npast end",
                     "2\n00:00:00,000 --> 00:00:02,000\nx\n\n3\n00:00:01,900 --> 00:00:03,000\ny"]:
            path.write_text(body)
            with self.assertRaises(ValueError):
                media.subtitles(path, 4)

    def test_local_path_and_privacy(self):
        path = self.root / "unsafe.srt"
        path.symlink_to(self.root / "zh.srt")
        with self.assertRaises(ValueError):
            media.member(self.root, "unsafe.srt")
        for changes in [{"privacyStatus": "public"}, {"synthetic_media": "no"},
                        {"category": "-1"}, {"language": "fr"}]:
            doc = json.loads((self.root / "episode.json").read_text())
            with self.assertRaises(ValueError):
                media.metadata({**doc, **changes})

    def test_media(self):
        samples = media.sample(self.root, 0, 0.5, 1, True)
        self.assertTrue(samples[0][2].startswith(b"\xff\xd8"))
        self.assertTrue(samples[1][2].startswith(b"RIFF"))
        with self.assertRaises(ValueError):
            media.sample(self.root, 0, 45, 9, True)


class FeedTests(unittest.TestCase):
    def test_channel(self):
        channel = "UC" + "z" * 22
        xml = f"""<feed xmlns="http://www.w3.org/2005/Atom"
            xmlns:yt="http://www.youtube.com/xml/schemas/2015">
            <yt:channelId>{channel[2:]}</yt:channelId><title>Elm</title>
            <entry><yt:videoId>{VID}</yt:videoId><title>clip</title></entry></feed>"""
        with httpx.Client(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, text=xml))) as client:
            self.assertEqual(youtube.feed(channel, client=client)["items"][0]["id"], VID)
            with self.assertRaises(ValueError):
                youtube.feed("UC" + "a" * 22, client=client)
