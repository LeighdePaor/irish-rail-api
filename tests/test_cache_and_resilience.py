"""Unit tests for TTL cache, single-flight coalescing, stale-on-error, rate-limit, backoff, and circuit breaker."""

import asyncio
import httpx
import pytest

from irish_rail_api.cache import AsyncTTLCache
from irish_rail_api.config import Settings
from irish_rail_api.upstream import CircuitBreakerOpenError, IrishRailClient, UpstreamError


class FakeClock:
    def __init__(self, start: float = 100.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def test_cache_hit_miss_expiry_and_stale_on_error():
    clock = FakeClock()
    cache = AsyncTTLCache(max_stale_seconds=120, clock=clock)
    calls = 0

    async def ok_fetcher():
        nonlocal calls
        calls += 1
        return f"v{calls}"

    v1, _, state1 = await cache.get_or_fetch("k", ttl_seconds=30, fetcher=ok_fetcher)
    assert (v1, state1) == ("v1", "miss")

    clock.advance(10)
    v2, _, state2 = await cache.get_or_fetch("k", ttl_seconds=30, fetcher=ok_fetcher)
    assert (v2, state2) == ("v1", "hit")
    assert calls == 1

    # Expire TTL -> upstream fails -> stale fallback returned
    clock.advance(25)

    async def failing_fetcher():
        raise RuntimeError("upstream down")

    v3, _, state3 = await cache.get_or_fetch("k", ttl_seconds=30, fetcher=failing_fetcher)
    assert (v3, state3) == ("v1", "stale")

    # Advance past ttl + max_stale_seconds -> error propagates
    clock.advance(200)
    with pytest.raises(RuntimeError, match="upstream down"):
        await cache.get_or_fetch("k", ttl_seconds=30, fetcher=failing_fetcher)

    stats = cache.stats()
    assert stats.misses == 1
    assert stats.hits == 1
    assert stats.stale_hits == 1


async def test_single_flight_coalescing():
    cache = AsyncTTLCache()
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_fetcher():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "shared-value"

    task1 = asyncio.create_task(cache.get_or_fetch("same-key", 60, slow_fetcher))
    await started.wait()
    task2 = asyncio.create_task(cache.get_or_fetch("same-key", 60, slow_fetcher))
    task3 = asyncio.create_task(cache.get_or_fetch("same-key", 60, slow_fetcher))
    await asyncio.sleep(0.01)
    release.set()

    results = await asyncio.gather(task1, task2, task3)
    assert calls == 1
    assert [r[0] for r in results] == ["shared-value"] * 3
    states = sorted(r[2] for r in results)
    assert states == ["hit", "hit", "miss"]
    assert cache.stats().coalesced >= 2


async def test_upstream_retries_backoff_and_rate_limit():
    clock = FakeClock()
    sleeps: list[float] = []

    async def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        clock.advance(dt)

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, text="Service Unavailable")
        if attempts == 2:
            return httpx.Response(429, text="Too Many Requests")
        return httpx.Response(200, text="<ok/>")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        settings = Settings(
            min_request_interval_seconds=0.2,
            max_retries=3,
            backoff_base_seconds=0.5,
            backoff_max_seconds=2.0,
        )
        client = IrishRailClient(
            settings, http_client=http_client, clock=clock, sleep_fn=fake_sleep
        )
        body = await client.fetch_xml("getAllStationsXML")
        assert body == "<ok/>"
        assert attempts == 3
        # At least 2 backoff sleeps occurred
        assert len(sleeps) >= 2
        assert client.circuit_breaker_status().state == "closed"


async def test_circuit_breaker_opens_and_recovers():
    clock = FakeClock()

    async def fake_sleep(dt: float) -> None:
        clock.advance(dt)

    should_fail = True

    def handler(request: httpx.Request) -> httpx.Response:
        if should_fail:
            return httpx.Response(500, text="Boom")
        return httpx.Response(200, text="<recovered/>")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        settings = Settings(
            min_request_interval_seconds=0.0,
            max_retries=0,
            cb_failure_threshold=2,
            cb_recovery_seconds=30.0,
        )
        client = IrishRailClient(
            settings, http_client=http_client, clock=clock, sleep_fn=fake_sleep
        )

        # Two consecutive failures trip the breaker
        with pytest.raises(UpstreamError):
            await client.fetch_xml("getAllStationsXML")
        with pytest.raises(UpstreamError):
            await client.fetch_xml("getAllStationsXML")

        assert client.circuit_breaker_status().state == "open"

        # Immediate next call fails fast without hitting upstream
        with pytest.raises(CircuitBreakerOpenError):
            await client.fetch_xml("getAllStationsXML")

        # After recovery window, half-open probe succeeds and closes breaker
        clock.advance(31.0)
        assert client.circuit_breaker_status().state == "half_open"
        should_fail = False
        body = await client.fetch_xml("getAllStationsXML")
        assert body == "<recovered/>"
        assert client.circuit_breaker_status().state == "closed"
