"""In-memory async TTL cache with single-flight coalescing and stale-on-error."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Any, Awaitable, Callable, Generic, TypeVar

from .models import CacheState, CacheStats

T = TypeVar("T")


@dataclass
class _Entry:
    value: Any
    fetched_at: datetime
    monotonic_fetched: float
    ttl_seconds: int


class AsyncTTLCache:
    def __init__(self, max_stale_seconds: int = 600, clock: Callable[[], float] = time.monotonic):
        self._entries: dict[str, _Entry] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._max_stale_seconds = max_stale_seconds
        self._clock = clock
        self._hits = 0
        self._misses = 0
        self._stale_hits = 0
        self._coalesced = 0

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def get_or_fetch(
        self,
        key: str,
        ttl_seconds: int,
        fetcher: Callable[[], Awaitable[T]],
    ) -> tuple[T, datetime, CacheState]:
        now = self._clock()
        entry = self._entries.get(key)
        if entry is not None and (now - entry.monotonic_fetched) < entry.ttl_seconds:
            self._hits += 1
            return entry.value, entry.fetched_at, "hit"

        lock = self._lock_for(key)
        was_locked = lock.locked()
        async with lock:
            # Double-check after acquiring lock (single-flight coalescing)
            now = self._clock()
            entry = self._entries.get(key)
            if entry is not None and (now - entry.monotonic_fetched) < entry.ttl_seconds:
                self._hits += 1
                if was_locked:
                    self._coalesced += 1
                return entry.value, entry.fetched_at, "hit"

            try:
                value = await fetcher()
            except Exception:
                # Stale-on-error fallback if we have a recent-enough cached copy
                if entry is not None and (now - entry.monotonic_fetched) <= (
                    entry.ttl_seconds + self._max_stale_seconds
                ):
                    self._stale_hits += 1
                    return entry.value, entry.fetched_at, "stale"
                raise

            fetched_at = datetime.now(timezone.utc)
            self._entries[key] = _Entry(
                value=value,
                fetched_at=fetched_at,
                monotonic_fetched=self._clock(),
                ttl_seconds=ttl_seconds,
            )
            self._misses += 1
            return value, fetched_at, "miss"

    def clear(self) -> None:
        self._entries.clear()

    def stats(self) -> CacheStats:
        return CacheStats(
            entries=len(self._entries),
            hits=self._hits,
            misses=self._misses,
            stale_hits=self._stale_hits,
            coalesced=self._coalesced,
        )
