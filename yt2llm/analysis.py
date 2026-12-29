"""Shared, bounded local/authorized video analysis."""

import asyncio
import json
import math
from collections import Counter

from mcp.server.fastmcp import Image
from mcp.types import ToolAnnotations

from . import insight, knowledge, media, viewing
from .shelf import require, transaction

REMOTE = ToolAnnotations(readOnlyHint=True, openWorldHint=True)


def measure(path, offset, start, length, modes, hz, step, region):
    result = {}
    if "scene" in modes:
        cuts, motion = insight.scenes(path, offset, length, hz)
        for row in motion:
            row["at"] += start
        result.update(cuts=cuts, motion=motion, hz=hz)
    if "ocr" in modes:
        rows = insight.recognize(path, offset, length, step, region)
        for row in rows:
            row["at"] += start
        result.update(ocr=rows, step=step)
    if "audio" in modes:
        has_audio = bool(media.probe(media.member(path, "video.mp4"), "mov")["audio"])
        sound = insight.sound(path, offset, length, has_audio, "chart" in modes)
        for row in sound["events"]:
            row["at"] += start
            row["until"] += start
        for row in sound.get("levels", []):
            row["start_s"] += start
            row["end_s"] += start
        result["audio"] = sound
    return result


async def collect(
    root, backend, video, start, seconds, remote, modes, *, hz=4, step=2, region=None, language=""
):
    key, name, timestamp = viewing.reference(video)
    if start is None:
        start = timestamp or 0
    require(0 <= start < 100000000 and 0.1 <= seconds <= 30 and hz in (1, 2, 4) and 0.2 <= step <= 60)
    require(not language or media.LANG.fullmatch(language))
    if region is None:
        region = [0, 0, 1, 1]
    require(
        len(region) == 4
        and 0 <= region[0] < region[2] <= 1
        and 0 <= region[1] < region[3] <= 1
        and region[2] - region[0] >= 0.03
        and region[3] - region[1] >= 0.03
    )
    if "ocr" in modes and math.ceil(seconds / step) > 24:
        raise ValueError("最多 24 个 OCR 采样点，请调大 step")
    data = {"video": key, "start": start}
    if remote:
        if not backend or key.startswith("local:"):
            raise ValueError("在线分析需要授权的 YouTube 视频及 Knowledge 服务")
        async with knowledge.window_clip(backend, key, start, seconds, language) as (path, info):
            if path is None:
                raise knowledge.KnowledgeError("已到片尾")
            end = info["sample_end"]
            duration = info["duration"]
            data.update(info)
            data.update(
                await asyncio.to_thread(measure, path, 0, start, end - start, modes, hz, step, region)
            )
            identity = ["knowledge", duration]
    else:
        path = viewing.folder(root, name)
        movie = media.member(path, "video.mp4")
        stat = movie.stat()
        identity = ["local", stat.st_ino, stat.st_size, stat.st_mtime_ns]
        duration = (await asyncio.to_thread(media.probe, movie, "mov"))["duration"]
        require(start < duration)
        end = min(start + seconds, duration)
        if language:
            if (path / (language + ".srt")).is_file():
                data["cues"] = await asyncio.to_thread(media.window, path, language, start, end - start)
                data["language"] = language
            else:
                data["caption_notice"] = "没有指定的本地字幕"
        data.update(
            await asyncio.to_thread(measure, path, start, start, end - start, modes, hz, step, region)
        )
        if movie.stat().st_mtime_ns != stat.st_mtime_ns:
            raise ValueError("素材已变化，请重新采样")
    data.update(end=end, duration=duration, next_start=end if end < duration else None)
    return data, json.dumps(identity)


