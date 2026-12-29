"""Authenticated, path-limited bridge. Only this second Unix socket faces the host relay."""

import asyncio
import json
from collections import Counter
from threading import Lock

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import authorization as auth
from .youtube import video_id

TOOLS = frozenset(
    [
        "youtube_open",
        "youtube_channel",
        "youtube_captions",
        "youtube_info",
        "youtube_feed",
        "youtube_search",
        "youtube_details",
        "youtube_comments",
        "get_progress",
        "set_progress",
        "forget_progress",
        "watch_next",
        "review_episode",
        "read_subtitles",
        "read_local_media",
        "knowledge_tools",
        "knowledge_call",
        "knowledge_watch",
        "video_shelf",
        "edit_memory",
        "search_memory",
        "video_memory",
        "video_coverage",
        "search_video",
        "video_timeline",
        "clear_index",
        "scene_changes",
        "scan_text",
        "audio_features",
        "index_video",
    ]
)
METHODS = {
    "initialize",
    "notifications/initialized",
    "notifications/cancelled",
    "ping",
    "tools/list",
    "tools/call",
    "prompts/list",
    "resources/list",
    "resources/templates/list",
}
HEADERS = {"content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id"}
WRITES = {"forget_progress", "set_progress", "watch_next", "knowledge_watch"}
LOCAL_EDITS = {"video_shelf", "edit_memory", "clear_index"}
ANALYSIS = {"scene_changes", "scan_text", "audio_features", "index_video"}
WRITES.update(LOCAL_EDITS | {"index_video"})
WEB_KNOWLEDGE = ("get_video_info", "get_transcript")
LOCK = Lock()
COUNTS = Counter()
DIAGNOSTIC_LABELS = METHODS | {"server/discover", "events/list", "batch", "invalid", "unsupported"}


def count(method, status):
    # No arguments, account identifiers, headers, query strings or arbitrary input.
    with LOCK:
        COUNTS[f"{method if method in DIAGNOSTIC_LABELS else 'other'} {int(status)}"] += 1


def diagnostics():
    with LOCK:
        return dict(COUNTS)


def web_catalog(payload):
    """Declare the permissions of the public subset independently of the private server."""
    if not isinstance(payload["result"]["tools"], list):
        raise TypeError("invalid tools")
    allowed = []
    for tool in payload["result"]["tools"]:
        name = tool["name"]
        if name not in TOOLS:
            continue
        remote = name.startswith("youtube_") or name in ANALYSIS or name in {"knowledge_watch", "knowledge_call"}
        tool["annotations"] = {
            "readOnlyHint": name not in WRITES,
            "destructiveHint": name == "forget_progress" or name in LOCAL_EDITS,
            "openWorldHint": remote,
        }
        tool["securitySchemes"] = [{"type": "oauth2", "scopes": [auth.SCOPE]}]
        tool.setdefault("_meta", {})["securitySchemes"] = tool["securitySchemes"]
        if name == "knowledge_call":
            tool["description"] = (
                "Read authorized YouTube video information or a transcript. Web access is read-only."
            )
            tool["inputSchema"]["properties"]["tool"]["enum"] = list(WEB_KNOWLEDGE)
        if name == "knowledge_tools":
            tool["description"] = "List the two web Knowledge tools or inspect one input schema."
            tool["inputSchema"]["properties"]["tool"]["enum"] = ["", *WEB_KNOWLEDGE]
        allowed.append(tool)
    payload["result"]["tools"] = allowed
    with LOCK:
        COUNTS["catalog_size"] = len(allowed)
    return payload


def web_knowledge(result):
    """Only expose supported names in both representations of the directory."""
    content = result["content"]
    catalog = result.get("structuredContent") or json.loads(content[0]["text"])
    if not isinstance(catalog["tools"], list):
        raise TypeError("invalid Knowledge tools")
    names = [name for name in WEB_KNOWLEDGE if name in catalog["tools"]]
    public = {"version": catalog["version"], "tools": names, "count": len(names)}
    result["content"] = [{"type": "text", "text": json.dumps(public)}]
    if "structuredContent" in result:
        result["structuredContent"] = public


def inspect_payload(message, payload):
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        raise ValueError("invalid RPC response")
    if "error" in payload:
        with LOCK:
            COUNTS["rpc_error"] += 1
        if message["method"] == "tools/list":
            raise ValueError("catalog failed")
        return payload
    if message["method"] == "tools/list":
        return web_catalog(payload)
    result = payload["result"]
    params = message["params"]
    if result.get("isError"):
        with LOCK:
            COUNTS["tool_error"] += 1
    elif params["name"] == "knowledge_tools" and not params.get("arguments", {}).get("tool"):
        web_knowledge(result)
    blocks = Counter(b["type"] for b in result["content"] if b["type"] in ("image", "audio", "text"))
    with LOCK:
        COUNTS.update({f"blocks_{kind}": n for kind, n in blocks.items()})
    return payload


