"""Single-owner OAuth for ChatGPT. No Google or Studio credentials are accepted."""

import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode

from oauthlib.oauth2 import OAuth2Error, RequestValidator, WebApplicationServer
from starlette.exceptions import HTTPException
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

ORIGIN = "https://youtube.example.invalid"
ISSUER = ORIGIN + "/youtube"
RESOURCE = ISSUER + "/mcp"
META = "/.well-known/oauth-protected-resource/youtube/mcp"
SCOPE = "youtube:watch"
# Pin the production ChatGPT public client and its exact callback. No arbitrary URL fetching.
CLIENT = "https://chatgpt.com/oauth/client.json"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
GRANT = {"iss": ISSUER, "aud": RESOURCE, "scope": SCOPE, "client_id": CLIENT}
NO_CACHE = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
    "style-src 'unsafe-inline'; form-action 'self' https://chatgpt.com",
}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Grants:
    def __init__(self, home):
        self.path = home / "web.sqlite"
        if self.path.is_symlink():
            raise ValueError("授权库路径不能是链接")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS grants (kind TEXT,k TEXT PRIMARY KEY,expires INT,data TEXT)"
            )

    def issue(self, kind, key, lifetime, data):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM grants WHERE expires<=?", (time.time(),))
            if kind == "pair":
                db.execute("DELETE FROM grants WHERE kind='pair'")
            db.execute(
                "INSERT INTO grants VALUES (?,?,?,?)",
                (kind, digest(key), time.time() + lifetime, json.dumps(data)),
            )

    def read(self, kind, key, consume=False):
        if not isinstance(key, str) or not key or len(key) > 512:
            return None
        sql = "grants WHERE kind=? AND k=? AND expires>?"
        sql = "DELETE FROM " + sql + " RETURNING data" if consume else "SELECT data FROM " + sql
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(sql, (kind, digest(key), time.time())).fetchone()
            return json.loads(row[0]) if row else None

    def revoke(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM grants")


class Validator(RequestValidator):
    def __init__(self, store):
        self.store = store

    def validate_client_id(self, client_id, request, *args, **kwargs):
        if client_id != CLIENT:
            return False
        request.client = SimpleNamespace(client_id=CLIENT)
        return True

    authenticate_client_id = validate_client_id

    def client_authentication_required(self, *args, **kwargs):
        return False

    def validate_redirect_uri(self, client_id, redirect_uri, *args, **kwargs):
        return client_id == CLIENT and redirect_uri == CALLBACK

    def confirm_redirect_uri(self, client_id, code, redirect_uri, *args, **kwargs):
        return self.validate_redirect_uri(client_id, redirect_uri)

    def validate_response_type(self, client_id, response_type, *args, **kwargs):
        return response_type == "code"

    def validate_grant_type(self, client_id, grant_type, *args, **kwargs):
        return client_id == CLIENT and grant_type in ("authorization_code", "refresh_token")

    def get_default_scopes(self, *args, **kwargs):
        return [SCOPE]

    def get_original_scopes(self, *args, **kwargs):
        return [SCOPE]

    def validate_scopes(self, client_id, scopes, *args, **kwargs):
        return client_id == CLIENT and scopes == [SCOPE]

    def is_pkce_required(self, *args, **kwargs):
        return True

    def save_authorization_code(self, client_id, code, request, *args, **kwargs):
        self.store.issue("code", code["code"], 90, {"grant": GRANT, "challenge": request.code_challenge})

    def validate_code(self, client_id, code, client, request, *args, **kwargs):
        record = self.store.read("code", code, True)
        if client_id != CLIENT or not record or record["grant"] != GRANT:
            return False
        request.user, request.scopes, request.challenge = "owner", [SCOPE], record["challenge"]
        return True

    def get_code_challenge(self, code, request):
        return request.challenge

    def get_code_challenge_method(self, *args, **kwargs):
        return "S256"

    def invalidate_authorization_code(self, *args, **kwargs):
        pass  # Code redemption uses an atomic DELETE RETURNING.

    def validate_refresh_token(self, refresh_token, client, request, *args, **kwargs):
        request.user = "owner"
        return client.client_id == CLIENT and self.store.read("refresh", refresh_token, True) == GRANT

    def rotate_refresh_token(self, *args, **kwargs):
        return True

    def save_bearer_token(self, token, request, *args, **kwargs):
        self.store.issue("access", token["access_token"], 900, GRANT)
        self.store.issue("refresh", token["refresh_token"], 30 * 86400, GRANT)


def fields(raw):
    pairs = parse_qsl(raw, keep_blank_values=True, max_num_fields=32)
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def invalid():
    return JSONResponse({"error": "invalid_request", "iss": ISSUER}, 400, headers=NO_CACHE)


def routes(store):
    oauth = WebApplicationServer(Validator(store), token_expires_in=900)

    async def resource(request):
        return JSONResponse(
            {
                "resource": RESOURCE,
                "authorization_servers": [ISSUER],
                "scopes_supported": [SCOPE],
                "bearer_methods_supported": ["header"],
            },
            headers=NO_CACHE,
        )

    async def metadata(request):
        return JSONResponse(
            {
                "issuer": ISSUER,
                "authorization_endpoint": ISSUER + "/authorize",
                "token_endpoint": ISSUER + "/token",
                "scopes_supported": [SCOPE],
                "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": ["none"],
                "authorization_response_iss_parameter_supported": True,
                "client_id_metadata_document_supported": True,
            },
            headers=NO_CACHE,
        )

    async def authorize(request):
        try:
            params = fields(request.url.query)
            if (
                params.get("client_id") != CLIENT
                or params.get("redirect_uri") != CALLBACK
                or params.get("response_type") != "code"
                or not params.get("state")
                or params.get("scope", SCOPE) != SCOPE
                or params.get("resource", RESOURCE) != RESOURCE
                or params.get("code_challenge_method") != "S256"
                or not re.fullmatch("[A-Za-z0-9_-]{43}", params.get("code_challenge", ""))
            ):
                return invalid()
            uri = ISSUER + "/authorize?" + urlencode(params)
            oauth.validate_authorization_request(uri)
        except (ValueError, OAuth2Error):
            return invalid()
        nonce = secrets.token_urlsafe(32)
        store.issue("consent", nonce, 600, uri)
        page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>连接 YouTube2LLM</title><style>
body{{margin:12vh auto;max-width:31rem;padding:1.4rem;color:#163836;font:17px/1.7 system-ui}}
input,button{{display:block;box-sizing:border-box;width:100%;padding:14px;border-radius:8px;
border:1px solid #769693;font:inherit;margin-top:12px}}button{{background:#14584f;color:white}}
</style><h1>连接 YouTube2LLM</h1>
<p>允许当前 ChatGPT 连接检索 YouTube、阅读评论、查看获准的音画与本地素材，并读取、保存和删除观看进度。</p>
<p>不授予投稿、账号互动、主机管理或任意知识库写入权限。仅在你刚从 ChatGPT 发起连接时继续。</p>
<form action="/youtube/consent" method="post" autocomplete="off">
<input type="hidden" name="nonce" value="{nonce}">
<label>输入机主终端显示的一次性配对码<input type="password" name="pair" required
autocomplete="one-time-code" maxlength="64"></label><button>允许 ChatGPT 连接</button></form>
<p>取消请关闭本页。不要输入 Google 密钥、密码或其他应用的验证码。</p></html>"""
        # Preserve the browser's Origin on a same-site form POST. Never accept Origin: null.
        response = HTMLResponse(page, headers={**NO_CACHE, "Referrer-Policy": "same-origin"})
        response.set_cookie("__Host-yt2llm", nonce, max_age=600, httponly=True, secure=True, samesite="lax")
        return response

    async def consent(request):
        if request.headers.get("origin") != ORIGIN:
            raise HTTPException(403)
        try:
            data = fields((await request.body()).decode())
            nonce = data.get("nonce", "")
            if not nonce or request.cookies.get("__Host-yt2llm") != nonce:
                return invalid()
            uri = store.read("consent", nonce)
            if not uri:
                return invalid()
            if store.read("pair", data.get("pair", "").strip(), True) != GRANT:
                return HTMLResponse(
                    "<p>配对码无效或已过期，请返回重试。请勿输入账号密码。</p>",
                    status_code=403,
                    headers=NO_CACHE,
                )
            if not store.read("consent", nonce, True):
                return invalid()
            headers, _, status = oauth.create_authorization_response(
                uri, scopes=[SCOPE], credentials={"user": "owner"}
            )
            location = headers.get("Location", "")
            if status != 302 or not location.startswith(CALLBACK + "?") or "code=" not in location:
                return invalid()
            response = RedirectResponse(location + "&" + urlencode({"iss": ISSUER}), 303, headers=NO_CACHE)
            response.delete_cookie("__Host-yt2llm", secure=True, httponly=True)
            return response
        except (ValueError, OAuth2Error):
            return invalid()

    async def token(request):
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            return invalid()
        try:
            params = fields((await request.body()).decode())
            if (
                params.get("resource", RESOURCE) != RESOURCE
                or params.get("scope", SCOPE) != SCOPE
                or params.get("client_id") != CLIENT
                or "client_secret" in params
                or params.get("grant_type") not in ("authorization_code", "refresh_token")
                or (
                    params["grant_type"] == "authorization_code"
                    and (
                        params.get("redirect_uri") != CALLBACK
                        or not re.fullmatch(r"[-a-zA-Z0-9._~]{43,128}", params.get("code_verifier", ""))
                    )
                )
            ):
                return invalid()
            _, body, status = oauth.create_token_response(
                ISSUER + "/token", http_method="POST", body=urlencode(params)
            )
            return JSONResponse(json.loads(body), status, headers=NO_CACHE)
        except (OAuth2Error, ValueError):
            return invalid()

    return [
        *(
            Route(path, resource)
            for path in (
                META,
                "/youtube/.well-known/oauth-protected-resource",
                "/youtube/.well-known/oauth-protected-resource/mcp",
            )
        ),
        *(
            Route(path, metadata)
            for path in (
                "/.well-known/oauth-authorization-server/youtube",
                "/youtube/.well-known/oauth-authorization-server",
            )
        ),
        Route("/youtube/authorize", authorize),
        Route("/youtube/consent", consent, methods=["POST"]),
        Route("/youtube/token", token, methods=["POST"]),
    ]
