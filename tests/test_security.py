"""T-175 security hardening tests (no network)."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
import zipfile

import pytest
from fastapi.testclient import TestClient
from defusedxml import DTDForbidden, EntitiesForbidden

from irish_rail_api.app import create_app
from irish_rail_api.cache import AsyncTTLCache
from irish_rail_api.config import Settings
from irish_rail_api.gtfs_static import _check_zip_limits, parse_filter_time_seconds
from irish_rail_api.security import RateLimitMiddleware, client_ip
from irish_rail_api.upstream import IrishRailClient, UpstreamError
from irish_rail_api.xml_parser import parse_stations_xml

STATIC = Path(__file__).resolve().parent.parent / "src" / "irish_rail_api" / "static"
SEC_HEADERS = [
    "content-security-policy",
    "strict-transport-security",
    "x-content-type-options",
    "x-frame-options",
    "referrer-policy",
    "permissions-policy",
]


def _settings(tmp_path, **kw) -> Settings:
    base = dict(
        gtfs_db_path=str(tmp_path / "missing.sqlite"),
        min_request_interval_seconds=0,
        max_retries=0,
        backoff_base_seconds=0,
        backoff_max_seconds=0,
    )
    base.update(kw)
    return Settings(**base)


def _mock_client(settings, handler) -> IrishRailClient:
    return IrishRailClient(settings, http_client=__import__("httpx").AsyncClient(transport=__import__("httpx").MockTransport(handler)))


# ---- M-1: cache bounds -------------------------------------------------------

def test_cache_evicts_oldest_beyond_max_entries():
    cache = AsyncTTLCache(max_entries=3)

    async def run():
        for i in range(10):
            async def f(i=i):
                return i
            await cache.get_or_fetch(f"k{i}", 60, f)

    asyncio.run(run())
    assert cache.stats().entries == 3
    assert cache.evictions == 7
    assert cache.lock_count() == 0  # per-key locks cleaned up after use


def test_cache_lru_keeps_recently_used():
    cache = AsyncTTLCache(max_entries=2)

    async def run():
        async def v():
            return 1
        await cache.get_or_fetch("a", 60, v)
        await cache.get_or_fetch("b", 60, v)
        await cache.get_or_fetch("a", 60, v)  # hit -> a most recent
        await cache.get_or_fetch("c", 60, v)  # evicts b
        _, _, state = await cache.get_or_fetch("a", 60, v)
        return state

    assert asyncio.run(run()) == "hit"


def test_cache_lock_cleanup_on_error_and_concurrency():
    cache = AsyncTTLCache(max_entries=8)

    async def run():
        async def boom():
            raise RuntimeError("x")
        for i in range(50):
            with pytest.raises(RuntimeError):
                await cache.get_or_fetch(f"bad{i}", 60, boom)
        calls = 0

        async def slow():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return 42
        res = await asyncio.gather(*[cache.get_or_fetch("same", 60, slow) for _ in range(5)])
        return calls, res

    calls, res = asyncio.run(run())
    assert calls == 1 and all(r[0] == 42 for r in res)
    assert cache.lock_count() == 0


def test_train_id_requests_bounded_cache(tmp_path):
    xml = b'<?xml version="1.0"?><ArrayOfObjTrainMovements xmlns="http://api.irishrail.ie/realtime/"/>'
    s = _settings(tmp_path, cache_max_entries=5, rate_limit_requests=0)
    client = _mock_client(s, lambda req: __import__("httpx").Response(200, content=xml))
    app = create_app(settings=s, client=client)
    with TestClient(app) as tc:
        for i in range(20):
            tc.get(f"/trains/E{i:03d}")
        assert app.state.cache.stats().entries <= 5
        assert app.state.cache.lock_count() == 0


# ---- M-1: rate limiting ------------------------------------------------------

def test_rate_limit_returns_429_with_retry_after(tmp_path):
    s = _settings(tmp_path, rate_limit_requests=3, rate_limit_window_seconds=60)
    app = create_app(settings=s)
    with TestClient(app) as tc:
        codes = [tc.get("/openapi.json").status_code for _ in range(4)]
        assert codes[:3] == [200, 200, 200]
        assert codes[3] == 429
        r = tc.get("/openapi.json")
        assert r.status_code == 429
        assert int(r.headers["retry-after"]) >= 1
        assert r.headers["x-frame-options"] == "DENY"
        # /health is exempt so Render health checks never get throttled
        assert tc.get("/health").status_code == 200
        # different client IP via X-Forwarded-For (right-most hop) has its own bucket
        assert tc.get("/openapi.json", headers={"X-Forwarded-For": "1.2.3.4, 9.9.9.9"}).status_code == 200


def test_client_ip_uses_rightmost_forwarded_entry():
    scope = {"type": "http", "headers": [(b"x-forwarded-for", b"6.6.6.6, 203.0.113.7")], "client": ("10.0.0.1", 1)}
    assert client_ip(scope, 1) == "203.0.113.7"
    assert client_ip(scope, 0) == "10.0.0.1"


def test_rate_limit_bucket_table_is_bounded():
    async def ok(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    mw = RateLimitMiddleware(ok, limit=5, max_buckets=100, trusted_proxy_hops=1)

    async def run():
        async def send(_m):
            pass
        for i in range(1000):
            scope = {"type": "http", "path": "/x", "headers": [(b"x-forwarded-for", f"10.0.{i // 256}.{i % 256}".encode())], "client": None}
            await mw(scope, None, send)

    asyncio.run(run())
    assert mw.bucket_count() == 100


# ---- L-1: input validation ---------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "/stations/" + "A" * 17,
        "/trains/" + "E" * 17,
        "/stations?q=" + "x" * 101,
        "/journeys?from=CNLLY&to=" + "B" * 33,
        "/journeys?from=CNLLY&to=BRAY&from_time=99999999999999999999:00",
        "/journeys?from=CNLLY&to=BRAY&from_time=99:99",
        "/journeys?from=CNLLY&to=BRAY&to_time=48:00",
        "/journeys?from=CNLLY&to=BRAY&from_time=ab:cd",
        "/stations/CNLLY/schedule?from_time=08:00:00:00",
        "/next-train?from=CNLLY&to=" + "B" * 33,
    ],
)
def test_bad_inputs_return_422(tmp_path, url):
    app = create_app(settings=_settings(tmp_path, rate_limit_requests=0))
    with TestClient(app) as tc:
        r = tc.get(url)
        assert r.status_code == 422, (url, r.status_code, r.text[:200])


def test_parse_filter_time_bounds():
    assert parse_filter_time_seconds("25:30") == 25 * 3600 + 30 * 60
    for bad in ["99:99", "48:00", "999999999999:00", "1:2:3:4", "-1:00", "aa:bb"]:
        with pytest.raises(ValueError):
            parse_filter_time_seconds(bad)


# ---- M-2: security headers ---------------------------------------------------

@pytest.mark.parametrize("path", ["/", "/health", "/docs", "/redoc", "/openapi.json"])
def test_security_headers_present(tmp_path, path):
    app = create_app(settings=_settings(tmp_path))
    with TestClient(app) as tc:
        r = tc.get(path)
        assert r.status_code == 200
        for h in SEC_HEADERS:
            assert h in r.headers, (path, h)
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
        assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert "geolocation=(self)" in r.headers["permissions-policy"]
        assert "geolocation=()" not in r.headers["permissions-policy"]
        assert "camera=()" in r.headers["permissions-policy"]
        assert "microphone=()" in r.headers["permissions-policy"]
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_strict_csp_on_root_and_swagger_csp_on_docs(tmp_path):
    app = create_app(settings=_settings(tmp_path))
    with TestClient(app) as tc:
        root_csp = tc.get("/").headers["content-security-policy"]
        assert "script-src 'self';" in root_csp and "unsafe-inline" not in root_csp
        docs = tc.get("/docs")
        csp = docs.headers["content-security-policy"]
        assert "https://cdn.jsdelivr.net" in csp and "'unsafe-inline'" in csp
        assert "cdn.jsdelivr.net" in docs.text  # Swagger assets the CSP must allow


# ---- L-2: defusedxml + size caps ---------------------------------------------

XXE = """<?xml version="1.0"?>
<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<ArrayOfObjStation xmlns="http://api.irishrail.ie/realtime/"><objStation><StationDesc>&xxe;</StationDesc></objStation></ArrayOfObjStation>"""
BOMB = """<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>
<ArrayOfObjStation xmlns="http://api.irishrail.ie/realtime/"><objStation><StationDesc>&lol2;</StationDesc></objStation></ArrayOfObjStation>"""


@pytest.mark.parametrize("payload", [XXE, BOMB])
def test_defusedxml_rejects_entities(payload):
    with pytest.raises((EntitiesForbidden, DTDForbidden)):
        parse_stations_xml(payload)


def test_upstream_xml_size_cap(tmp_path):
    import httpx
    s = _settings(tmp_path, max_xml_bytes=100)
    client = IrishRailClient(s, http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 500))))
    with pytest.raises(UpstreamError, match="too large"):
        asyncio.run(client.fetch_xml("getAllStationsXML"))


def test_zip_bomb_guard():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("stop_times.txt", b"0" * (5 * 1024 * 1024))
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        with pytest.raises(ValueError, match="compression ratio"):
            _check_zip_limits(zf, 10**9)
        with pytest.raises(ValueError, match="uncompressed size cap"):
            _check_zip_limits(zf, 1024)


# ---- L-3: no internals leaked ------------------------------------------------

def test_health_has_no_db_path_or_cli_hints(tmp_path):
    app = create_app(settings=_settings(tmp_path))
    with TestClient(app) as tc:
        body = tc.get("/health").text
        assert "db_path" not in body and "missing.sqlite" not in body
        assert "scripts/" not in body and "PYTHONPATH" not in body
        r = tc.get("/stations/CNLLY/schedule")
        assert r.status_code == 503
        assert "scripts/" not in r.text and "hint" not in r.json() and str(tmp_path) not in r.text


def test_502_does_not_leak_httpx_exception(tmp_path):
    import httpx

    def handler(req):
        raise httpx.ConnectError("secret-internal-host.local:443 connection refused")

    s = _settings(tmp_path, rate_limit_requests=0)
    client = IrishRailClient(s, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    app = create_app(settings=s, client=client)
    with TestClient(app) as tc:
        r = tc.get("/stations")
        assert r.status_code in (502, 503)
        assert "secret-internal-host" not in r.text and "refused" not in r.text


# ---- L-4: front-end escaping -------------------------------------------------

def test_escape_html_escapes_single_quote():
    js = (STATIC / "app.js").read_text()
    assert """.replace(/'/g, "&#39;")""" in js


def test_external_links_have_noopener_noreferrer():
    import re
    html = (STATIC / "index.html").read_text()
    links = re.findall(r'<a\s[^>]*href="https?://[^"]*"[^>]*>', html)
    assert links
    for a in links:
        assert 'rel="noopener noreferrer"' in a, a


# ---- M-3 / L-5: supply chain & deploy -----------------------------------------

ROOT = Path(__file__).resolve().parent.parent


def test_requirements_pinned_and_dev_split():
    prod = [l.strip() for l in (ROOT / "requirements.txt").read_text().splitlines() if l.strip() and not l.startswith("#")]
    assert prod and all("==" in l for l in prod)
    assert not any(l.lower().startswith("pytest") for l in prod)
    assert any(l.startswith("defusedxml==") for l in prod)
    dev = (ROOT / "requirements-dev.txt").read_text()
    assert "pytest==" in dev and "-r requirements.txt" in dev


def test_dockerfile_and_startup_hardened():
    df = (ROOT / "Dockerfile").read_text()
    assert "FROM python:3.13.18-slim@sha256:" in df and "HEALTHCHECK" in df
    sh = (ROOT / "startup.sh").read_text()
    assert "set -euo pipefail" in sh and '"0.0.0.0:${PORT}"' in sh