def permitted(message):
    if not isinstance(message, dict) or message.get("method") not in METHODS:
        return False
    if message["method"] != "tools/call":
        return True
    params = message.get("params", {})
    if not isinstance(params, dict) or params.get("name") not in TOOLS:
        return False
    if params["name"] not in ("knowledge_call", "knowledge_tools"):
        return True
    args = params.get("arguments", {})
    if not isinstance(args, dict):
        return False
    if params["name"] == "knowledge_tools":
        return args.get("tool", "") in ("", *WEB_KNOWLEDGE)
    if args.get("tool") not in WEB_KNOWLEDGE:
        return False
    nested = args.get("arguments")
    if not isinstance(nested, dict) or not isinstance(nested.get("video"), str):
        return False
    if set(nested) - {"video", "language", "format", "startTime", "endTime"}:
        return False
    nested["video"] = video_id(nested["video"])
    return True


def application(home, socket, transport=None):
    store = auth.Grants(home)
    upstream = "http://127.0.0.1:8000/mcp"

    async def bridge(request):
        auth_headers = request.headers.getlist("authorization")
        if (
            len(auth_headers) != 1
            or auth_headers[0][:7].lower() != "bearer "
            or store.read("access", auth_headers[0][7:]) != auth.GRANT
        ):
            count("other", 401)
            return JSONResponse(
                {"error": "invalid_token"},
                401,
                headers={
                    **auth.NO_CACHE,
                    "WWW-Authenticate": f'Bearer resource_metadata="{auth.ORIGIN + auth.META}", '
                    f'scope="{auth.SCOPE}"',
                },
            )
        body = b""
        method = "other"
        if request.method == "POST":
            try:
                message = json.loads(await request.body())
                if isinstance(message, list) and len(message) == 1:
                    count("batch", 1)
                    message = message[0]
                if not isinstance(message, dict) or not isinstance(message.get("method"), str):
                    count("batch" if isinstance(message, list) else "invalid", 400)
                    return Response(status_code=400)
                method = message["method"]
                if method not in METHODS:
                    # The installed MCP SDK speaks the initialize handshake. Discovery probes
                    # must see JSON-RPC Method not found, not an HTTP access-denied error.
                    label = method if method in DIAGNOSTIC_LABELS else "unsupported"
                    if "id" not in message:
                        count(label, 202)
                        return Response(status_code=202, headers=auth.NO_CACHE)
                    count(label, -32601)
                    return JSONResponse(
                        {"jsonrpc": "2.0", "id": message["id"],
                         "error": {"code": -32601, "message": "Method not found"}},
                        headers=auth.NO_CACHE,
                    )
                if not permitted(message):
                    count(method, 403)
                    return JSONResponse({"error": "forbidden"}, 403, headers=auth.NO_CACHE)
                # Re-encode the validated representation so the two parsers cannot disagree.
                body = json.dumps(message, allow_nan=False).encode()
            except (ValueError, TypeError, RecursionError):
                count("other", 400)
                return Response(status_code=400)
        headers = {k: v for k, v in request.headers.items() if k in HEADERS}
        if request.method == "POST":
            headers["accept"] = "application/json, text/event-stream"
        client = httpx.AsyncClient(
            transport=transport or httpx.AsyncHTTPTransport(uds=str(socket)), trust_env=False, timeout=95
        )
        try:
            req = client.build_request(request.method, upstream, headers=headers, content=body)
            result = await client.send(req, stream=True)
        except (httpx.HTTPError, asyncio.CancelledError) as exc:
            await client.aclose()
            if isinstance(exc, asyncio.CancelledError):
                raise
            count(method, 503)
            return Response(status_code=503)

        async def cleanup():
            await result.aclose()
            await client.aclose()

        count(method, result.status_code)
        is_json = result.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json"
        catalog = method == "tools/list" or (
            method == "tools/call" and message["params"]["name"] == "knowledge_tools"
        )
        if catalog or (method == "tools/call" and is_json and result.status_code == 200):
            try:
                if result.status_code != 200:
                    return Response(status_code=result.status_code if result.status_code >= 400 else 502)
                if not is_json:
                    raise ValueError("unexpected catalog transport")
                data = inspect_payload(message, json.loads(await result.aread()))
                headers = {k: v for k, v in result.headers.items() if k.startswith("mcp-")}
                return JSONResponse(data, headers={**headers, **auth.NO_CACHE})
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError, httpx.HTTPError):
                count("invalid", 502)
                return JSONResponse({"error": "invalid_upstream_response"}, 502, headers=auth.NO_CACHE)
            finally:
                await cleanup()
        headers = {k: v for k, v in result.headers.items() if k in HEADERS | {"allow"}}
        return StreamingResponse(
            result.aiter_bytes(),
            result.status_code,
            headers={**headers, **auth.NO_CACHE},
            background=BackgroundTask(cleanup),
        )

    app = Starlette(
        routes=[*auth.routes(store), Route("/youtube/mcp", bridge, methods=["POST", "GET", "DELETE"])]
    )
    app.router.redirect_slashes = False

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["youtube.example.invalid"], www_redirect=False)
    return app
