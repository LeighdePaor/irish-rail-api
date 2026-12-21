"""Pydantic v2 response schemas for the Irish Rail JSON API."""

from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field

CacheState = Literal["hit", "miss", "stale"]
StationType = Literal["A", "M", "S", "D"]
TrainStatus = Literal["R", "N", "T"]


class ResponseMeta(BaseModel):
    source: str = Field(default="irish_rail_realtime_xml")
    fetched_at: str = Field(description="ISO-8601 UTC timestamp when upstream data was fetched")
    fetched_at_dublin: str = Field(description="ISO-8601 Europe/Dublin timestamp")
    cache: CacheState = Field(description="Cache status: hit, miss, or stale")
    ttl_seconds: int = Field(description="Configured cache TTL for this resource")
    count: int = Field(description="Number of items returned")
    attribution: Optional[str] = Field(
        default=None,
        description="Open-data licence attribution when applicable (e.g. NTA CC BY 4.0)",
    )


class Station(BaseModel):
    code: str = Field(description="4-5 letter Irish Rail station code, e.g. CNLLY, HSTON")
    id: int = Field(description="Numeric Irish Rail station ID")
    name: str = Field(description="Official station description/name")
    alias: Optional[str] = Field(default=None, description="Alternative station name, if any")
    latitude: Optional[float] = None
    longitude: Optional[float] = None


class StationListResponse(BaseModel):
    data: list[Station]
    meta: ResponseMeta


class StationResponse(BaseModel):
    data: Station
    meta: ResponseMeta


class Departure(BaseModel):
    train_code: str
    train_date: str = Field(description="Service start date (ISO YYYY-MM-DD when parseable)")
    train_type: Optional[str] = None
    station_code: str
    station_name: str
    origin: str
    origin_time: Optional[str] = None
    destination: str
    destination_time: Optional[str] = None
    direction: Optional[str] = None
    status: Optional[str] = None
    last_location: Optional[str] = None
    due_in_mins: Optional[int] = None
    late_mins: Optional[int] = None
    scheduled_arrival: Optional[str] = Field(
        default=None, description="HH:MM local time; null for trains originating here"
    )
    scheduled_departure: Optional[str] = Field(
        default=None, description="HH:MM local time; null for trains terminating here"
    )
    expected_arrival: Optional[str] = Field(
        default=None, description="HH:MM local time; null for trains originating here"
    )
    expected_departure: Optional[str] = Field(
        default=None, description="HH:MM local time; null for trains terminating here"
    )
    location_type: Optional[str] = Field(
        default=None, description="O=Origin, S=Stop, D=Destination"
    )
    query_time: Optional[str] = None


class StationDeparturesResponse(BaseModel):
    station: Station
    mins: int
    data: list[Departure]
    meta: ResponseMeta


class CurrentTrain(BaseModel):
    train_code: str
    train_date: str
    status: str = Field(description="R=Running, N=Not yet running, T=Terminated")
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    direction: Optional[str] = None
    public_message: Optional[str] = None


class CurrentTrainsResponse(BaseModel):
    data: list[CurrentTrain]
    meta: ResponseMeta


class TrainMovement(BaseModel):
    location_order: int
    location_code: str
    location_name: Optional[str] = None
    location_type: Optional[str] = Field(
        default=None, description="O=Origin, S=Stop, T=TimingPoint, D=Destination"
    )
    stop_type: Optional[str] = Field(
        default=None, description="C=Current, N=Next, or null"
    )
    scheduled_arrival: Optional[str] = None
    scheduled_departure: Optional[str] = None
    expected_arrival: Optional[str] = None
    expected_departure: Optional[str] = None
    arrival: Optional[str] = Field(default=None, description="Actual arrival time, if recorded")
    departure: Optional[str] = Field(default=None, description="Actual departure time, if recorded")
    auto_arrival: Optional[bool] = None
    auto_depart: Optional[bool] = None


class TrainMovementsResponse(BaseModel):
    train_code: str
    train_date: str
    origin: Optional[str] = None
    destination: Optional[str] = None
    data: list[TrainMovement]
    meta: ResponseMeta


# --- NTA GTFS Static models ---


class ScheduledDeparture(BaseModel):
    trip_id: str
    train_code: Optional[str] = Field(
        default=None, description="GTFS trip_short_name (often matches Irish Rail TrainCode)"
    )
    route_id: str
    route_short_name: Optional[str] = None
    route_long_name: Optional[str] = None
    service_id: str
    service_date: str = Field(description="ISO YYYY-MM-DD service date")
    stop_id: str
    stop_name: str
    stop_sequence: int
    headsign: Optional[str] = Field(
        default=None, description="Trip headsign (or final stop name when headsign is blank)"
    )
    arrival_time: str = Field(description="Raw GTFS HH:MM:SS (may exceed 24:00:00 after midnight)")
    departure_time: str = Field(description="Raw GTFS HH:MM:SS (may exceed 24:00:00 after midnight)")
    arrival_time_display: str = Field(description="Normalised 24h HH:MM local time")
    departure_time_display: str = Field(description="Normalised 24h HH:MM local time")
    is_next_day: bool = Field(
        default=False, description="True when departure_time is >= 24:00:00 (post-midnight)"
    )
    pickup_type: Optional[int] = None
    drop_off_type: Optional[int] = None


