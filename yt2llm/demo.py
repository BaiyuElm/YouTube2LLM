"""A static test card, silent stereo track and timed sample captions. Never published."""
import json
from pathlib import Path

from .media import media_command


def demo(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    data = {
        "zh": ("白榆的三语字幕测试", "你好，我是白榆。", "今晚，一起看星星吧。"),
        "ja": ("ニレの三言語字幕テスト", "こんばんは、ニレです。", "今夜、一緒に星を見ませんか。"),
        "en": ("Elm’s subtitle test", "Hello, I’m Elm.", "Shall we watch the stars tonight?"),
    }
    doc = {"language": "zh", "audio_language": "zh", "category": "27",
           "made_for_kids": False, "synthetic_media": False,
           "texts": {}, "thumbnail": "thumbnail.jpg", "captions": list(data)}
    for code, (title, first, second) in data.items():
        doc["texts"][code] = {"title": title, "description": first + " " + second}
        (root / (code + ".srt")).write_text(
            f"1\n00:00:00,200 --> 00:00:01,800\n{first}\n\n"
            f"2\n00:00:02,000 --> 00:00:03,900\n{second}\n", encoding="utf-8")
    (root / "episode.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    media_command(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                   "smptebars=size=1920x1080:rate=30", "-f", "lavfi", "-i",
                   "anullsrc=r=48000:cl=stereo", "-t", "4", "-c:v", "libx264", "-threads", "2",
                   "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                   str(root / "video.mp4")])
    media_command(["ffmpeg", "-v", "error", "-nostdin", "-i", str(root / "video.mp4"),
                   "-frames:v", "1", "-vf", "scale=1280:720", str(root / "thumbnail.jpg")])
    return {"created": str(root)}
