"""Trusted local production bundles. Paths used by MCP are fixed under a dedicated root."""
import hashlib
import io
import json
import math
import re
import struct
import subprocess
import wave
from bisect import bisect_right
from fractions import Fraction
from pathlib import Path

LANG = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}")
TIME = r"(\d{2,3}):([0-5]\d):([0-5]\d),(\d{3})"
RANGE = re.compile(TIME + r"\s+-->\s+" + TIME)


def member(root, name):
    path = root / name
    if path.is_symlink() or not path.is_file() or path.resolve().parent != root.resolve():
        raise ValueError(f"素材不存在或不是普通文件 {name}")
    return path


def small(path, limit):
    if path.stat().st_size > limit:
        raise ValueError(f"{path.name} 过大")
    return path.read_bytes()


def media_command(args):
    try:
        return subprocess.run(args, check=True, capture_output=True, timeout=45).stdout
    except FileNotFoundError:
        raise ValueError("需要 FFmpeg 和 ffprobe") from None
    except (subprocess.SubprocessError, OSError):
        raise ValueError(f"{args[0]} 读取失败，请检查媒体格式、时间和文件") from None


def probe(path, fmt):
    data = json.loads(media_command([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", fmt,
        "-show_entries", ("format=duration:stream=codec_type,codec_name,width,height,"
        "avg_frame_rate,r_frame_rate,sample_rate,channels"), "-of", "json", str(path.resolve())]))
    streams = data.get("streams", [])
    v = [s for s in streams if s.get("codec_type") == "video"]
    a = [s for s in streams if s.get("codec_type") == "audio"]
    if len(v) != 1 or not v[0].get("width") or not v[0].get("height"):
        raise ValueError(f"请提供单画面文件 {path.name}")
    if fmt != "mov":
        return v[0]
    duration = float(data.get("format", {}).get("duration", "0"))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("无有效时长")
    return {"duration": duration, "video": v[0], "audio": a}


def ms(parts):
    h, m, s, t = map(int, parts)
    return ((h * 60 + m) * 60 + s) * 1000 + t


def subtitles(path, duration):
    return parse_srt(small(path, 4 << 20), path.name, duration)


def parse_srt(raw, label, duration=None):
    """Only production bundles require non-overlap and a known end time."""
    data = raw.decode("utf-8-sig").replace("\r\n", "\n").strip()
    cues = []
    for i, block in enumerate(re.split(r"\n[ \t]*\n+", data), 1):
        lines = block.splitlines()
        match = RANGE.fullmatch(lines[1].strip()) if len(lines) >= 3 else None
        if not match or not lines[0].strip().isdigit():
            raise ValueError(f"{label} 第 {i} 条 SRT 格式错误")
        a, b = ms(match.groups()[:4]), ms(match.groups()[4:])
        text = "\n".join(lines[2:]).strip()
        if not text or a >= b or (duration is not None and (
                (cues and a < cues[-1]["end_ms"]) or b > round(duration * 1000))):
            raise ValueError(f"{label} 第 {i} 条字幕为空、时间倒置、重叠或越过片尾")
        cues.append({"start_ms": a, "end_ms": b, "text": text})
    return cues


def metadata(doc):
    allowed = {"language", "audio_language", "texts", "captions", "thumbnail",
               "category", "made_for_kids", "synthetic_media"}
    if not isinstance(doc, dict) or doc.keys() - allowed:
        raise ValueError("episode.json 含未知字段，上传只允许私密状态")
    lang = doc["language"]
    texts = doc["texts"]
    if not isinstance(texts, dict) or lang not in texts or len(texts) > 32:
        raise ValueError("需要默认语言对应的标题和简介，最多 32 种语言")
    if len({k.lower() for k in texts}) != len(texts):
        raise ValueError("标题语言重复")
    for key, row in texts.items():
        if not LANG.fullmatch(key) or not isinstance(row, dict) or set(row) != {"title", "description"}:
            raise ValueError(f"检查语言、标题、简介 {key}")
        title, desc = row["title"], row["description"]
        if not (isinstance(title, str) and isinstance(desc, str) and title.strip()
                and len(title) <= 100 and len(desc.encode()) <= 5000
                and not re.search(r"[<>\x00]", title + desc)):
            raise ValueError(f"{key} 标题或简介超限、为空或含禁用符号")
    if not LANG.fullmatch(doc["audio_language"]) or not re.fullmatch(r"[1-9]\d{0,3}", doc["category"]):
        raise ValueError("请核对 audio_language 和 category")
    status = {"privacyStatus": "private"}
    for field, name in (("made_for_kids", "selfDeclaredMadeForKids"),
                        ("synthetic_media", "containsSyntheticMedia")):
        if type(doc[field]) is not bool:
            raise ValueError(f"请由创作者确认 {field} 为 true 或 false")
        status[name] = doc[field]
    body = {"snippet": {**texts[lang], "defaultLanguage": lang, "categoryId": doc["category"],
                        "defaultAudioLanguage": doc["audio_language"]}, "status": status}
    if len(texts) > 1:
        body["localizations"] = {k: v for k, v in texts.items() if k != lang}
    return body


