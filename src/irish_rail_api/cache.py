"""In-memory async TTL cache with single-flight coalescing, stale-on-error and bounded size."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Any, Awaitable, Callable, TypeVar

from .models import CacheState, CacheStats

T = TypeVar("T")


@dataclass
class _Entry:
    value: Any
    fetched_at: datetime
    monotonic_fetched: float
    ttl_seconds: int


class AsyncTTLCache:
    def __init__(
        self,
        max_stale_seconds: int = 600,
        clock: Callable[[], float] = time.monotonic,
        max_entries: int = 1024,
    ):
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        self._entries: "OrderedDict[str, _Entry]" = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        self._waiters: dict[str, int] = {}
        self._max_stale_seconds = max_stale_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._hits = 0
        self._misses = 0
        self._stale_hits = 0
        self._coalesced = 0
        self.evictions = 0

    @property
    def max_entries(self) -> int:
        return self._max_entries

    def lock_count(self) -> int:
        return len(self._locks)

    def _acquire_lock_ref(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        self._waiters[key] = self._waiters.get(key, 0) + 1
        return lock

    def _release_lock_ref(self, key: str) -> None:
        n = self._waiters.get(key, 1) - 1
        if n <= 0:
            # Nobody else holds or waits on this key: drop the lock so the table stays bounded.
            self._waiters.pop(key, None)
            self._locks.pop(key, None)
        else:
            self._waiters[key] = n

    def _store(self, key: str, entry: _Entry) -> None:
        self._entries[key] = entry
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
            self.evictions += 1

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
            self._entries.move_to_end(key)
            return entry.value, entry.fetched_at, "hit"

        lock = self._acquire_lock_ref(key)
        was_locked = lock.locked()
        try:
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
                self._store(
                    key,
                    _Entry(
                        value=value,
                        fetched_at=fetched_at,
                        monotonic_fetched=self._clock(),
                        ttl_seconds=ttl_seconds,
                    ),
                )
                self._misses += 1
                return value, fetched_at, "miss"
        finally:
            self._release_lock_ref(key)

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
