"""One private Streamable HTTP endpoint and a Studio terminal client for it."""
import argparse
import asyncio
import base64
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .knowledge import VERSION, Knowledge
from .server import server

# Virtual Host for FastMCP's loopback allowlist. Transport always uses the Unix socket.
URL = "http://127.0.0.1:8000"
SOCKET = Path(".baiyu-workspace/yt2llm-runtime/mcp.sock")
DATA = Path("private/viewer")
WEB = SOCKET.parent / "edge" / "web.sock"


def private_dir(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise ValueError("私有目录须为 0700")
    return directory


def health(release):
    return {"release": release, "ffmpeg": bool(shutil.which("ffmpeg")),
            "ffprobe": bool(shutil.which("ffprobe")),
            "api_key": bool(os.environ.get("YT2LLM_API_KEY")),
            "caption_oauth": bool(os.environ.get("YT2LLM_CAPTION_TOKEN"))}


def application(root, state, release):
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    if not root.is_dir() or root.is_symlink():
        raise ValueError("请准备本项目的 bundles 目录")
    backend = Knowledge(root.resolve().parent)
    installed = backend if backend.installed() else None
    app = server(root, state, installed).streamable_http_app()

    async def status(request):
        info = {**health(release), "knowledge": VERSION if installed else None}
        if (DATA / "enable-web").is_file():
            from .edge import diagnostics
            info["web_counts"] = diagnostics()
        return JSONResponse(info)

    app.routes.append(Route("/health", status))
    return app


def clear_socket(path):
    if path.is_symlink():
        raise ValueError("套接字不能使用链接")
    if path.is_socket():
        path.unlink()
    elif path.exists():
        raise ValueError("套接字位置被占用")


def worker(release):
    import uvicorn

    private_dir(SOCKET.parent)
    private_dir(DATA)
    for name in ("YT2LLM_API_KEY", "YT2LLM_CAPTION_TOKEN"):
        path = DATA / name
        if path.is_symlink():
            raise ValueError("服务密钥文件不能使用链接")
        if path.exists():
            if not path.is_file() or path.stat().st_mode & 0o077 or path.stat().st_size > 8192:
                raise ValueError("请检查服务密钥文件权限及大小")
            value = path.read_text().strip()
            if not value or not value.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in value):
                raise ValueError("请检查服务密钥格式")
            os.environ[name] = value
    app = application(Path("bundles"), DATA / "progress", release)
    clear_socket(SOCKET)
    edge = None
    if (DATA / "enable-web").is_file():
        from .edge import application as web_application
        private_dir(WEB.parent)
        clear_socket(WEB)
        web = web_application(private_dir(DATA / "oauth"), SOCKET)
        edge = uvicorn.Server(uvicorn.Config(web, uds=str(WEB), access_log=False, log_config=None,
                                             proxy_headers=False, timeout_graceful_shutdown=5))
        thread = threading.Thread(target=edge.run, daemon=True)
        thread.start()
    print("youtube2llm starting", release[:12], flush=True)
    # Directory mode 0700 protects the UDS, including when uvicorn sets mode 0666.
    uvicorn.run(app, uds=str(SOCKET), access_log=False, log_config=None,
                timeout_graceful_shutdown=50)
    if edge:
        edge.should_exit = True
        thread.join(timeout=7)
    print("youtube2llm stopped", flush=True)


async def rpc(client, tool, arguments):
    async with (
        streamable_http_client(URL + "/mcp", http_client=client,
                               terminate_on_close=False) as (reader, writer, _),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        if not tool:
            return [t.name for t in (await session.list_tools()).tools]
        return await session.call_tool(tool, arguments)


def extract(result):
    """Never put base64 in terminal logs. Write media only into a fresh private folder."""
    output = []
    if result.structuredContent is not None and not result.isError:
        output.append(result.structuredContent)
    folder = None
    for index, block in enumerate(result.content):
        if block.type == "text":
            if result.structuredContent is not None and not result.isError:
                continue
            try:
                output.append(json.loads(block.text))
            except ValueError:
                output.append(block.text)
        elif block.type in ("image", "audio"):
            if folder is None:
                folder = Path(tempfile.mkdtemp(dir=private_dir(DATA / "samples")))
            suffix = {"image/png": ".png", "image/jpeg": ".jpg", "audio/wav": ".wav"}.get(block.mimeType, ".bin")
            path = folder / (str(index) + suffix)
            path.write_bytes(base64.b64decode(block.data, validate=True))
            output.append({"path": os.path.relpath(path), "mime": block.mimeType,
                           "bytes": path.stat().st_size})
    return output


async def client_call(tool, arguments):
    transport = httpx.AsyncHTTPTransport(uds=str(SOCKET))
    async with httpx.AsyncClient(transport=transport, timeout=120, trust_env=False) as client:
        if not tool:
            status = (await client.get(URL + "/health")).raise_for_status().json()
            status["tools"] = await rpc(client, "", {})
            if (DATA / "enable-web").is_file():
                transport = httpx.AsyncHTTPTransport(uds=str(WEB))
                async with httpx.AsyncClient(transport=transport, trust_env=False) as public:
                    check = await public.post("http://youtube.example.invalid/youtube/mcp")
                    if check.status_code != 401 or "resource_metadata=" not in check.headers.get("www-authenticate", ""):
                        raise ValueError("OAuth 入口未就绪")
                    status["web"] = "401 + OAuth"
            return status, int(not (status["ffmpeg"] and status["ffprobe"] and "watch_next" in status["tools"]))
        result = await rpc(client, tool, arguments)
        return extract(result), int(result.isError)


def main():
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["worker", "health", "call"])
    parser.add_argument("name", nargs="?", default="")
    parser.add_argument("params", nargs="?", default="{}")
    args = parser.parse_args()
    try:
        if args.action == "worker":
            worker(args.name)
            return 0
        params = json.loads(args.params)
        if not isinstance(params, dict) or (args.action == "call" and not args.name):
            parser.error("call 需要工具名和可选的 JSON 对象")
        result, code = asyncio.run(client_call(args.name, params))
        print(json.dumps(result, ensure_ascii=False))
        return code
    except Exception as exc:  # noqa: BLE001 - never log transport details or credentials
        print("youtube2llm", args.action, type(exc).__name__,
              "请检查服务状态、配置权限和调用参数", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