def check(root):
    root = Path(root)
    doc = json.loads(small(member(root, "episode.json"), 256 << 10))
    body = metadata(doc)
    video = member(root, "video.mp4")
    info = probe(video, "mov")
    v, a = info["video"], info["audio"]
    notes = []
    if (v["width"], v["height"]) != (1920, 1080):
        notes.append("与 1920×1080 横屏规格不同")
    if v["avg_frame_rate"] != v["r_frame_rate"] or v["avg_frame_rate"] not in ("60/1", "30/1"):
        notes.append("请复核帧率，制片目标为 60 或 30 fps")
    if v["codec_name"] != "h264" or len(a) != 1 or any(
            (x["codec_name"], x.get("channels"), x.get("sample_rate")) != ("aac", 2, "48000") for x in a):
        notes.append("请复核画面及音轨，制片目标为 H.264 和单条 48 kHz 双声道 AAC")
    tracks = {}
    files = [video]
    languages = doc.get("captions", [])
    if not isinstance(languages, list) or len(languages) > 32:
        raise ValueError("captions 应为语言列表，最多 32 项")
    for lang in languages:
        if not LANG.fullmatch(lang) or lang.lower() in (x.lower() for x in tracks):
            raise ValueError("字幕语言标签错误或重复")
        path = member(root, lang + ".srt")
        tracks[lang] = subtitles(path, info["duration"])
        files.append(path)
    cover = doc.get("thumbnail")
    if cover is not None:
        if cover not in ("thumbnail.jpg", "thumbnail.png"):
            raise ValueError("封面应为 thumbnail.jpg 或 thumbnail.png")
        path = member(root, cover)
        small(path, 2 << 20)
        img = probe(path, "jpeg_pipe" if cover.endswith(".jpg") else "png_pipe")
        if img["width"] * 9 != img["height"] * 16:
            notes.append("封面不是 16:9，请复核裁切")
        files.append(path)
    hashes = {p.name: digest(p) for p in files}
    identity = json.dumps([body, hashes], sort_keys=True, ensure_ascii=False).encode()
    return {"metadata": body, "media": info, "thumbnail": cover, "sha256": hashes,
            "fingerprint": hashlib.sha256(identity).hexdigest(), "warnings": notes,
            "captions": {k: len(v) for k, v in tracks.items()}}, tracks


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def window(root, language, start, seconds, keyword=""):
    video = member(root, "video.mp4")
    if not LANG.fullmatch(language) or not math.isfinite(start) or not 0 <= start or not 0 < seconds <= 600:
        raise ValueError("语言或时间范围错误，单次最多 600 秒")
    duration = probe(video, "mov")["duration"]
    cues = subtitles(member(root, language + ".srt"), duration)
    return select_cues(cues, start, seconds, keyword)


def select_cues(cues, start, seconds, keyword):
    return [cue for cue in cues if cue["start_ms"] < (start + seconds) * 1000
            and cue["end_ms"] > start * 1000 and keyword.casefold() in cue["text"].casefold()][:200]


class Samples(list):
    """Keep the existing (kind, timestamp, bytes) interface and a sidecar timeline."""

    def __init__(self):
        super().__init__()
        self.frame_times = []
        self.audio = {"status": "not_requested"}

    def report(self):
        return {"frame_times": self.frame_times, "audio": self.audio, **getattr(self, "selection", {})}

    @property
    def can_advance(self):
        return bool(self) and self.audio["status"] != "error"


