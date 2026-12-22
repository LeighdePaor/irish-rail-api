"""Inbound hardening: security headers and per-client-IP rate limiting (pure ASGI)."""

from __future__ import annotations

from collections import OrderedDict
import math
import time
from typing import Callable

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

STRICT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; font-src 'self'; object-src 'none'; frame-ancestors 'none'; "
    "base-uri 'self'; form-action 'self'"
)
# Swagger UI / ReDoc pages served by FastAPI load assets from jsDelivr and use an inline init script.
DOCS_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
    "connect-src 'self'; worker-src 'self' blob:; object-src 'none'; frame-ancestors 'none'; "
    "base-uri 'self'; form-action 'self'"
)
DOCS_PATHS = ("/docs", "/redoc")
PERMISSIONS_POLICY = (
    "geolocation=(self), camera=(), microphone=(), payment=(), usb=(), "
    "magnetometer=(), gyroscope=(), accelerometer=()"
)


def csp_for_path(path: str) -> str:
    if any(path == p or path.startswith(p + "/") for p in DOCS_PATHS):
        return DOCS_CSP
    return STRICT_CSP


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        csp = csp_for_path(scope.get("path", ""))

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h["Content-Security-Policy"] = csp
                h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
                h["X-Content-Type-Options"] = "nosniff"
                h["X-Frame-Options"] = "DENY"
                h["Referrer-Policy"] = "strict-origin-when-cross-origin"
                h["Permissions-Policy"] = PERMISSIONS_POLICY
            await send(message)

        await self.app(scope, receive, send_wrapper)


def client_ip(scope: Scope, trusted_proxy_hops: int) -> str:
    """Return the client IP. Behind Render's proxy, the proxy appends the real client IP to
    X-Forwarded-For, so we count trusted_proxy_hops entries from the RIGHT (left-most
    entries are client-controlled and spoofable)."""
    if trusted_proxy_hops > 0:
        xff = Headers(scope=scope).get("x-forwarded-for")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                idx = max(0, len(parts) - trusted_proxy_hops)
                return parts[idx][:64]
    client = scope.get("client")
    return (client[0] if client else "unknown")[:64]


class RateLimitMiddleware:
    """Fixed-window per-IP limiter with a bounded (LRU) bucket table so it cannot OOM."""

    def __init__(
        self,
        app: ASGIApp,
        limit: int = 120,
        window_seconds: float = 60.0,
        max_buckets: int = 10_000,
        trusted_proxy_hops: int = 1,
        exempt_paths: tuple[str, ...] = ("/health", "/static/"),
        clock: Callable[[], float] = time.monotonic,
    ):
        self.app = app
        self.limit = limit
        self.window = window_seconds
        self.max_buckets = max_buckets
        self.hops = trusted_proxy_hops
        self.exempt = exempt_paths
        self.clock = clock
        self._buckets: "OrderedDict[str, list[float]]" = OrderedDict()  # ip -> [window_start, count]

    def bucket_count(self) -> int:
        return len(self._buckets)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.limit <= 0:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if any(path == e or (e.endswith("/") and path.startswith(e)) for e in self.exempt):
            await self.app(scope, receive, send)
            return
        ip = client_ip(scope, self.hops)
        now = self.clock()
        b = self._buckets.get(ip)
        if b is None or now - b[0] >= self.window:
            b = [now, 0]
        b[1] += 1
        self._buckets[ip] = b
        self._buckets.move_to_end(ip)
        while len(self._buckets) > self.max_buckets:
            self._buckets.popitem(last=False)
        if b[1] > self.limit:
            retry = max(1, math.ceil(self.window - (now - b[0])))
            resp = JSONResponse(
                status_code=429,
                content={"detail": "Too many requests; please slow down."},
                headers={"Retry-After": str(retry)},
            )
            await resp(scope, receive, send)
            return
        await self.app(scope, receive, send)
