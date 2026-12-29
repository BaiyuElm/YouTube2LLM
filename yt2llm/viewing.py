"""Local playback and explicit personal bookmarks. No YouTube account writes."""
import json
import math
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import coverage, media, youtube

NAME = re.compile(r"[a-zA-Z0-9_-]{1,80}")


def folder(root, name):
    if not NAME.fullmatch(name):
        raise ValueError("无效的本地项目名")
    base = Path(root).resolve()
    path = base / name
    if path.is_symlink() or not path.is_dir() or path.resolve().parent != base:
        raise ValueError("没有该本地项目")
    return path


def reference(video):
    """Reserve yt-ID for an explicitly paired copy. Never follow arbitrary links."""
    if video.startswith("local:"):
        name = video[6:]
        if not NAME.fullmatch(name):
            raise ValueError("无效的本地项目名")
        if not (name.startswith("yt-") and youtube.VIDEO.fullmatch(name[3:])):
            return video, name, None
        video = name[3:]
    vid = youtube.video_id(video)
    url = urlsplit(video)
    query = parse_qs(url.query)
    times = query.get("t", []) + query.get("start", []) + parse_qs(url.fragment).get("t", [])
    if not times:
        return vid, "yt-" + vid, None
    match = re.fullmatch(r"(?:(\d{1,4})h)?(?:(\d{1,6})m)?(?:(\d{1,8})s?)?", times[0])
    if not match or len(times) > 1:
        raise ValueError("请只指定一个时间，如 t=90 或 t=1m30s")
    h, m, s = (int(x or 0) for x in match.groups())
    return vid, "yt-" + vid, h * 3600 + m * 60 + s


def player(key, position):
    if key.startswith("local:"):
        return {}
    return {"player": f"https://www.youtube.com/watch?v={key}&t={int(position)}s"}


class Progress:
    """Each operation opens its own connection. Compare revisions after slow decoding."""
    def __init__(self, directory):
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "viewing.sqlite3"
        if (directory.is_symlink() or directory.stat().st_mode & 0o077
                or self.path.is_symlink()):
            raise ValueError("请给观看进度使用独立的 0700 目录")
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS progress (
                video TEXT PRIMARY KEY, position REAL NOT NULL, updated_ns INTEGER NOT NULL,
                revision INTEGER NOT NULL, done INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS coverage (
                video TEXT PRIMARY KEY, revision INTEGER NOT NULL, data TEXT NOT NULL)""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS forget_coverage AFTER DELETE ON progress
                BEGIN DELETE FROM coverage WHERE video=OLD.video; END""")

    def connect(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        return closing(db)

    @staticmethod
    def _coverage(db, key, revision):
        row = db.execute("SELECT data FROM coverage WHERE video=? AND revision=?",
                         (key, revision)).fetchone()
        return json.loads(row[0]) if row else {}

    def read(self, key="", limit=10):
        if not 1 <= limit <= 50:
            raise ValueError("每次最多 50 条")
        with self.connect() as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT * FROM progress WHERE ?='' OR video=?
                               ORDER BY updated_ns DESC LIMIT ?""", (key, key, limit))
            items = [{**dict(row), "done": bool(row["done"]),
                     **player(row["video"], row["position"])} for row in rows]
            if key and items:
                items[0]["coverage"] = coverage.summary(self._coverage(db, key, items[0]["revision"]))
            return items

    def current(self, key):
        rows = self.read(key)
        return rows[0] if rows else {"video": key, "position": 0, "revision": 0,
                                     "done": False, "coverage": coverage.summary({}), **player(key, 0)}

    def save(self, key, position, done, revision, *, report=None, source=None):
        if not math.isfinite(position) or not 0 <= position <= 100_000_000:
            raise ValueError("进度应为非负秒数")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision FROM progress WHERE video=?", (key,)).fetchone()
            old = row[0] if row else 0
            if revision is not None and revision != old:
                raise ValueError("进度已变化，请重新读取后再继续")
            stamp = time.time_ns()
            # Keep a bookmark version within JSON's exact integer range. Do not reuse 1
            # after a deletion, since another client could still hold the old bookmark.
            version = max(old + 1, stamp // 1000)
            state = self._coverage(db, key, old)
            if report is not None:
                state = coverage.accumulate(state, report, source)
            db.execute("INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?)",
                       (key, position, stamp, version, done))
            if state:
                db.execute("INSERT OR REPLACE INTO coverage VALUES(?,?,?)",
                           (key, version, json.dumps(state, separators=(",", ":"))))
            db.commit()
        return {"video": key, "position": position, "done": done, "updated_ns": stamp,
                "revision": version, "coverage": coverage.summary(state), **player(key, position)}

    def forget(self, key, revision):
        with self.connect() as db:
            deleted = db.execute("DELETE FROM progress WHERE video=? AND revision=?", (key, revision))
            if deleted.rowcount != 1:
                raise ValueError("进度不存在或已变化，请先读取当前记录")
        return {"video": key, "removed": True}


def locate(root, video, progress=None):
    key, name, timestamp = reference(video)
    entry = progress.current(key) if progress else {}
    start = timestamp if timestamp is not None else entry.get("position", 0)
    result = {"video": key, "start": start, "progress": entry or None, **player(key, start)}
    if not (Path(root) / name).exists() and not key.startswith("local:"):
        return {**result, "episode": None,
                "notice": "仅官方播放链接，未读取视频。可手动保存进度，或配对有权使用的本地副本。"}
    path = folder(root, name)
    info = media.probe(media.member(path, "video.mp4"), "mov")
    langs = sorted(p.stem for p in path.glob("*.srt")
                   if p.is_file() and not p.is_symlink() and media.LANG.fullmatch(p.stem))
    return {**result, "episode": name, "duration": info["duration"],
            "has_audio": bool(info["audio"]), "languages": langs}


def watch(root, progress, video, start, seconds, frames, audio, language, save, render, smart=False):
    """Validate, decode and build content before committing the requested interval."""
    item = locate(root, video, progress)
    if start is None:
        start = item["start"]
    if not math.isfinite(start) or start < 0:
        raise ValueError("起点应为非负秒数")
    key = item["video"]
    if not item["episode"]:
        return [json.dumps({**item, "start": start, **player(key, start), "saved": False},
                           ensure_ascii=False)]
    duration = item["duration"]
    if start == duration:
        return [json.dumps({"video": key, "done": True, "saved": False, "position": start,
                            "progress": item["progress"]})]
    path = folder(root, item["episode"])
    stat = media.member(path, "video.mp4").stat()
    source = ["local", stat.st_ino, stat.st_size, stat.st_mtime_ns]
    cues = media.window(path, language, start, seconds) if language else []
    samples = media.sample(path, start, seconds, frames, audio, smart=smart)
    blocks = render(samples)
    end = min(start + seconds, duration)
    report = {"video": key, "episode": item["episode"], "start": start, "end": end,
              "duration": duration, "done": end == duration and samples.can_advance,
              "saved": False, "sample_end": end, "cues": cues, **samples.report()}
    if save and samples.can_advance:
        report["progress"] = progress.save(key, end, end == duration, item["progress"]["revision"],
                                           report=report, source=source)
        report["saved"] = True
    coverage.annotate(report, samples, language, seconds, frames, audio)
    return [json.dumps(report, ensure_ascii=False), *blocks]