def frame_plan(path, start, length, count, offset, requests=None):
    # MP4 packet PTS and stream ticks, not average fps, identify a presentation frame.
    # Seek to a keyframe and include extra packets for out-of-order B frames.
    timeline = json.loads(media_command([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
        "-select_streams", "v:0", "-read_intervals", f"{max(0, start - 0.5):.6f}%{start + length + 1:.6f}",
        "-show_entries", "format=start_time:stream=time_base,start_time,duration:packet=pts",
        "-of", "json", str(path.resolve())]))
    stream = timeline["streams"][0]
    unit = Fraction(stream["time_base"])
    origin = Fraction(timeline.get("format", {}).get("start_time", "0"))
    stamps = sorted({packet["pts"] for packet in timeline.get("packets", []) if "pts" in packet})
    pts = [float(tick * unit - origin) for tick in stamps]
    end = float(stream.get("start_time", origin)) - float(origin) + float(stream.get("duration", "inf"))
    selected = {}
    if requests is None:
        requests = [length * (i + 0.5) / count for i in range(count)]
    for relative in requests:
        request = start + relative
        index = bisect_right(pts, request + 1e-9) - 1
        if index < 0 or request >= end:
            continue
        row = selected.setdefault(stamps[index], {"pts_s": round(pts[index] + offset, 9), "requested_s": []})
        row["requested_s"].append(round(request + offset, 9))
    if not selected:
        raise ValueError("该时间段没有画面")
    return selected


def audio_levels(pcm, start):
    """One-second RMS levels from the same 16 kHz signed PCM used to build the WAV."""
    levels = []
    for offset in range(0, len(pcm), 32000):
        block = pcm[offset:offset + 32000]
        power = sum(x*x for (x,) in struct.iter_unpack("<h", block)) / (len(block) // 2)
        levels.append({"start_s": start + offset / 32000, "end_s": start + (offset + len(block)) / 32000,
                       "rms_dbfs": round(10 * math.log10(power / 32768**2), 2) if power else None})
    return levels


def encode_wav(pcm):
    if not pcm or len(pcm) % 2:
        raise ValueError("音频采样为空或不完整")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(pcm)
    return buf.getvalue()


def sample(root, start, seconds, frames, audio, offset=0, smart=False):
    path = member(root, "video.mp4")
    info = probe(path, "mov")
    if not (0 <= start < info["duration"] and 0 < seconds <= 30 and 0 <= frames <= 8 and (frames or audio)):
        raise ValueError("片段必须在片内，最多 30 秒、8 帧")
    length = min(seconds, info["duration"] - start)
    args = ["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-f", "mov"]
    out = Samples()
    if frames:
        requests = None
        if smart:
            from .insight import representatives, scenes
            cuts, motion = scenes(root, start, length)
            requests = representatives(length, cuts, frames)
            if not cuts and any(item["score"] >= 0.015 for item in motion):
                requests = None  # Motion without a hard cut still deserves temporal samples.
            out.selection = {"smart": True, "cuts_s": [start + offset + c["at"] for c in cuts]}
        for tick, row in frame_plan(path, start, length, frames, offset, requests).items():
            seek = max(0, row["pts_s"] - offset - 0.05)
            data = media_command(args + ["-copyts", "-ss", f"{seek:.9f}", "-i", str(path.resolve()),
                                         "-map", "0:v:0", "-frames:v", "1",
                                         "-vf", rf"select=eq(pts\,{tick}),scale=640:360:force_original_aspect_ratio=decrease",
                                         "-fps_mode", "passthrough", "-f", "image2pipe",
                                         "-vcodec", "mjpeg", "pipe:1"])
            if not data:
                raise ValueError("该时间点没有画面")
            out.frame_times.append(row)
            out.append(("jpeg", row["pts_s"], data))
    if audio:
        if not info["audio"]:
            out.audio = {"status": "no_audio", "notice": "源文件无音轨"}
            return out
        try:
            pcm = media_command(args + ["-xerror", "-ss", f"{start:.9f}", "-i", str(path.resolve()), "-t", f"{length:.9f}",
                                        "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
                                        "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"])
            data = encode_wav(pcm)
        except ValueError:
            out.audio = {"status": "error", "notice": "音轨存在，本段音频解码失败或采样不完整"}
            return out
        out.audio = {"status": "available" if any(pcm) else "silent", "sample_rate": 16000,
                     "levels": audio_levels(pcm, start + offset),
                     "samples": len(pcm) // 2, "duration_s": len(pcm) / 32000}
        out.append(("wav", start + offset, data))
    return out
