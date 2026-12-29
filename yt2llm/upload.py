"""CLI-only writer. Never imported by the MCP server. One private video per channel/file."""
import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .media import check, member, small
from .youtube import API, CHANNEL, UPLOAD, VIDEO, call, payload

CHUNK = 8 * 1024 * 1024
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"


def home():
    folder = Path(os.getenv("YT2LLM_HOME", "~/.local/state/yt2llm")).expanduser()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_mode & 0o077:
        raise ValueError("请给 YT2LLM_HOME 使用独立、权限为 0700 的目录")
    return folder


def save(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(value, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def login(client_file):
    from google_auth_oauthlib.flow import InstalledAppFlow
    target = home() / "oauth.json"
    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), scopes=[SCOPE])
    cred = flow.run_local_server(host="127.0.0.1", port=0, timeout_seconds=300,
                                 authorization_prompt_message=None)
    if not cred or not cred.refresh_token:
        raise ValueError("未取得可刷新的授权，请核对 OAuth 设置")
    save(target, json.loads(cred.to_json()))
    return {"authorized": True}


def token():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    path = home() / "oauth.json"
    if not path.is_file():
        raise ValueError("请先由频道持有人运行 login")
    cred = Credentials.from_authorized_user_file(str(path), [SCOPE])
    if not cred.valid:
        cred.refresh(Request())
        save(path, json.loads(cred.to_json()))
    return cred.token


def session_url(value):
    parsed = urlsplit(value or "")
    if (parsed.scheme != "https" or parsed.netloc not in
            {"www.googleapis.com", "youtube.googleapis.com", "upload.youtube.com"}
            or parsed.path != "/upload/youtube/v3/videos" or not parsed.query):
        raise ValueError("上传会话地址异常，已停止")
    return value


@contextlib.contextmanager
def locked(path):
    import fcntl
    with path.with_suffix(".lock").open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("相同视频正在上传") from None
        yield


