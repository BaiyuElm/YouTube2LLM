"""One-time owner input in the Studio desktop network, separate from MCP and Chrome."""
import argparse
import html
import os
import re
import secrets
import tempfile
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

STORE = Path(__file__).resolve().parent / "private" / "viewer"
KEY = "YT2LLM_API_KEY"
PAGE = """<!doctype html><html lang="zh"><meta charset="utf-8">
<title>YouTube2LLM · 本机授权</title>
<style>
body{background:#f2f5f9;color:#192842;font:17px/1.7 sans-serif}
main{max-width:560px;background:white;margin:8vh auto;padding:42px;border-radius:15px}
b{color:#075f62}h1{font-size:27px}input,button{font:inherit;padding:10px;border-radius:6px}
input{width:96%;border:1px solid #8398ae}button{margin-top:20px;padding:8px 20px;background:#075f62;
border:none;color:white}small{color:#546579}
</style><main><b>YouTube2LLM · 白榆工作室</b><h1>{title}</h1>{body}</main></html>"""
FORM = """<p>开启白榆桌面的「登录保护」，从 Google Cloud 复制仅限 YouTube Data API v3 的标准 API 密钥。</p>
<form method="post" action="/" autocomplete="off">
<input type="hidden" name="csrf" value="{csrf}">
<label>API 密钥<input name="key" type="password" autocomplete="new-password" required
maxlength="160" spellcheck="false"></label>
<button type="submit">保存到本项目</button></form>
<p><small>仅写入本地私有文件，已有密钥不会被覆盖。保存后请关闭此窗口，清除剪贴板并关闭密钥弹窗。</small></p>"""


def install(directory, value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{30,160}", value):
        raise ValueError("请复制完整的标准 API 密钥")
    if directory.is_symlink() or directory.parent.is_symlink() or directory.stat().st_mode & 0o077:
        raise ValueError("请检查私有目录权限")
    with tempfile.NamedTemporaryFile(dir=directory, mode="w") as f:
        f.write(value)
        f.flush()
        os.fsync(f.fileno())
        os.link(f.name, directory / KEY)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def show(self, title, body, status=200):
        page = PAGE.replace("{title}", html.escape(title)).replace("{body}", body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(page)

    def valid(self):
        return self.path == "/" and self.headers.get("Host") == self.server.host

    def do_GET(self):
        if not self.valid():
            return self.show("地址无效", "", 404)
        self.show("连接 YouTube Data API", FORM.format(csrf=self.server.csrf))

    def do_POST(self):
        if (not self.valid() or self.headers.get("Origin") != "http://" + self.server.host
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or self.headers.get("Transfer-Encoding")):
            return self.show("来源无效", "", 403)
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 1 <= length <= 1024:
                raise ValueError
            args = parse_qs(self.rfile.read(length).decode("ascii"), max_num_fields=2)
            if args.get("csrf") != [self.server.csrf] or len(args.get("key", [])) != 1:
                return self.show("请重新打开授权页", "", 403)
            install(self.server.directory, args["key"][0].strip())
        except ValueError:
            return self.show("格式或目录权限有误，请检查", FORM.format(csrf=self.server.csrf), 400)
        except OSError:
            return self.show("未保存，请检查是否已有密钥及文件权限", "", 409)
        self.server.saved = True
        self.show("已保存在 YouTube2LLM", "<p>请关闭本窗口和 Google 密钥弹窗，清除剪贴板后退出登录保护。服务重启后会验证 API。</p>")


class LocalSetup(HTTPServer):
    def __init__(self, directory, port=0):
        super().__init__(("127.0.0.1", port), Handler)
        self.directory = directory
        self.host = f"127.0.0.1:{self.server_port}"
        self.csrf = secrets.token_urlsafe(32)
        self.saved = False
        self.timeout = 1

    def handle_error(self, request, client_address):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    os.umask(0o077)
    if (STORE / KEY).exists():
        raise SystemExit("已配置密钥，未覆盖")
    with LocalSetup(STORE, args.port) as server:
        print("http://" + server.host + "/", flush=True)
        deadline = time.monotonic() + 600
        while not server.saved and time.monotonic() < deadline:
            server.handle_request()


if __name__ == "__main__":
    main()
