"""Only fixed Google endpoints. User-provided URLs are parsed, never fetched."""
import html
import math
import os
import re
from urllib.parse import parse_qs, urlsplit

import httpx

API = "https://youtube.googleapis.com/youtube/v3/"
UPLOAD = "https://youtube.googleapis.com/upload/youtube/v3/"
VIDEO = re.compile(r"[\w-]{11}", re.ASCII)
CHANNEL = re.compile(r"UC[\w-]{22}", re.ASCII)


def video_id(value):
    value = value.strip()
    if VIDEO.fullmatch(value):
        return value
    url = urlsplit(value if "://" in value else "https://" + value)
    if url.scheme not in ("http", "https") or url.username is not None or url.port:
        raise ValueError("无效的 YouTube 链接")
    parts = url.path.strip("/").split("/")
    host = url.hostname
    vid = ""
    if host in ("youtu.be", "www.youtu.be") and len(parts) == 1:
        vid = parts[0]
    elif host in ("youtube.com", "www.youtube.com", "music.youtube.com", "m.youtube.com",
                  "www.youtube-nocookie.com", "youtube-nocookie.com"):
        if parts == ["watch"]:
            values = parse_qs(url.query).get("v", [])
            if len(values) == 1:
                vid = values[0]
        elif len(parts) == 2 and parts[0] in ("embed", "shorts", "live"):
            vid = parts[1]
    if not VIDEO.fullmatch(vid):
        raise ValueError("请输入视频 ID、watch、youtu.be、Shorts、live 或 embed 链接")
    return vid


def payload(response):
    if 200 <= response.status_code < 300:
        try:
            data = response.json()
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        raise ValueError("服务端没有返回预期的 JSON 对象")
    reason = ""
    try:
        code = response.json()["error"]["errors"][0]["reason"]
        if re.fullmatch("[a-zA-Z0-9_]{1,80}", code):
            reason = " " + code
    except (ValueError, KeyError, TypeError, IndexError):
        pass
    raise ValueError(f"YouTube HTTP {response.status_code}{reason}")


def call(client, method, url, **kw):
    try:
        return client.request(method, url, follow_redirects=False, **kw)
    except httpx.HTTPError:
        raise ValueError("无法确认网络请求结果，检查连接后重试") from None


def credential(name):
    value = os.environ.get(name)
    if value and not re.fullmatch(r"[!-~]{1,8192}", value):
        raise ValueError("请检查观看服务凭据格式")
    return value


def lookup(video, *, client=None):
    vid = video_id(video)
    watch = "https://www.youtube.com/watch?v=" + vid
    if client is None:
        with httpx.Client(timeout=15) as c:
            return lookup(vid, client=c)
    data = payload(call(client, "GET", "https://www.youtube.com/oembed",
                        params={"url": watch, "format": "json"}))
    return {"id": vid, "url": watch, "title": data["title"],
            "author": data["author_name"], "channel": data.get("author_url"),
            "thumbnail": data.get("thumbnail_url")}


def public(kind, value, limit=10, page="", *, client=None):
    key = credential("YT2LLM_API_KEY")
    if not key:
        raise ValueError("需要 YT2LLM_API_KEY，普通链接用 info 无需密钥")
    if not 1 <= limit <= 50 or len(page) > 1024:
        raise ValueError("每页 1–50 条，请检查分页参数")
    params = {"part": "snippet", "maxResults": limit}
    if page:
        params["pageToken"] = page
    if kind == "search":
        if not value.strip() or len(value) > 300:
            raise ValueError("请输入 1–300 个字符的关键词")
        params.update(q=value, type="video")
        resource = "search"
    elif kind == "channel":
        if CHANNEL.fullmatch(value):
            params = {"part": "snippet,contentDetails", "id": value}
        elif re.fullmatch(r"@[^\s/?#]{1,100}", value):
            params = {"part": "snippet,contentDetails", "forHandle": value}
        else:
            raise ValueError("需要 UC 频道 ID 或 @频道名")
        resource = "channels"
    elif kind == "comments":
        params.update(videoId=video_id(value), textFormat="plainText", order="time")
        resource = "commentThreads"
    elif kind == "details":
        params = {"part": "snippet,contentDetails,statistics", "id": video_id(value)}
        resource = "videos"
    else:
        raise ValueError("不支持的查询")
    if client is None:
        with httpx.Client(timeout=20) as c:
            return public(kind, value, limit, page, client=c)
    result = payload(call(client, "GET", API + resource, params=params,
                          headers={"X-Goog-Api-Key": key}))
    items = []
    for item in result.get("items", []):
        sn = item["snippet"]
        if kind == "channel":
            items.append({"id": item["id"], "title": sn["title"],
                          "description": sn.get("description", ""),
                          "uploads": item["contentDetails"]["relatedPlaylists"]["uploads"]})
        elif kind == "comments":
            top = sn["topLevelComment"]
            msg = top["snippet"]
            items.append({"id": top["id"], "author": msg["authorDisplayName"],
                          "text": msg["textDisplay"], "published": msg["publishedAt"],
                          "replies": sn.get("totalReplyCount", 0)})
        else:
            vid = item["id"] if kind == "details" else item["id"]["videoId"]
            row = {"id": vid, "title": html.unescape(sn["title"]) if kind == "search" else sn["title"],
                   "channel": sn["channelTitle"], "channel_id": sn.get("channelId"),
                   "published": sn["publishedAt"],
                   "description": sn.get("description", "")}
            if kind == "details":
                row.update(duration=item["contentDetails"]["duration"],
                           statistics=item.get("statistics", {}))
            items.append(row)
    return {"items": items, "next_page": result.get("nextPageToken")}


