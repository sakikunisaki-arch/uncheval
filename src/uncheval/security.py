"""Keeps the window's local HTTP channel private to the window.

The interface talks to the Python side over 127.0.0.1. Any web page the user happens to
have open could also reach that address, so every request has to come from our own page:
right Host (blocks DNS rebinding), right Origin, a per-launch token that only our window
received, and a custom header on anything that changes state (blocks cross-site forms).
"""

from __future__ import annotations

import hmac
import secrets
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .i18n import tr

COOKIE = "uncheval"
HEADER = "x-uncheval"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}

#: The interface is served from the package only. No remote code, fonts, images or requests.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
    "font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def new_token() -> str:
    return secrets.token_urlsafe(32)


class LocalWindowOnly:
    """ASGI middleware. Written without BaseHTTPMiddleware so that event streams stay live."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            if scope["type"] == "lifespan":
                await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        problem = self._problem(scope, headers)
        if problem:
            await JSONResponse({"ok": False, "error": problem}, status_code=403)(scope, receive, send)
            return

        if scope["path"] == "/" and scope["query_string"]:
            offered = parse_qs(scope["query_string"].decode("latin-1")).get("t", [""])[0]
            if self._matches(offered):
                response = RedirectResponse("/", status_code=303)
                response.set_cookie(COOKIE, self.token, httponly=True, samesite="strict", path="/")
                await response(scope, receive, send)
                return

        cookie = SimpleCookie(headers.get("cookie", "")).get(COOKIE)
        if not self._matches(cookie.value if cookie else ""):
            await JSONResponse({"ok": False, "error": tr("アプリのウィンドウ以外からは使えません。")}, status_code=401)(scope, receive, send)
            return

        async def secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                out["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
                out["X-Content-Type-Options"] = "nosniff"
                out["Referrer-Policy"] = "no-referrer"
                if "cache-control" not in out:
                    out["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, secured)

    def _matches(self, value: str) -> bool:
        return hmac.compare_digest(value.encode("utf-8", "replace"), self.token.encode())

    def _problem(self, scope: Scope, headers: Headers) -> str:
        host = headers.get("host", "")
        try:
            parts = urlsplit(f"//{host}")
            name, port = parts.hostname, parts.port or 80
        except ValueError:
            return tr("Host が正しくありません。")
        server = scope.get("server") or (None, None)
        if name not in LOOPBACK or (server[1] is not None and port != server[1]):
            return tr("このアドレスからは使えません。")
        origin = headers.get("origin")
        if origin and origin != f"http://{host}":
            return tr("別のページからの要求は受け付けません。")
        if headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            return tr("別のページからの要求は受け付けません。")
        if scope["method"] not in ("GET", "HEAD") and headers.get(HEADER) != "1":
            return tr("アプリの画面以外からの変更は受け付けません。")
        return ""
