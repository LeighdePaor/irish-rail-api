"""NTA GTFS-Realtime v2 client (TripUpdates & Vehicles) with polite caching, backoff, and graceful degradation.

Official endpoints (verified live):
  - https://api.nationaltransport.ie/gtfsr/v2/TripUpdates?format=json
  - https://api.nationaltransport.ie/gtfsr/v2/Vehicles?format=json
Auth header: x-api-key (free subscription key from https://developer.nationaltransport.ie/)
Licence: Creative Commons Attribution 4.0 (CC BY 4.0) - National Transport Authority.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import random
import time
from typing import Any, Awaitable, Callable, Optional
import httpx

from .config import Settings
from .models import (
    GtfsRealtimeStatus,
    GtfsRealtimeStopTimeUpdate,
    GtfsRealtimeTripUpdate,
    GtfsRealtimeVehicle,
)
from .upstream import CircuitBreakerOpenError, UpstreamError


class GtfsRealtimeNotConfiguredError(RuntimeError):
    """Raised when NTA_GTFS_R_API_KEY is not configured."""


def _pick(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _opt_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _opt_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def parse_trip_updates_json(payload: dict[str, Any]) -> tuple[Optional[int], list[GtfsRealtimeTripUpdate]]:
    header = payload.get("header") or {}
    feed_ts = _opt_int(_pick(header, "timestamp"))
    entities = payload.get("entity") or []
    updates: list[GtfsRealtimeTripUpdate] = []

    for ent in entities:
        tu = _pick(ent, "trip_update", "tripUpdate")
        if not isinstance(tu, dict):
            continue
        trip = tu.get("trip") or {}
        trip_id = _pick(trip, "trip_id", "tripId")
        if not trip_id:
            continue
        veh = tu.get("vehicle") or {}
        raw_stus = _pick(tu, "stop_time_update", "stopTimeUpdate") or []
        stus: list[GtfsRealtimeStopTimeUpdate] = []
        for s in raw_stus:
            if not isinstance(s, dict):
                continue
            arr = s.get("arrival") or {}
            dep = s.get("departure") or {}
            stus.append(
                GtfsRealtimeStopTimeUpdate(
                    stop_sequence=_opt_int(_pick(s, "stop_sequence", "stopSequence")),
                    stop_id=_pick(s, "stop_id", "stopId"),
                    arrival_delay_seconds=_opt_int(arr.get("delay")),
                    arrival_time=_opt_int(arr.get("time")),
                    departure_delay_seconds=_opt_int(dep.get("delay")),
                    departure_time=_opt_int(dep.get("time")),
                    schedule_relationship=_pick(s, "schedule_relationship", "scheduleRelationship"),
                )
            )
        updates.append(
            GtfsRealtimeTripUpdate(
                entity_id=str(ent.get("id") or trip_id),
                trip_id=str(trip_id),
                route_id=_pick(trip, "route_id", "routeId"),
                start_date=_pick(trip, "start_date", "startDate"),
                start_time=_pick(trip, "start_time", "startTime"),
                schedule_relationship=_pick(trip, "schedule_relationship", "scheduleRelationship"),
                vehicle_id=_pick(veh, "id"),
                timestamp=_opt_int(tu.get("timestamp")),
                stop_time_updates=stus,
            )
        )
    return feed_ts, updates


def parse_vehicles_json(payload: dict[str, Any]) -> tuple[Optional[int], list[GtfsRealtimeVehicle]]:
    header = payload.get("header") or {}
    feed_ts = _opt_int(_pick(header, "timestamp"))
    entities = payload.get("entity") or []
    vehicles: list[GtfsRealtimeVehicle] = []

    for ent in entities:
        v = ent.get("vehicle")
        if not isinstance(v, dict):
            continue
        trip = v.get("trip") or {}
        pos = v.get("position") or {}
        veh = v.get("vehicle") or {}
        vehicles.append(
            GtfsRealtimeVehicle(
                entity_id=str(ent.get("id") or _pick(veh, "id") or ""),
                trip_id=_pick(trip, "trip_id", "tripId"),
                route_id=_pick(trip, "route_id", "routeId"),
                start_date=_pick(trip, "start_date", "startDate"),
                start_time=_pick(trip, "start_time", "startTime"),
                vehicle_id=_pick(veh, "id"),
                latitude=_opt_float(pos.get("latitude")),
                longitude=_opt_float(pos.get("longitude")),
                bearing=_opt_float(pos.get("bearing")),
                speed=_opt_float(pos.get("speed")),
                timestamp=_opt_int(v.get("timestamp")),
                current_status=_pick(v, "current_status", "currentStatus"),
                stop_id=_pick(v, "stop_id", "stopId"),
            )
        )
    return feed_ts, vehicles


class NtaGtfsRealtimeClient:
    """Polite async client for NTA GTFS-Realtime v2 with graceful degradation when unconfigured."""

    def __init__(
        self,
        settings: Settings,
        http_client: Optional[httpx.AsyncClient] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
    ):
        self._settings = settings
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout_seconds),
            headers={"User-Agent": settings.user_agent, "Accept": "application/json"},
            follow_redirects=True,
        )
        self._clock = clock
        self._sleep = sleep_fn or asyncio.sleep

        self._rate_lock = asyncio.Lock()
        self._last_request_at: float = -1e9

        self._cb_state: str = "closed"
        self._consecutive_failures: int = 0
        self._cb_opened_mono: Optional[float] = None

    @property
    def is_configured(self) -> bool:
        return bool(self._settings.nta_gtfs_r_api_key)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _maybe_transition_half_open(self) -> None:
        if self._cb_state == "open" and self._cb_opened_mono is not None:
            if (self._clock() - self._cb_opened_mono) >= self._settings.cb_recovery_seconds:
                self._cb_state = "half_open"

    def status(self) -> GtfsRealtimeStatus:
        if not self.is_configured:
            return GtfsRealtimeStatus(
                configured=False,
                status="disabled_no_api_key",
                base_url=self._settings.nta_gtfs_r_base_url,
                consecutive_failures=0,
                circuit_breaker_state="closed",
            )
        self._maybe_transition_half_open()
        return GtfsRealtimeStatus(
            configured=True,
            status="degraded" if self._cb_state == "open" else "ok",
            base_url=self._settings.nta_gtfs_r_base_url,
            consecutive_failures=self._consecutive_failures,
            circuit_breaker_state=self._cb_state,  # type: ignore[arg-type]
        )

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._cb_state = "closed"
        self._cb_opened_mono = None

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._cb_state == "half_open" or self._consecutive_failures >= self._settings.cb_failure_threshold:
            self._cb_state = "open"
            self._cb_opened_mono = self._clock()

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

    async def _fetch_json(self, path: str) -> dict[str, Any]:
        if not self.is_configured:
            raise GtfsRealtimeNotConfiguredError(
                "NTA GTFS-Realtime v2 is not configured. Set NTA_GTFS_R_API_KEY "
                "(free key from https://developer.nationaltransport.ie/)."
            )

        self._maybe_transition_half_open()
        if self._cb_state == "open":
            raise CircuitBreakerOpenError("NTA GTFS-R circuit breaker is open")

        url = f"{self._settings.nta_gtfs_r_base_url}/{path.lstrip('/')}"
        headers = {
            "x-api-key": self._settings.nta_gtfs_r_api_key or "",
            "User-Agent": self._settings.user_agent,
        }
        last_exc: Optional[Exception] = None

        for attempt in range(self._settings.max_retries + 1):
            await self._throttle()
            try:
                resp = await self._client.get(url, params={"format": "json"}, headers=headers)
                if resp.status_code == 200:
                    self._record_success()
                    return resp.json()

                retryable = resp.status_code == 429 or 500 <= resp.status_code < 600
                last_exc = UpstreamError(
                    f"NTA GTFS-R returned HTTP {resp.status_code} for {path}",
                    status_code=resp.status_code,
                )
                if not retryable:
                    self._record_failure()
                    raise last_exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = UpstreamError(f"NTA GTFS-R network error for {path}: {exc}")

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

    async def fetch_trip_updates(self) -> tuple[Optional[int], list[GtfsRealtimeTripUpdate]]:
        payload = await self._fetch_json("TripUpdates")
        return parse_trip_updates_json(payload)

    async def fetch_vehicles(self) -> tuple[Optional[int], list[GtfsRealtimeVehicle]]:
        payload = await self._fetch_json("Vehicles")
        return parse_vehicles_json(payload)
