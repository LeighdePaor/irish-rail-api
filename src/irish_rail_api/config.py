"""Configuration via environment variables with polite defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw is not None and raw.strip() != "" else default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    return float(raw) if raw is not None and raw.strip() != "" else default


AZURE_GTFS_DB_PATH = "/home/data/gtfs_irish_rail.sqlite"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_opt_str(name: str) -> Optional[str]:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return None
    return raw.strip()


@dataclass(frozen=True)
class Settings:
    upstream_base_url: str = "https://api.irishrail.ie/realtime/realtime.asmx"
    user_agent: str = "irish-rail-api/0.2.0 (local-timetable-cache; polite-client)"
    request_timeout_seconds: float = 12.0

    # Cache TTLs (seconds)
    ttl_stations_seconds: int = 86_400       # 24 hours
    ttl_departures_seconds: int = 30         # 30 seconds
    ttl_trains_seconds: int = 30             # 30 seconds
    ttl_movements_seconds: int = 45          # 45 seconds
    ttl_gtfs_r_seconds: int = 30             # 30 seconds for NTA GTFS-R v2
    max_stale_seconds: int = 600             # Serve stale up to 10 mins on upstream error

    # Outbound polite rate-limiting & retry/backoff
    min_request_interval_seconds: float = 0.25  # Max 4 upstream req/sec across all callers
    max_retries: int = 3
    backoff_base_seconds: float = 0.4
    backoff_max_seconds: float = 4.0

    # Circuit breaker
    cb_failure_threshold: int = 5
    cb_recovery_seconds: float = 30.0

    # NTA GTFS Static (CC BY 4.0, no API key required)
    gtfs_static_url: str = (
        "https://www.transportforireland.ie/transitData/Data/GTFS_Irish_Rail.zip"
    )
    gtfs_db_path: str = "data/gtfs_irish_rail.sqlite"
    gtfs_min_refresh_seconds: int = 86_400   # 24 hours minimum between static zip checks
    gtfs_auto_seed: bool = False             # Seed GTFS DB in background on startup if missing

    # NTA GTFS-Realtime v2 (CC BY 4.0, free API key from developer.nationaltransport.ie)
    nta_gtfs_r_base_url: str = "https://api.nationaltransport.ie/gtfsr/v2"
    nta_gtfs_r_api_key: Optional[str] = None

    # Inbound hardening (T-175)
    cache_max_entries: int = 1024
    rate_limit_requests: int = 120           # per client IP per window; 0 disables
    rate_limit_window_seconds: float = 60.0
    rate_limit_max_buckets: int = 10_000
    trusted_proxy_hops: int = 1              # Render's proxy appends the client IP to X-Forwarded-For
    max_xml_bytes: int = 10 * 1024 * 1024    # Irish Rail XML response cap
    max_gtfs_zip_bytes: int = 64 * 1024 * 1024
    max_gtfs_uncompressed_bytes: int = 512 * 1024 * 1024

    @classmethod
    def from_env(cls) -> "Settings":
        on_azure = bool(os.getenv("WEBSITE_SITE_NAME"))
        return cls(
            upstream_base_url=os.getenv(
                "IRISH_RAIL_BASE_URL", cls.upstream_base_url
            ).rstrip("/"),
            user_agent=os.getenv("IRISH_RAIL_USER_AGENT", cls.user_agent),
            request_timeout_seconds=_env_float(
                "IRISH_RAIL_TIMEOUT_SECONDS", cls.request_timeout_seconds
            ),
            ttl_stations_seconds=_env_int(
                "IRISH_RAIL_TTL_STATIONS", cls.ttl_stations_seconds
            ),
            ttl_departures_seconds=_env_int(
                "IRISH_RAIL_TTL_DEPARTURES", cls.ttl_departures_seconds
            ),
            ttl_trains_seconds=_env_int(
                "IRISH_RAIL_TTL_TRAINS", cls.ttl_trains_seconds
            ),
            ttl_movements_seconds=_env_int(
                "IRISH_RAIL_TTL_MOVEMENTS", cls.ttl_movements_seconds
            ),
            ttl_gtfs_r_seconds=_env_int(
                "IRISH_RAIL_TTL_GTFS_R", cls.ttl_gtfs_r_seconds
            ),
            max_stale_seconds=_env_int(
                "IRISH_RAIL_MAX_STALE_SECONDS", cls.max_stale_seconds
            ),
            min_request_interval_seconds=_env_float(
                "IRISH_RAIL_MIN_INTERVAL_SECONDS", cls.min_request_interval_seconds
            ),
            max_retries=_env_int("IRISH_RAIL_MAX_RETRIES", cls.max_retries),
            backoff_base_seconds=_env_float(
                "IRISH_RAIL_BACKOFF_BASE_SECONDS", cls.backoff_base_seconds
            ),
            backoff_max_seconds=_env_float(
                "IRISH_RAIL_BACKOFF_MAX_SECONDS", cls.backoff_max_seconds
            ),
            cb_failure_threshold=_env_int(
                "IRISH_RAIL_CB_FAILURE_THRESHOLD", cls.cb_failure_threshold
            ),
            cb_recovery_seconds=_env_float(
                "IRISH_RAIL_CB_RECOVERY_SECONDS", cls.cb_recovery_seconds
            ),
            gtfs_static_url=os.getenv(
                "IRISH_RAIL_GTFS_STATIC_URL", cls.gtfs_static_url
            ),
            gtfs_db_path=os.getenv("IRISH_RAIL_GTFS_DB_PATH")
            or (AZURE_GTFS_DB_PATH if on_azure else cls.gtfs_db_path),
            gtfs_auto_seed=_env_bool("IRISH_RAIL_GTFS_AUTO_SEED", on_azure),
            gtfs_min_refresh_seconds=_env_int(
                "IRISH_RAIL_GTFS_MIN_REFRESH_SECONDS", cls.gtfs_min_refresh_seconds
            ),
            nta_gtfs_r_base_url=os.getenv(
                "IRISH_RAIL_NTA_GTFS_R_BASE_URL", cls.nta_gtfs_r_base_url
            ).rstrip("/"),
            nta_gtfs_r_api_key=_env_opt_str("NTA_GTFS_R_API_KEY"),
            cache_max_entries=_env_int("IRISH_RAIL_CACHE_MAX_ENTRIES", cls.cache_max_entries),
            rate_limit_requests=_env_int("IRISH_RAIL_RATE_LIMIT_REQUESTS", cls.rate_limit_requests),
            rate_limit_window_seconds=_env_float(
                "IRISH_RAIL_RATE_LIMIT_WINDOW_SECONDS", cls.rate_limit_window_seconds
            ),
            trusted_proxy_hops=_env_int("IRISH_RAIL_TRUSTED_PROXY_HOPS", cls.trusted_proxy_hops),
        )