class StationScheduleResponse(BaseModel):
    station: Station
    gtfs_stop_id: str
    gtfs_stop_name: str
    date: str = Field(description="ISO YYYY-MM-DD service date")
    data: list[ScheduledDeparture]
    meta: ResponseMeta


class NextTrainResponse(BaseModel):
    origin_station: Station
    destination_filter: Optional[str] = None
    date: Optional[str] = Field(
        default=None,
        description="ISO YYYY-MM-DD when queried for a specific/future date via GTFS static",
    )
    mins: int
    next_train: Optional[Departure] = None
    departures: list[Departure]
    scheduled_departures: list[ScheduledDeparture] = Field(
        default_factory=list,
        description="GTFS static scheduled departures (populated on future dates, include_schedule=true, or realtime fallback)",
    )
    meta: ResponseMeta



class JourneyItem(BaseModel):
    trip_id: Optional[str] = None
    train_code: Optional[str] = None
    route_short_name: Optional[str] = None
    route_name: Optional[str] = None
    headsign: Optional[str] = None
    origin_stop_name: str
    destination_stop_name: Optional[str] = None
    departure_time: str = Field(
        description="Scheduled departure time (GTFS HH:MM:SS or HH:MM)"
    )
    departure_time_display: str = Field(description="Normalised 24h HH:MM local time")
    arrival_time: Optional[str] = Field(
        default=None, description="Scheduled arrival time at destination (when 'to' is provided)"
    )
    arrival_time_display: Optional[str] = Field(
        default=None, description="Normalised 24h HH:MM arrival time at destination"
    )
    duration_mins: Optional[int] = Field(
        default=None, description="Scheduled journey duration in minutes (when 'to' is provided)"
    )
    is_next_day: bool = Field(
        default=False, description="True when departure_time is >= 24:00:00 (post-midnight)"
    )
    realtime: bool = Field(
        default=False, description="True when enriched with or sourced from Irish Rail live data"
    )
    due_in_mins: Optional[int] = None
    late_mins: Optional[int] = None
    expected_departure: Optional[str] = None
    status: Optional[str] = None
    last_location: Optional[str] = None


class JourneysResponse(BaseModel):
    origin_station: Station
    destination_station: Optional[Station] = None
    date: str = Field(description="ISO YYYY-MM-DD travel date")
    from_time: Optional[str] = None
    to_time: Optional[str] = None
    realtime_enriched: bool = False
    data: list[JourneyItem]
    meta: ResponseMeta


# --- NTA GTFS-Realtime v2 models ---


class GtfsRealtimeStopTimeUpdate(BaseModel):
    stop_sequence: Optional[int] = None
    stop_id: Optional[str] = None
    arrival_delay_seconds: Optional[int] = None
    arrival_time: Optional[int] = None
    departure_delay_seconds: Optional[int] = None
    departure_time: Optional[int] = None
    schedule_relationship: Optional[str] = None


class GtfsRealtimeTripUpdate(BaseModel):
    entity_id: str
    trip_id: str
    route_id: Optional[str] = None
    start_date: Optional[str] = None
    start_time: Optional[str] = None
    schedule_relationship: Optional[str] = None
    vehicle_id: Optional[str] = None
    timestamp: Optional[int] = None
    stop_time_updates: list[GtfsRealtimeStopTimeUpdate] = Field(default_factory=list)


class GtfsRealtimeTripUpdatesResponse(BaseModel):
    feed_timestamp: Optional[int] = None
    irish_rail_only: bool = True
    data: list[GtfsRealtimeTripUpdate]
    meta: ResponseMeta


class GtfsRealtimeVehicle(BaseModel):
    entity_id: str
    trip_id: Optional[str] = None
    route_id: Optional[str] = None
    start_date: Optional[str] = None
    start_time: Optional[str] = None
    vehicle_id: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    bearing: Optional[float] = None
    speed: Optional[float] = None
    timestamp: Optional[int] = None
    current_status: Optional[str] = None
    stop_id: Optional[str] = None


class GtfsRealtimeVehiclesResponse(BaseModel):
    feed_timestamp: Optional[int] = None
    irish_rail_only: bool = True
    data: list[GtfsRealtimeVehicle]
    meta: ResponseMeta


# --- Health & Status models ---


class CacheStats(BaseModel):
    entries: int
    hits: int
    misses: int
    stale_hits: int
    coalesced: int


class CircuitBreakerStatus(BaseModel):
    state: Literal["closed", "open", "half_open"]
    consecutive_failures: int
    opened_at: Optional[str] = None
    base_url: str


class GtfsStaticStatus(BaseModel):
    loaded: bool
    db_path: str
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    fetched_at: Optional[str] = None
    feed_start_date: Optional[str] = None
    feed_end_date: Optional[str] = None
    stops_count: int = 0
    routes_count: int = 0
    trips_count: int = 0


class GtfsRealtimeStatus(BaseModel):
    configured: bool
    status: Literal["ok", "degraded", "disabled_no_api_key"]
    base_url: str
    consecutive_failures: int = 0
    circuit_breaker_state: Literal["closed", "open", "half_open"] = "closed"


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    uptime_seconds: float
    cache: CacheStats
    upstream: CircuitBreakerStatus
    gtfs_static: GtfsStaticStatus
    gtfs_realtime: GtfsRealtimeStatus
