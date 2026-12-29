"""Short-window analysis. No media is retained here."""

import math
import threading
from functools import lru_cache
from itertools import pairwise

from . import media

OCR_LOCK = threading.Lock()


def source_args(path, start, length):
    movie = media.member(path, "video.mp4")
    return [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-f",
        "mov",
        "-ss",
        f"{start:.9f}",
        "-i",
        str(movie.resolve()),
        "-t",
        f"{length:.9f}",
    ]


def scenes(path, start, length, hz=4):
    """Compare downscaled color thumbnails. Keep local spikes, suppress steady pans."""
    import numpy as np

    raw = media.media_command(
        source_args(path, start, length)
        + [
            "-an",
            "-vf",
            f"fps={hz}:round=up,scale=64:36:flags=area",
            "-pix_fmt",
            "rgb24",
            "-frames:v",
            str(math.ceil(length * hz)),
            "-f",
            "rawvideo",
            "pipe:1",
        ]
    )
    tiles = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 36, 64, 3)
    if not len(tiles):
        return [], []
    scores = np.abs(np.diff(tiles.astype(np.float32), axis=0)).mean(axis=(1, 2, 3)) / 255
    motion = [
        {"at": (i + 1) / hz, "score": round(float(x), 4)}
        for i, x in enumerate(scores)
        if (i + 1) / hz < length
    ]
    cuts = []
    for i, item in enumerate(motion):
        neighbors = [x["score"] for x in motion[max(0, i - 3) : i] + motion[i + 1 : i + 4]]
        floor = float(np.median(neighbors)) if len(neighbors) >= 3 else 0
        if item["score"] >= max(0.12, min(0.45, 2 * floor)):
            if cuts and item["at"] - cuts[-1]["at"] < 0.4:
                if item["score"] > cuts[-1]["score"]:
                    cuts[-1] = item
            else:
                cuts.append(item)
    return cuts, motion


def representatives(length, cuts, count):
    edges = [0, *(x["at"] for x in cuts), length]
    spans = sorted(pairwise(edges), key=lambda p: p[0] - p[1])
    if not count:
        return []
    # Prefer longer shots. A static window needs only one frame.
    return sorted((a + b) / 2 for a, b in spans[:count])


@lru_cache(maxsize=1)
def engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def recognize(path, start, length, step, region):
    import cv2
    import numpy as np

    count = math.ceil(length / step)
    if count > 24:
        raise ValueError("OCR 每次最多 24 帧，请增大 step 或缩短片段")
    x, y, right, bottom = region
    width, height = 960, 540
    rows = []
    raw = media.media_command(
        source_args(path, start, length)
        + [
            "-an",
            "-vf",
            f"fps=1/{step:.9f}:round=up,scale={width}:{height}",
            "-pix_fmt",
            "bgr24",
            "-frames:v",
            str(count),
            "-f",
            "rawvideo",
            "pipe:1",
        ]
    )
    imgs = np.frombuffer(raw, dtype=np.uint8).reshape(-1, height, width, 3)
    if not len(imgs):
        raise ValueError("此片段没有可识别画面")
    last, previous = None, []
    with OCR_LOCK:
        for i, img in enumerate(imgs):
            crop = img[round(y * height) : round(bottom * height), round(x * width) : round(right * width)]
            preview = cv2.resize(crop, (160, 90), interpolation=cv2.INTER_AREA)
            if last is None or cv2.absdiff(last, preview).max() > 18:
                hits, _ = engine()(crop.copy())
                previous = [
                    {"text": str(text)[:512], "score": round(float(score), 4)}
                    for _, text, score in (hits or [])[:48]
                    if text.strip()
                ]
                last = preview
            rows.append({"at": i * step, "lines": previous})
    return rows


def sound(path, start, length, has_audio, chart=False):
    import numpy as np

    if not has_audio:
        return {"status": "no_audio", "events": []}
    raw = media.media_command(
        source_args(path, start, length)
        + ["-xerror", "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-vn", "-f", "s16le", "pipe:1"]
    )
    if not raw:
        raise ValueError("该窗口没有音频样本")
    pcm = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768

    def db(value):
        return round(20 * math.log10(value), 2) if value else None

    events = []
    for i in range(0, len(pcm), 1600):
        block = pcm[i : i + 1600]
        level = db(float(np.sqrt(np.mean(block**2))))
        kind = "quiet" if level is None or level < -45 else "sound"
        if not events or events[-1]["kind"] != kind:
            events.append({"kind": kind, "at": i / 16000, "max_dbfs": level})
        event = events[-1]
        event["until"] = min(length, (i + len(block)) / 16000)
        if level is not None and (event["max_dbfs"] is None or level > event["max_dbfs"]):
            event["max_dbfs"] = level
    return {
        "status": "available" if np.any(pcm) else "silent",
        "events": events,
        "rms_dbfs": db(float(np.sqrt(np.mean(pcm**2)))),
        "peak_dbfs": db(float(np.max(np.abs(pcm)))),
        "zero_crossing_rate": round(float(np.count_nonzero(np.diff(np.signbit(pcm)))) / len(pcm), 5),
        "levels": media.audio_levels(raw, 0),
        **({"chart": spectrogram(pcm)} if chart else {}),
    }


def spectrogram(pcm):
    """A 32 ms Hann window with 10 ms hops. Return PNG bytes, never write samples."""
    import cv2
    import numpy as np

    if len(pcm) < 512:
        pcm = np.pad(pcm, (0, 512 - len(pcm)))
    windows = np.lib.stride_tricks.sliding_window_view(pcm, 512)[::160]
    amplitudes = np.abs(np.fft.rfft(windows * np.hanning(512), axis=1)) / 128
    db = 20 * np.log10(np.maximum(amplitudes, 1e-5))
    pixels = np.clip((db + 90) * 255 / 90, 0, 255).astype(np.uint8)
    pixels = cv2.resize(pixels.T[::-1], (720, 256), interpolation=cv2.INTER_AREA)
    image = np.full((320, 820, 3), 20, dtype=np.uint8)
    image[18:274, 65:785] = cv2.applyColorMap(pixels, cv2.COLORMAP_INFERNO)

    def label(text, x, y):
        cv2.putText(image, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.44, (235, 235, 235), 1, cv2.LINE_AA)

    for i in range(5):
        label(f"{8 - 2 * i} kHz", 6, 23 + i * 64)
        label(f"{i * len(pcm) / 64000:.2f}s", 58 + i * 180, 294)
    label("Seconds from clip start     |     -90 to 0 dBFS", 240, 314)
    ok, png = cv2.imencode(".png", image)
    if not ok:
        raise ValueError("无法生成频谱图")
    return png.tobytes()
