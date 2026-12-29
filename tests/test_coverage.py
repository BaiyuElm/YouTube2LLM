"""Coverage and continuation semantics using local synthetic media only."""
import json
import sqlite3
import struct
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from tests.test_sampling import fixture
from yt2llm import coverage, media, viewing


class CoverageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.key = "local:demo"

    def test_old_database_and_rollback(self):
        self.state.mkdir(mode=0o700)
        path = self.state / "viewing.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE progress (video TEXT PRIMARY KEY, position REAL NOT NULL,
                updated_ns INTEGER NOT NULL, revision INTEGER NOT NULL, done INTEGER NOT NULL)""")
            db.execute("INSERT INTO progress VALUES (?,2,10,5,1)", (self.key,))
            db.commit()
            p = viewing.Progress(self.state)
            old = p.current(self.key)
            self.assertEqual((old["position"], old["revision"], old["done"]), (2, 5, True))
            self.assertEqual(old["coverage"], {"status": "unknown"})
            fixture(self.root / "demo")
            viewing.watch(self.root, p, self.key, 0, 1, 1, False, "", True, list)
            self.assertEqual(p.current(self.key)["coverage"]["frame_count"], 1)
            # A previous service version can still save and remove a five-column row.
            db.execute("INSERT OR REPLACE INTO progress VALUES (?,2,30,9,1)", (self.key,))
            db.commit()
            self.assertEqual(p.current(self.key)["coverage"]["status"], "unknown")
            db.execute("DELETE FROM progress WHERE video=?", (self.key,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM coverage").fetchone()[0], 0)

    def test_seek_replay_preview_and_delete(self):
        p = viewing.Progress(self.state)
        fixture(self.root / "demo")

        def watch(start, frames=1, audio=False, save=True, language="en", seconds=1, video=self.key):
            return json.loads(viewing.watch(self.root, p, video, start, seconds, frames,
                                           audio, language, save, list)[0])

        end = watch(1)
        self.assertTrue(end["done"])
        self.assertNotIn("next_args", end)
        cov = end["progress"]["coverage"]
        self.assertEqual(cov["frame_windows"]["gaps_s"], [[0, 1]])
        self.assertEqual(cov["audio"]["seconds"], 0)
        self.assertEqual(cov["subtitle_cues"]["ranges_s"], [[1, 2]])
        self.assertEqual(watch(1)["progress"]["coverage"], cov)
        self.assertEqual(watch(None)["progress"]["coverage"], cov)
        before = p.current(self.key)
        preview = watch(0, audio=True, save=False)
        self.assertFalse(watch(**preview["next_args"])["saved"])
        self.assertEqual(p.current(self.key), before)
        first = watch(0, frames=2, audio=True)
        self.assertEqual(first["timeline"][0], {"at_s": 0.25, "frame_index": 0,
                                                 "audio_index": 0, "cue_indices": [0]})
        self.assertEqual(first["progress"]["coverage"]["frame_windows"]["gaps_s"], [])
        self.assertEqual(first["progress"]["coverage"]["audio"]["gaps_s"], [[1, 2]])
        last = watch(**first["next_args"])
        self.assertEqual(last["timeline"][0]["cue_indices"], [0])
        self.assertEqual(last["progress"]["coverage"]["audio"]["ranges_s"], [[0, 2]])
        self.assertEqual(last["progress"]["coverage"]["frame_count"], 5)
        with self.assertRaises(ValueError):
            p.save(self.key, 1, False, before["revision"], report=first, source="other")
        current = viewing.Progress(self.state).current(self.key)
        self.assertEqual(current, last["progress"])
        moved = p.save(self.key, 0, False, current["revision"])
        self.assertEqual(moved["coverage"], current["coverage"])
        p.forget(self.key, moved["revision"])
        self.assertEqual(p.current(self.key)["coverage"]["status"], "unknown")
        self.assertEqual(watch(0, frames=0, audio=True)["progress"]["coverage"]["frame_count"], 0)

    def test_partial_audio_and_clipped_cues(self):
        report = {"duration": 4, "start": 1, "sample_end": 2.9, "frame_times": [],
                  "audio": {"status": "silent", "duration_s": 1.25},
                  "cues": [{"start_ms": 500, "end_ms": 3500}]}
        state = coverage.accumulate({}, report, "a")
        result = coverage.summary(state)
        self.assertEqual(result["audio"]["ranges_s"], [[1, 2.25]])
        self.assertEqual(result["subtitle_cues"]["ranges_s"], [[1, 2.9]])
        self.assertEqual(result["frame_windows"]["gaps_s"], [[0, 4]])
        new = coverage.accumulate(state, {**report, "audio": {"status": "no_audio"}}, "b")
        self.assertEqual(coverage.summary(new)["audio"]["seconds"], 0)

    def test_dbfs_and_subsecond_tail(self):
        pcm = struct.pack("<h", -16384) * 16000 + bytes(8000)
        self.assertEqual(media.audio_levels(pcm, 10), [
            {"start_s": 10, "end_s": 11, "rms_dbfs": -6.02},
            {"start_s": 11, "end_s": 11.25, "rms_dbfs": None}])
