"""FastAPI application for the Irish Rail Timetable JSON API."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
from datetime import date
from pathlib import Path
import time
from typing import Optional

from fastapi import Depends, FastAPI, Path as ApiPath, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .cache import AsyncTTLCache
from .config import Settings
from .gtfs_realtime import GtfsRealtimeNotConfiguredError, NtaGtfsRealtimeClient
from .gtfs_static import GtfsStaticNotLoadedError, GtfsStaticStore
from .models import (
    CurrentTrainsResponse,
    GtfsRealtimeTripUpdatesResponse,
    GtfsRealtimeVehiclesResponse,
    HealthResponse,
    JourneysResponse,
    NextTrainResponse,
    StationDeparturesResponse,
    StationListResponse,
    StationResponse,
    StationScheduleResponse,
    StationType,
    TrainMovementsResponse,
    TrainStatus,
)
from .security import RateLimitMiddleware, SecurityHeadersMiddleware
from .service import NotFoundError, TimetableService
from .upstream import CircuitBreakerOpenError, IrishRailClient, UpstreamError


log = logging.getLogger(__name__)


def create_app(
    settings: Optional[Settings] = None,
    client: Optional[IrishRailClient] = None,
    cache: Optional[AsyncTTLCache] = None,
    gtfs_static: Optional[GtfsStaticStore] = None,
    gtfs_realtime: Optional[NtaGtfsRealtimeClient] = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    ttl_cache = cache or AsyncTTLCache(
        max_stale_seconds=cfg.max_stale_seconds, max_entries=cfg.cache_max_entries
    )
    ir_client = client or IrishRailClient(cfg)
    gtfs_store = gtfs_static or GtfsStaticStore(cfg)
    gtfs_r_client = gtfs_realtime or NtaGtfsRealtimeClient(cfg)
    service = TimetableService(
        cfg,
        ir_client,
        ttl_cache,
        gtfs_static=gtfs_store,
        gtfs_realtime=gtfs_r_client,
    )
    started_at = time.monotonic()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        seed_task = None
        if cfg.gtfs_auto_seed and not gtfs_store.is_loaded():
            async def _seed() -> None:
                try:
                    await gtfs_store.refresh_from_url()
                except Exception as exc:  # never crash the app on seed failure
                    logging.getLogger(__name__).warning("GTFS auto-seed failed: %s", exc)

            seed_task = asyncio.create_task(_seed())
        _app.state.gtfs_seed_task = seed_task
        yield
        if seed_task is not None and not seed_task.done():
            seed_task.cancel()
        await ir_client.aclose()
        await gtfs_r_client.aclose()

    app = FastAPI(
        title="Irish Rail Timetable JSON API",
        version=__version__,
        description=(
            "Cached, rate-limited, normalised JSON API wrapping the official Irish Rail "
            "Realtime XML service (api.irishrail.ie/realtime) plus NTA GTFS Static "
            "(full-day/future schedules, CC BY 4.0) and optional NTA GTFS-Realtime v2 "
            "(CC BY 4.0, via NTA_GTFS_R_API_KEY)."
        ),
        lifespan=lifespan,
    )

    # Added last = outermost: security headers wrap everything (including 429s from the limiter).
    app.add_middleware(
        RateLimitMiddleware,
        limit=cfg.rate_limit_requests,
        window_seconds=cfg.rate_limit_window_seconds,
        max_buckets=cfg.rate_limit_max_buckets,
        trusted_proxy_hops=cfg.trusted_proxy_hops,
    )
    app.add_middleware(SecurityHeadersMiddleware)

    app.state.settings = cfg
    app.state.cache = ttl_cache
    app.state.client = ir_client
    app.state.gtfs_static = gtfs_store
    app.state.gtfs_realtime = gtfs_r_client
    app.state.service = service
    app.state.started_at = started_at

    @app.exception_handler(NotFoundError)
    async def _not_found_handler(_request: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ValueError)
    async def _value_error_handler(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)[:200]})

    @app.exception_handler(GtfsStaticNotLoadedError)
    async def _gtfs_static_missing_handler(
        _request: Request, exc: GtfsStaticNotLoadedError
    ) -> JSONResponse:
        log.info("GTFS static not loaded: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"detail": "GTFS static schedule data is not loaded yet; please retry later."},
        )

    @app.exception_handler(GtfsRealtimeNotConfiguredError)
    async def _gtfs_r_unconfigured_handler(
        _request: Request, exc: GtfsRealtimeNotConfiguredError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={
                "detail": str(exc),
                "env_var": "NTA_GTFS_R_API_KEY",
                "setup_url": "https://developer.nationaltransport.ie/",
            },
        )

    @app.exception_handler(CircuitBreakerOpenError)
    async def _cb_open_handler(_request: Request, exc: CircuitBreakerOpenError) -> JSONResponse:
        log.warning("Circuit breaker open: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"detail": "Upstream Irish Rail service temporarily unavailable; please retry later."},
        )

    @app.exception_handler(UpstreamError)
    async def _upstream_error_handler(_request: Request, exc: UpstreamError) -> JSONResponse:
        log.warning("Upstream error: %s (status=%s)", exc, exc.status_code)
        return JSONResponse(
            status_code=502, content={"detail": "Upstream Irish Rail service error; please retry later."}
        )

    def get_service() -> TimetableService:
        return service

    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def root() -> FileResponse:
        return FileResponse(
            static_dir / "index.html",
            media_type="text/html; charset=utf-8",
        )

    @app.get("/health", response_model=HealthResponse, tags=["System"])
    async def health() -> HealthResponse:
        cb = ir_client.circuit_breaker_status()
        gtfs_r_status = gtfs_r_client.status()
        # Overall status degrades only if primary Irish Rail XML circuit breaker is open
        return HealthResponse(
            status="degraded" if cb.state == "open" else "ok",
            version=__version__,
            uptime_seconds=round(time.monotonic() - started_at, 2),
            cache=ttl_cache.stats(),
            upstream=cb,
            gtfs_static=gtfs_store.get_status(),
            gtfs_realtime=gtfs_r_status,
        )

    @app.get("/stations", response_model=StationListResponse, tags=["Stations"])
    async def list_stations(
        type: StationType = Query(
            default="A",
            description="Station type filter: A=All, M=Mainline, S=Suburban, D=DART",
        ),
        q: Optional[str] = Query(
            max_length=100,
            default=None,
            description="Case-insensitive substring match on station name, alias, or code",
        ),
        include_all: bool = Query(
            default=False,
            description="Include internal Fast/Slow track timing-point duplicate codes (default false)",
        ),
        svc: TimetableService = Depends(get_service),
    ) -> StationListResponse:
        return await svc.list_stations(station_type=type, q=q, include_all=include_all)

    @app.get("/stations/{code}", response_model=StationResponse, tags=["Stations"])
    async def get_station(
        code: str = ApiPath(..., min_length=1, max_length=16),
        svc: TimetableService = Depends(get_service),
    ) -> StationResponse:
        return await svc.get_station(code)

    @app.get(
        "/stations/{code}/departures",
        response_model=StationDeparturesResponse,
        tags=["Stations"],
    )
    async def get_station_departures(
        code: str = ApiPath(..., min_length=1, max_length=16),
        mins: int = Query(
            default=90,
            ge=5,
            le=90,
            description="Lookahead window in minutes (5-90, Irish Rail API limit)",
        ),
        direction: Optional[str] = Query(
            max_length=32,
            default=None,
            description="Optional case-insensitive substring filter on direction",
        ),
        destination: Optional[str] = Query(
            max_length=100,
            default=None,
            description="Optional case-insensitive substring filter on destination",
        ),
        train_type: Optional[str] = Query(
            max_length=32,
            default=None,
            description="Optional case-insensitive filter on train type (e.g. DART, Intercity)",
        ),
        svc: TimetableService = Depends(get_service),
    ) -> StationDeparturesResponse:
        return await svc.get_station_departures(
            code=code,
            mins=mins,
            direction=direction,
            destination=destination,
            train_type=train_type,
        )

    @app.get(
        "/stations/{code}/schedule",
        response_model=StationScheduleResponse,
        tags=["GTFS Static"],
    )
    async def get_station_schedule(
        code: str = ApiPath(..., min_length=1, max_length=16),
        travel_date: Optional[date] = Query(
            default=None,
            alias="date",
            description="Service date in ISO YYYY-MM-DD (defaults to today in Europe/Dublin; supports future dates within GTFS calendar)",
        ),
        from_time: Optional[str] = Query(
            max_length=8, pattern=r"^\d{1,2}:\d{2}(:\d{2})?$",
            default=None,
            description="Optional earliest departure time filter in HH:MM (supports >=24:00 for post-midnight)",
        ),
        to_time: Optional[str] = Query(
            max_length=8, pattern=r"^\d{1,2}:\d{2}(:\d{2})?$",
            default=None,
            description="Optional latest departure time filter in HH:MM",
        ),
        destination: Optional[str] = Query(
            max_length=100,
            default=None,
            description="Optional case-insensitive filter on trip headsign, final stop, or route name",
        ),
        limit: int = Query(
            default=50,
            ge=1,
            le=500,
            description="Maximum scheduled departures to return (default 50, max 500)",
        ),
        svc: TimetableService = Depends(get_service),
    ) -> StationScheduleResponse:
        return await svc.get_station_schedule(
            code=code,
            travel_date=travel_date,
            from_time=from_time,
            to_time=to_time,
            destination=destination,
            limit=limit,
        )

    @app.get("/trains", response_model=CurrentTrainsResponse, tags=["Trains"])
    async def list_current_trains(
        type: StationType = Query(
            default="A",
            description="Train type filter: A=All, M=Mainline, S=Suburban, D=DART",
        ),
        status: Optional[TrainStatus] = Query(
            default=None,
            description="Optional status filter: R=Running, N=Not yet running, T=Terminated",
        ),
        svc: TimetableService = Depends(get_service),
    ) -> CurrentTrainsResponse:
        return await svc.get_current_trains(train_type=type, status=status)

    @app.get("/trains/{train_id}", response_model=TrainMovementsResponse, tags=["Trains"])
    async def get_train_movements(
        train_id: str = ApiPath(..., min_length=1, max_length=16),
        travel_date: Optional[date] = Query(
            default=None,
            alias="date",
            description="Service date in ISO YYYY-MM-DD (defaults to today in Europe/Dublin)",
        ),
        svc: TimetableService = Depends(get_service),
    ) -> TrainMovementsResponse:
        return await svc.get_train_movements(train_id=train_id, travel_date=travel_date)

    @app.get("/next-train", response_model=NextTrainResponse, tags=["Convenience"])
    async def next_train(
        from_station: str = Query(
            ...,
            max_length=32,
            alias="from",
            min_length=1,
            description="Origin station code (e.g. CNLLY) or name/alias (e.g. Heuston)",
        ),
        to: Optional[str] = Query(
            max_length=32,
            default=None,
            description="Optional destination station code or name substring filter",
        ),
        travel_date: Optional[date] = Query(
            default=None,
            alias="date",
            description="Optional ISO YYYY-MM-DD date (future dates automatically use NTA GTFS Static)",
        ),
        include_schedule: bool = Query(
            default=False,
            description="When true, also include upcoming GTFS Static scheduled departures",
        ),
        mins: int = Query(
            default=90,
            ge=5,
            le=90,
            description="Realtime lookahead window in minutes (5-90)",
        ),
        limit: int = Query(
            default=5,
            ge=1,
            le=20,
            description="Maximum number of upcoming trains to return",
        ),
        svc: TimetableService = Depends(get_service),
    ) -> NextTrainResponse:
        return await svc.get_next_train(
            from_query=from_station,
            to_query=to,
            mins=mins,
            limit=limit,
            travel_date=travel_date,
            include_schedule=include_schedule,
        )

    @app.get(
        "/journeys",
        response_model=JourneysResponse,
        tags=["Journeys"],
    )
    async def get_journeys(
        from_station: str = Query(
            ...,
            max_length=32,
            alias="from",
            description="Origin station code or name (e.g. CNLLY, HSTON, Dublin Connolly)",
        ),
        to_station: Optional[str] = Query(
            max_length=32,
            default=None,
            alias="to",
            description="Optional destination station code or name (e.g. BRAY, CORK, Galway)",
        ),
        date: Optional[date] = Query(
            default=None,
            description="Travel date YYYY-MM-DD (defaults to today in Europe/Dublin)",
        ),
        from_time: Optional[str] = Query(
            max_length=8, pattern=r"^\d{1,2}:\d{2}(:\d{2})?$",
            default=None,
            description="Start of departure window HH:MM (e.g. 07:00)",
        ),
        to_time: Optional[str] = Query(
            max_length=8, pattern=r"^\d{1,2}:\d{2}(:\d{2})?$",
            default=None,
            description="End of departure window HH:MM (e.g. 10:00)",
        ),
        limit: int = Query(
            default=50,
            ge=1,
            le=200,
            description="Maximum journeys to return",
        ),
        svc: TimetableService = Depends(get_service),
    ) -> JourneysResponse:
        return await svc.get_journeys(
            from_query=from_station,
            to_query=to_station,
            travel_date=date,
            from_time=from_time,
            to_time=to_time,
            limit=limit,
        )

    @app.get(
        "/gtfs-r/trip-updates",
        response_model=GtfsRealtimeTripUpdatesResponse,
        tags=["GTFS Realtime v2"],
        responses={
            503: {
                "description": "NTA_GTFS_R_API_KEY is not configured or upstream circuit breaker is open"
            }
        },
    )
    async def gtfs_r_trip_updates(
        trip_id: Optional[str] = Query(max_length=64, default=None, description="Filter by exact GTFS trip_id"),
        route_id: Optional[str] = Query(max_length=64, default=None, description="Filter by exact GTFS route_id"),
        stop_id: Optional[str] = Query(max_length=64, default=None, description="Filter to updates touching stop_id"),
        irish_rail_only: bool = Query(
            default=True,
            description="Filter national NTA feed to Irish Rail trips/routes (using loaded GTFS Static IDs)",
        ),
        svc: TimetableService = Depends(get_service),
    ) -> GtfsRealtimeTripUpdatesResponse:
        return await svc.get_gtfs_r_trip_updates(
            trip_id=trip_id,
            route_id=route_id,
            stop_id=stop_id,
            irish_rail_only=irish_rail_only,
        )

    @app.get(
        "/gtfs-r/vehicles",
        response_model=GtfsRealtimeVehiclesResponse,
        tags=["GTFS Realtime v2"],
        responses={
            503: {
                "description": "NTA_GTFS_R_API_KEY is not configured or upstream circuit breaker is open"
            }
        },
    )
    async def gtfs_r_vehicles(
        trip_id: Optional[str] = Query(max_length=64, default=None, description="Filter by exact GTFS trip_id"),
        route_id: Optional[str] = Query(max_length=64, default=None, description="Filter by exact GTFS route_id"),
        irish_rail_only: bool = Query(
            default=True,
            description="Filter national NTA feed to Irish Rail trips/routes (using loaded GTFS Static IDs)",
        ),
        svc: TimetableService = Depends(get_service),
    ) -> GtfsRealtimeVehiclesResponse:
        return await svc.get_gtfs_r_vehicles(
            trip_id=trip_id,
            route_id=route_id,
            irish_rail_only=irish_rail_only,
        )

    return app


app = create_app()
