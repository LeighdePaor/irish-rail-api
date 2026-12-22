"""Polite async HTTP client for Irish Rail Realtime XML with rate limiting, backoff, and circuit breaker."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
import random
import time
from typing import Awaitable, Callable, Optional
import httpx

from .config import Settings
from .models import CircuitBreakerStatus


logger = logging.getLogger(__name__)


class UpstreamError(RuntimeError):
    """Raised when the upstream Irish Rail API fails or circuit breaker is open."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


class CircuitBreakerOpenError(UpstreamError):
    """Raised immediately while the upstream circuit breaker is open."""


class IrishRailClient:
    def __init__(
        self,
        settings: Settings,
        http_client: Optional[httpx.AsyncClient] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ):
        self._settings = settings
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout_seconds),
            headers={"User-Agent": settings.user_agent, "Accept": "application/xml, text/xml"},
            follow_redirects=True,
            max_redirects=3,
        )
        self._clock = clock
        self._sleep = sleep_fn or asyncio.sleep

        # Outbound rate limiter (min interval between upstream calls)
        self._rate_lock = asyncio.Lock()
        self._last_request_at: float = -1e9

        # Circuit breaker state
        self._cb_state: str = "closed"
        self._consecutive_failures: int = 0
        self._cb_opened_mono: Optional[float] = None
        self._cb_opened_at: Optional[datetime] = None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def circuit_breaker_status(self) -> CircuitBreakerStatus:
        self._maybe_transition_half_open()
        return CircuitBreakerStatus(
            state=self._cb_state,  # type: ignore[arg-type]
            consecutive_failures=self._consecutive_failures,
            opened_at=self._cb_opened_at.isoformat() if self._cb_opened_at else None,
            base_url=self._settings.upstream_base_url,
        )

    def _maybe_transition_half_open(self) -> None:
        if self._cb_state == "open" and self._cb_opened_mono is not None:
            if (self._clock() - self._cb_opened_mono) >= self._settings.cb_recovery_seconds:
                self._cb_state = "half_open"

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._cb_state = "closed"
        self._cb_opened_mono = None
        self._cb_opened_at = None

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._cb_state == "half_open" or self._consecutive_failures >= self._settings.cb_failure_threshold:
            self._cb_state = "open"
            self._cb_opened_mono = self._clock()
            self._cb_opened_at = datetime.now(timezone.utc)

    async def _throttle(self) -> None:
        min_interval = self._settings.min_request_interval_seconds
        if min_interval <= 0:
            return
        async with self._rate_lock:
            now = self._clock()
            wait = min_interval - (now - self._last_request_at)
            if wait > 0:
                await self._sleep(wait)
            self._last_request_at = self._clock()

    async def fetch_xml(self, endpoint: str, params: Optional[dict[str, str | int]] = None) -> str:
        self._maybe_transition_half_open()
        if self._cb_state == "open":
            raise CircuitBreakerOpenError("Upstream circuit breaker is open")

        url = f"{self._settings.upstream_base_url}/{endpoint.lstrip('/')}"
        last_exc: Optional[Exception] = None

        for attempt in range(self._settings.max_retries + 1):
            await self._throttle()
            try:
                resp = await self._client.get(url, params=params)
                if resp.status_code == 200:
                    cap = self._settings.max_xml_bytes
                    declared = resp.headers.get("content-length")
                    if (declared and declared.isdigit() and int(declared) > cap) or len(resp.content) > cap:
                        self._record_failure()
                        raise UpstreamError(f"Upstream response too large for {endpoint}")
                    self._record_success()
                    return resp.text

                retryable = resp.status_code == 429 or 500 <= resp.status_code < 600
                last_exc = UpstreamError(
                    f"Upstream returned HTTP {resp.status_code} for {endpoint}",
                    status_code=resp.status_code,
                )
                if not retryable:
                    self._record_failure()
                    raise last_exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                logger.warning("Upstream network error for %s: %r", endpoint, exc)
                last_exc = UpstreamError(f"Upstream network error for {endpoint}")

            if attempt < self._settings.max_retries:
                delay = min(
                    self._settings.backoff_max_seconds,
                    self._settings.backoff_base_seconds * (2 ** attempt),
                )
                jitter = random.uniform(0.0, delay * 0.25)
                await self._sleep(delay + jitter)

        self._record_failure()
        assert last_exc is not None
        raise last_exc