def feed(channel, limit=10, *, client=None):
    """YouTube's public channel Atom feed (recent items, not personalized recommendations)."""
    from xml.etree import ElementTree as ET
    if not CHANNEL.fullmatch(channel) or not 1 <= limit <= 15:
        raise ValueError("需要 UC 开头的频道 ID，最多取 15 条")
    if client is None:
        with httpx.Client(timeout=15) as c:
            return feed(channel, limit, client=c)
    resp = call(client, "GET", "https://www.youtube.com/feeds/videos.xml",
                params={"channel_id": channel})
    if resp.status_code != 200:
        raise ValueError(f"频道订阅源 HTTP {resp.status_code}")
    if len(resp.content) > 2 << 20 or b"<!DOCTYPE" in resp.content.upper():
        raise ValueError("频道订阅源异常")
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError:
        raise ValueError("频道订阅源格式异常") from None
    atom = "{http://www.w3.org/2005/Atom}"
    yt = "{http://www.youtube.com/xml/schemas/2015}"
    if root.tag != atom + "feed" or root.findtext(yt + "channelId") not in (channel, channel[2:]):
        raise ValueError("订阅源与指定频道不匹配")
    items = []
    for entry in root.findall(atom + "entry")[:limit]:
        vid = entry.findtext(yt + "videoId", "")
        if VIDEO.fullmatch(vid):
            items.append({"id": vid, "url": "https://www.youtube.com/watch?v=" + vid,
                          "title": entry.findtext(atom + "title"),
                          "published": entry.findtext(atom + "published")})
    return {"channel": channel, "name": root.findtext(atom + "title"), "items": items}


def captions(video, track="", start=0, seconds=60, keyword="", *, client=None):
    """Use only the watching credentials. Do not load or refresh upload tokens."""
    from .media import parse_srt, select_cues

    vid = video_id(video)
    token = credential("YT2LLM_CAPTION_TOKEN")
    key = credential("YT2LLM_API_KEY")
    if track and not token:
        raise ValueError("下载字幕需要独立 OAuth 授权及视频字幕编辑权限，可以改读本地 SRT")
    if not token and not key:
        raise ValueError("列出字幕轨需要 API 密钥或独立字幕授权")
    if not math.isfinite(start) or start < 0 or not 0 < seconds <= 600:
        raise ValueError("字幕窗口应为 0–600 秒之间的正数，起点非负")
    headers = {"Authorization": f"Bearer {token}"} if token else {"X-Goog-Api-Key": key}
    if client is None:
        with httpx.Client(timeout=20) as c:
            return captions(vid, track, start, seconds, keyword, client=c)
    data = payload(call(client, "GET", API + "captions", headers=headers,
                        params={"part": "snippet", "videoId": vid}))
    tracks = [{"id": row["id"], "language": row["snippet"]["language"],
               "name": row["snippet"].get("name"), "kind": row["snippet"].get("trackKind")}
              for row in data.get("items", []) if row["snippet"]["videoId"] == vid]
    if not track:
        return {"video": vid, "tracks": tracks, "oauth_configured": bool(token)}
    if not re.fullmatch(r"[a-zA-Z0-9_.=-]{1,512}", track) or track not in {r["id"] for r in tracks}:
        raise ValueError("该视频没有指定的可用字幕轨")
    response = call(client, "GET", API + "captions/" + track, headers=headers, params={"tfmt": "srt"})
    if response.status_code != 200:
        raise ValueError(f"下载字幕 HTTP {response.status_code}，请核对字幕编辑权限及授权有效期")
    if len(response.content) > 4 << 20:
        raise ValueError("字幕超过 4 MiB")
    cues = parse_srt(response.content, "YouTube", None)
    return {"video": vid, "track": track, "cues": select_cues(cues, start, seconds, keyword)}