def entries(data):
    for name in ("cuts", "motion"):
        for r in data.get(name, []):
            yield ("cut" if name == "cuts" else name, r["at"], r["at"], "", r["score"], "")
    for row in data.get("ocr", []):
        for item in row["lines"]:
            yield ("ocr", row["at"], row["at"], item["text"], item["score"], "")
    for row in data.get("cues", []):
        a = max(data["start"], row["start_ms"] / 1000)
        b = min(data["end"], row["end_ms"] / 1000)
        if b > a:
            yield ("subtitle", a, b, row["text"][:2000], 1, data["language"])
    for row in data.get("audio", {}).get("events", []):
        yield (row["kind"], row["at"], row["until"], "", 1, "")


def persist(progress, data, identity):
    key = data["video"]
    items = list(dict.fromkeys(entries(data)))
    with transaction(progress, True) as db:
        prev = db.execute("SELECT identity FROM sources WHERE video=?", (key,)).fetchone()
        if prev and prev[0] != identity:
            raise ValueError("素材版本或来源变化，请核对后用 clear_index 清理该视频的旧索引")
        db.execute("INSERT OR IGNORE INTO sources VALUES(?,?)", (key, identity))
        db.executemany(
            "INSERT OR IGNORE INTO segments VALUES(?,?,?,?,?,?,?)", [(key, *item) for item in items]
        )
    return {
        "video": key,
        "start": data["start"],
        "end": data["end"],
        "duration": data["duration"],
        "next_start": data["next_start"],
        "counts": dict(Counter(row[0] for row in items)),
        "audio_status": data.get("audio", {}).get("status"),
        "language": data.get("language"),
        "caption_notice": data.get("caption_notice"),
    }


def register(app, root, backend, progress):
    @app.tool(annotations=REMOTE)
    async def scene_changes(
        video: str, start: float | None = None, seconds: float = 10, hz: int = 4, remote: bool = False
    ) -> dict:
        """Estimate cuts and motion at 1/2/4 Hz. Max 30 s. remote=true only for authorized clips, no protected music."""
        return (await collect(root, backend, video, start, seconds, remote, {"scene"}, hz=hz))[0]

    @app.tool(annotations=REMOTE)
    async def scan_text(
        video: str,
        start: float | None = None,
        seconds: float = 10,
        step: float = 2,
        region: list[float] | None = None,
        keyword: str = "",
        remote: bool = False,
    ) -> dict:
        """Chinese/English OCR, up to 24 samples in 30 s. Normalized region [left,top,right,bottom].
        remote=true only for authorized clips, no protected music. Use index_video to keep results."""
        data, _ = await collect(
            root, backend, video, start, seconds, remote, {"ocr"}, step=step, region=region
        )
        if keyword:
            for row in data["ocr"]:
                row["lines"] = [
                    line for line in row["lines"] if keyword.casefold() in line["text"].casefold()
                ]
            data["ocr"] = [row for row in data["ocr"] if row["lines"]]
        return data

    @app.tool(annotations=REMOTE)
    async def audio_features(
        video: str,
        start: float | None = None,
        seconds: float = 10,
        remote: bool = False,
        chart: bool = False,
    ):
        """Peak/RMS dBFS, 100ms quiet/sound events, zero crossings, optional spectrogram.
        Max 30s. Remote only for authorized non-music clips."""
        modes = {"audio", "chart"} if chart else {"audio"}
        data, _ = await collect(root, backend, video, start, seconds, remote, modes)
        png = data["audio"].pop("chart", None)
        blocks = [json.dumps(data, ensure_ascii=False)]
        if png:
            blocks.append(Image(data=png, format="png"))
        return blocks

    @app.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    async def index_video(
        video: str,
        start: float | None = None,
        seconds: float = 30,
        language: str = "",
        step: float = 2,
        ocr: bool = True,
        remote: bool = False,
    ) -> dict:
        """Index OCR, cuts, motion, sound, quiet and optional language cues locally. Follow next_start.
        Max 30s. remote=true for authorized extraction only, never protected music. Does not move progress."""
        modes = {"scene", "audio"}
        if ocr:
            modes.add("ocr")
        data, identity = await collect(
            root, backend, video, start, seconds, remote, modes, language=language, step=step
        )
        return persist(progress, data, identity)