class Uploader:
    def __init__(self, client, token_fn=token):
        self.client = client
        self.token_fn = token_fn

    def request(self, method, url, **kw):
        headers = kw.pop("headers", {})
        headers["Authorization"] = "Bearer " + self.token_fn()
        return call(self.client, method, url, headers=headers, **kw)

    def get(self, resource, **params):
        return payload(self.request("GET", API + resource, params=params))["items"]

    def channel(self):
        rows = self.get("channels", part="snippet", mine="true")
        if len(rows) != 1:
            raise ValueError("无法唯一确定频道，请重新选择授权频道")
        return {"id": rows[0]["id"], "title": rows[0]["snippet"]["title"]}

    def private(self, root, channel, confirm):
        root = Path(root)
        report, _ = check(root)
        if confirm != report["fingerprint"]:
            raise ValueError("成片或投稿资料已变动，请重新 check 并核对完整指纹")
        if not CHANNEL.fullmatch(channel) or self.channel()["id"] != channel:
            raise ValueError("频道不匹配，未上传")
        path = home() / (channel + "-" + report["sha256"]["video.mp4"] + ".json")
        with locked(path):
            state = {"fingerprint": confirm, "captions": {}}
            if path.exists():
                state = json.loads(path.read_text())
                if state["fingerprint"] != confirm:
                    raise ValueError("该频道已有同一成片的其他版本，请先在 Studio 核对，拒绝重复新建")
            video = member(root, "video.mp4")
            if "id" not in state:
                with video.open("rb") as stream:
                    stat = os.fstat(stream.fileno())
                    if hashlib.file_digest(stream, "sha256").hexdigest() != report["sha256"]["video.mp4"]:
                        raise ValueError("确认后视频已变动，上传中止")
                    self.transfer(stream, stat, report["metadata"], state, path)
            vid = state["id"]
            self.verify(vid, channel)
            cover = report["thumbnail"]
            if cover and not state.get("cover"):
                data = self.attachment(root, report, cover)
                mime = "image/jpeg" if cover.endswith("jpg") else "image/png"
                result = payload(self.request("POST", UPLOAD + "thumbnails/set",
                    params={"videoId": vid, "uploadType": "media"},
                    headers={"Content-Type": mime}, content=data))
                if not result.get("items"):
                    raise ValueError("封面未确认，重新运行可覆盖同一视频的封面")
                state["cover"] = True
                save(path, state)
            for lang in report["captions"]:
                if lang not in state["captions"]:
                    self.caption(root, report, lang, state, path)
            status = self.verify(vid, channel)
            return {"video_id": vid, "privacy": "private", "upload_status": status,
                    "thumbnail": state.get("cover", False), "captions": state["captions"]}

    @staticmethod
    def attachment(root, report, name):
        path = member(root, name)
        data = small(path, 4 << 20)
        if hashlib.sha256(data).hexdigest() != report["sha256"][name]:
            raise ValueError("附件已变动，已停止")
        return data

    def verify(self, vid, channel):
        rows = self.get("videos", part="snippet,status", id=vid)
        if (len(rows) != 1 or rows[0]["id"] != vid or rows[0]["snippet"]["channelId"] != channel
                or rows[0]["status"]["privacyStatus"] != "private"):
            raise ValueError("视频、频道或私密状态无法核实，停止写入，请稍后重试")
        status = rows[0]["status"]["uploadStatus"]
        if status not in ("uploaded", "processed"):
            raise ValueError("YouTube 未接受视频，请检查 Studio")
        return status

    def transfer(self, f, initial, body, state, path):
        size = initial.st_size
        resume = "session" in state
        if not resume:
            resp = self.request("POST", UPLOAD + "videos", json=body,
                params={"part": ",".join(body), "uploadType": "resumable", "notifySubscribers": "false"},
                headers={"X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})
            if resp.status_code not in (200, 201):
                payload(resp)
                raise ValueError("初始化上传失败")
            state["session"] = session_url(resp.headers.get("Location"))
            save(path, state)
        url = session_url(state["session"])
        offset = 0
        while True:
            if resume:
                data = b""
                span = f"bytes */{size}"
            else:
                f.seek(offset)
                data = f.read(CHUNK)
                stat = os.fstat(f.fileno())
                if not data or (initial.st_size, initial.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                    raise ValueError("上传期间文件变动，已停止")
                span = f"bytes {offset}-{offset + len(data) - 1}/{size}"
            resp = self.request("PUT", url, content=data,
                                headers={"Content-Range": span, "Content-Type": "video/mp4"})
            if resp.status_code in (200, 201):
                result = payload(resp)
                if not VIDEO.fullmatch(result.get("id", "")):
                    raise ValueError("视频编号未知，保留会话以便核对")
                state["id"] = result["id"]
                state.pop("session")
                save(path, state)
                return
            if resp.status_code in (404, 410):
                raise ValueError("会话已失效，请在 Studio 核对是否已上传，未自动新建")
            if resp.status_code != 308:
                payload(resp)
                raise ValueError("上传结果异常")
            received = resp.headers.get("Range")
            if received and not re.fullmatch(r"bytes=0-\d+", received):
                raise ValueError("无法确定服务端收到的范围")
            next_byte = int(received.split("-")[1]) + 1 if received else 0
            if next_byte >= size or (not resume and not offset < next_byte <= offset + len(data)):
                raise ValueError("服务端进度异常，保留会话等待核对")
            if "location" in resp.headers:
                state["session"] = url = session_url(resp.headers["location"])
                save(path, state)
            delay = resp.headers.get("retry-after", "0")
            if not delay.isdigit() or int(delay) > 60:
                raise ValueError("服务器要求稍后重试，会话已保存")
            time.sleep(int(delay))
            offset, resume = next_byte, False

    def caption(self, root, report, lang, state, path):
        name = "yt2llm-" + lang + "-" + report["sha256"][lang + ".srt"][:12]
        vid = state["id"]
        existing = self.get("captions", part="snippet", videoId=vid)
        matches = [r for r in existing if r["snippet"]["name"] == name and
                   r["snippet"]["language"].lower() == lang.lower()]
        if len(matches) == 1:
            cid = matches[0]["id"]
        elif matches or state.get("pending") == lang:
            raise ValueError(f"{lang} 字幕提交结果不明，稍后复核，未重复提交")
        else:
            data = self.attachment(root, report, lang + ".srt")
            boundary = uuid.uuid4().hex
            meta = {"snippet": {"videoId": vid, "language": lang, "name": name, "isDraft": True}}
            part = b"--" + boundary.encode()
            body = (part + b"\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                    + json.dumps(meta).encode() + b"\r\n" + part
                    + b"\r\nContent-Type: application/octet-stream\r\n\r\n" + data
                    + b"\r\n" + part + b"--\r\n")
            state["pending"] = lang
            save(path, state)
            resp = self.request("POST", UPLOAD + "captions", content=body,
                params={"part": "snippet", "uploadType": "multipart"},
                headers={"Content-Type": "multipart/related; boundary=" + boundary})
            if resp.status_code in (400, 401, 403, 404, 413, 429):
                state.pop("pending")
                save(path, state)
            cid = payload(resp)["id"]
        state["captions"][lang] = cid
        state.pop("pending", None)
        save(path, state)


def run(cmd, args):
    if cmd == "login":
        return login(args.client)
    with httpx.Client(timeout=120) as client:
        api = Uploader(client)
        if cmd == "channel":
            return api.channel()
        return api.private(args.folder, args.channel, args.confirm)
