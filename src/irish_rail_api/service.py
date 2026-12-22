"""High-level Irish Rail timetable service combining Realtime XML, NTA GTFS Static, and NTA GTFS-R v2."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from .cache import AsyncTTLCache
from .config import Settings
from .gtfs_realtime import NtaGtfsRealtimeClient
from .gtfs_static import (
    NTA_ATTRIBUTION,
    GtfsStaticNotLoadedError,
    GtfsStaticStore,
    _normalize_station_name,
    parse_filter_time_seconds,
)
from .models import (
    CacheState,
    CurrentTrainsResponse,
    Departure,
    GtfsRealtimeTripUpdatesResponse,
    GtfsRealtimeVehiclesResponse,
    JourneyItem,
    JourneysResponse,
    NextTrainResponse,
    ResponseMeta,
    ScheduledDeparture,
    Station,
    StationDeparturesResponse,
    StationListResponse,
    StationResponse,
    StationScheduleResponse,
    StationType,
    TrainMovementsResponse,
    TrainStatus,
)
from .upstream import CircuitBreakerOpenError, IrishRailClient, UpstreamError
from .xml_parser import (
    canonical_station_code,
    deduplicate_stations,
    parse_current_trains_xml,
    parse_station_data_xml,
    parse_stations_xml,
    parse_train_movements_xml,
)

DUBLIN_TZ = ZoneInfo("Europe/Dublin")


class NotFoundError(LookupError):
    """Raised when a requested station, stop mapping, or train does not exist."""


class TimetableService:
    def __init__(
        self,
        settings: Settings,
        client: IrishRailClient,
        cache: AsyncTTLCache,
        gtfs_static: Optional[GtfsStaticStore] = None,
        gtfs_realtime: Optional[NtaGtfsRealtimeClient] = None,
    ):
        self.settings = settings
        self.client = client
        self.cache = cache
        self.gtfs_static = gtfs_static or GtfsStaticStore(settings)
        self.gtfs_realtime = gtfs_realtime or NtaGtfsRealtimeClient(settings)

    @staticmethod
    def _build_meta(
        fetched_at: datetime,
        cache_state: CacheState,
        ttl_seconds: int,
        count: int,
        *,
        source: str = "irish_rail_realtime_xml",
        attribution: Optional[str] = None,
    ) -> ResponseMeta:
        utc_dt = fetched_at.astimezone(timezone.utc)
        dublin_dt = fetched_at.astimezone(DUBLIN_TZ)
        return ResponseMeta(
            source=source,
            fetched_at=utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            fetched_at_dublin=dublin_dt.isoformat(timespec="seconds"),
            cache=cache_state,
            ttl_seconds=ttl_seconds,
            count=count,
            attribution=attribution,
        )

    def _gtfs_static_fetched_at(self) -> datetime:
        st = self.gtfs_static.get_status()
        if st.fetched_at:
            try:
                return datetime.fromisoformat(st.fetched_at.replace("Z", "+00:00"))
            except ValueError:
                pass
        return datetime.now(timezone.utc)

    async def _fetch_all_stations_raw(
        self, station_type: StationType = "A"
    ) -> tuple[list[Station], datetime, CacheState]:
        key = f"stations:{station_type}"

        async def _load() -> list[Station]:
            if station_type == "A":
                xml_text = await self.client.fetch_xml("getAllStationsXML")
            else:
                xml_text = await self.client.fetch_xml(
                    "getAllStationsXML_WithStationType",
                    params={"StationType": station_type},
                )
            return parse_stations_xml(xml_text)

        return await self.cache.get_or_fetch(key, self.settings.ttl_stations_seconds, _load)

    async def list_stations(
        self,
        station_type: StationType = "A",
        q: Optional[str] = None,
        include_all: bool = False,
    ) -> StationListResponse:
        stations, fetched_at, cache_state = await self._fetch_all_stations_raw(station_type)
        if not include_all:
            stations = deduplicate_stations(stations)
        if q:
            needle = q.strip().lower()
            stations = [
                s
                for s in stations
                if needle in s.name.lower()
                or needle in s.code.lower()
                or (s.alias is not None and needle in s.alias.lower())
            ]
        return StationListResponse(
            data=stations,
            meta=self._build_meta(
                fetched_at, cache_state, self.settings.ttl_stations_seconds, len(stations)
            ),
        )

    async def get_station(self, code: str) -> StationResponse:
        stations, fetched_at, cache_state = await self._fetch_all_stations_raw("A")
        raw_target = code.strip().upper()
        canonical = canonical_station_code(raw_target)
        for target in (canonical, raw_target):
            for station in stations:
                if station.code == target:
                    return StationResponse(
                        data=station,
                        meta=self._build_meta(
                            fetched_at, cache_state, self.settings.ttl_stations_seconds, 1
                        ),
                    )
        raise NotFoundError(f"Station '{code}' not found")

    async def resolve_station(self, query: str) -> Station:
        """Resolve a station by exact code (including legacy aliases), exact name/alias, or best substring match."""
        raw_stations, _, _ = await self._fetch_all_stations_raw("A")
        stations = deduplicate_stations(raw_stations)
        needle = query.strip()
        if not needle:
            raise NotFoundError("Station query cannot be empty")
        raw_upper = needle.upper()
        canonical = canonical_station_code(raw_upper)
        lower = needle.lower()

        for target in (canonical, raw_upper):
            for s in stations:
                if s.code == target:
                    return s
        for s in raw_stations:
            if s.code == raw_upper:
                return s
        for s in stations:
            if s.name.lower() == lower or (s.alias and s.alias.lower() == lower):
                return s
        prefix_matches = [
            s
            for s in stations
            if s.name.lower().startswith(lower)
            or (s.alias and s.alias.lower().startswith(lower))
        ]
        if prefix_matches:
            return prefix_matches[0]
        sub_matches = [
            s
            for s in stations
            if lower in s.name.lower() or (s.alias and lower in s.alias.lower())
        ]
        if sub_matches:
            return sub_matches[0]
        raise NotFoundError(f"No station matching '{query}'")

    async def get_station_departures(
        self,
        code: str,
        mins: int = 90,
        direction: Optional[str] = None,
        destination: Optional[str] = None,
        train_type: Optional[str] = None,
    ) -> StationDeparturesResponse:
        station_resp = await self.get_station(code)
        station = station_resp.data
        key = f"departures:{station.code}:{mins}"

        async def _load() -> list[Departure]:
            xml_text = await self.client.fetch_xml(
                "getStationDataByCodeXML_WithNumMins",
                params={"StationCode": station.code, "NumMins": mins},
            )
            return parse_station_data_xml(xml_text)

        departures, fetched_at, cache_state = await self.cache.get_or_fetch(
            key, self.settings.ttl_departures_seconds, _load
        )

        filtered = departures
        if direction:
            d_needle = direction.strip().lower()
            filtered = [
                d for d in filtered if d.direction and d_needle in d.direction.lower()
            ]
        if destination:
            dest_needle = destination.strip().lower()
            filtered = [
                d for d in filtered if dest_needle in d.destination.lower()
            ]
        if train_type:
            t_needle = train_type.strip().lower()
            filtered = [
                d for d in filtered if d.train_type and t_needle in d.train_type.lower()
            ]

        return StationDeparturesResponse(
            station=station,
            mins=mins,
            data=filtered,
            meta=self._build_meta(
                fetched_at, cache_state, self.settings.ttl_departures_seconds, len(filtered)
            ),
        )

    async def get_station_schedule(
        self,
        code: str,
        travel_date: Optional[date] = None,
        from_time: Optional[str] = None,
        to_time: Optional[str] = None,
        destination: Optional[str] = None,
        limit: int = 50,
    ) -> StationScheduleResponse:
        station = (await self.get_station(code)).data
        if travel_date is None:
            travel_date = datetime.now(DUBLIN_TZ).date()

        mapped = self.gtfs_static.resolve_stop_for_station(station)
        if mapped is None:
            raise NotFoundError(
                f"No NTA GTFS stop mapping found for station '{station.code}' ({station.name})"
            )
        stop_id, stop_name = mapped
        rows = self.gtfs_static.get_station_schedule(
            stop_id=stop_id,
            stop_name=stop_name,
            service_date=travel_date,
            from_time=from_time,
            to_time=to_time,
            destination=destination,
            limit=limit,
        )
        return StationScheduleResponse(
            station=station,
            gtfs_stop_id=stop_id,
            gtfs_stop_name=stop_name,
            date=travel_date.isoformat(),
            data=rows,
            meta=self._build_meta(
                self._gtfs_static_fetched_at(),
                "hit",
                self.settings.gtfs_min_refresh_seconds,
                len(rows),
                source="nta_gtfs_static",
                attribution=NTA_ATTRIBUTION,
            ),
        )

    async def get_current_trains(
        self,
        train_type: StationType = "A",
        status: Optional[TrainStatus] = None,
    ) -> CurrentTrainsResponse:
        key = f"trains:{train_type}"

        async def _load():
            if train_type == "A":
                xml_text = await self.client.fetch_xml("getCurrentTrainsXML")
            else:
                xml_text = await self.client.fetch_xml(
                    "getCurrentTrainsXML_WithTrainType",
                    params={"TrainType": train_type},
                )
            return parse_current_trains_xml(xml_text)

        trains, fetched_at, cache_state = await self.cache.get_or_fetch(
            key, self.settings.ttl_trains_seconds, _load
        )
        if status:
            trains = [t for t in trains if t.status == status]

        return CurrentTrainsResponse(
            data=trains,
            meta=self._build_meta(
                fetched_at, cache_state, self.settings.ttl_trains_seconds, len(trains)
            ),
        )

    async def get_train_movements(
        self,
        train_id: str,
        travel_date: Optional[date] = None,
    ) -> TrainMovementsResponse:
        if travel_date is None:
            travel_date = datetime.now(DUBLIN_TZ).date()
        clean_id = train_id.strip().upper()
        iso_date = travel_date.isoformat()
        ir_date = travel_date.strftime("%d %b %Y").lower()
        key = f"movements:{clean_id}:{iso_date}"

        async def _load():
            xml_text = await self.client.fetch_xml(
                "getTrainMovementsXML",
                params={"TrainId": clean_id, "TrainDate": ir_date},
            )
            return parse_train_movements_xml(xml_text)

        parsed, fetched_at, cache_state = await self.cache.get_or_fetch(
            key, self.settings.ttl_movements_seconds, _load
        )
        train_code, parsed_date, origin, destination, movements = parsed
        if not movements:
            raise NotFoundError(
                f"No movements found for train '{clean_id}' on {iso_date}"
            )

        return TrainMovementsResponse(
            train_code=train_code or clean_id,
            train_date=parsed_date or iso_date,
            origin=origin,
            destination=destination,
            data=movements,
            meta=self._build_meta(
                fetched_at, cache_state, self.settings.ttl_movements_seconds, len(movements)
            ),
        )

    async def get_next_train(
        self,
        from_query: str,
        to_query: Optional[str] = None,
        mins: int = 90,
        limit: int = 5,
        travel_date: Optional[date] = None,
        include_schedule: bool = False,
    ) -> NextTrainResponse:
        origin_station = await self.resolve_station(from_query)
        dest_filter_display = to_query.strip() if to_query else None
        today_dublin = datetime.now(DUBLIN_TZ).date()

        # Resolve destination name if caller passed a station code
        dest_needles: set[str] = set()
        dest_schedule_filter: Optional[str] = dest_filter_display
        if dest_filter_display:
            dest_needles.add(dest_filter_display.lower())
            try:
                dest_station = await self.resolve_station(dest_filter_display)
                dest_needles.add(dest_station.name.lower())
                if dest_station.alias:
                    dest_needles.add(dest_station.alias.lower())
                # If caller passed an uppercase station code (e.g. HSTON), use the name for GTFS headsign matching
                if dest_filter_display.upper() == dest_station.code:
                    dest_schedule_filter = dest_station.name.replace("Dublin ", "")
            except NotFoundError:
                pass

        # Future/specific date -> query GTFS static directly
        if travel_date is not None and travel_date != today_dublin:
            sched_resp = await self.get_station_schedule(
                origin_station.code,
                travel_date=travel_date,
                destination=dest_schedule_filter,
                limit=limit,
            )
            return NextTrainResponse(
                origin_station=origin_station,
                destination_filter=dest_filter_display,
                date=travel_date.isoformat(),
                mins=mins,
                next_train=None,
                departures=[],
                scheduled_departures=sched_resp.data,
                meta=sched_resp.meta,
            )

        # Today -> realtime XML first
        dep_resp = await self.get_station_departures(origin_station.code, mins=mins)
        departures = dep_resp.data
        if dest_needles:
            departures = [
                d
                for d in departures
                if any(n in d.destination.lower() for n in dest_needles)
            ]

        sliced = departures[:limit]
        scheduled: list[ScheduledDeparture] = []
        meta = dep_resp.meta.model_copy(update={"count": len(sliced)})

        # Supplement or fall back to GTFS static if requested or realtime window is empty
        should_query_gtfs = (include_schedule or len(sliced) == 0) and self.gtfs_static.is_loaded()
        if should_query_gtfs:
            try:
                now_hhmm = datetime.now(DUBLIN_TZ).strftime("%H:%M")
                sched_resp = await self.get_station_schedule(
                    origin_station.code,
                    travel_date=today_dublin,
                    from_time=now_hhmm,
                    destination=dest_schedule_filter,
                    limit=limit,
                )
                scheduled = sched_resp.data
                if len(sliced) == 0 and scheduled:
                    meta = sched_resp.meta
            except (NotFoundError, GtfsStaticNotLoadedError):
                pass

        return NextTrainResponse(
            origin_station=origin_station,
            destination_filter=dest_filter_display,
            date=today_dublin.isoformat() if (include_schedule or scheduled) else None,
            mins=mins,
            next_train=sliced[0] if sliced else None,
            departures=sliced,
            scheduled_departures=scheduled,
            meta=meta,
        )


    @staticmethod
    def _match_realtime_departure(
        item: JourneyItem,
        by_code: dict[str, Departure],
        departures: list[Departure],
    ) -> Optional[Departure]:
        if item.train_code:
            code_key = item.train_code.strip().upper()
            if code_key in by_code:
                return by_code[code_key]

        item_head = _normalize_station_name(item.headsign or "")
        item_dest = _normalize_station_name(item.destination_stop_name or "")
        for dep in departures:
            if dep.scheduled_departure != item.departure_time_display:
                continue
            dep_dest = _normalize_station_name(dep.destination)
            if item_head and dep_dest and (item_head in dep_dest or dep_dest in item_head):
                return dep
            if item_dest and dep_dest and (item_dest in dep_dest or dep_dest in item_dest):
                return dep
        return None

    async def get_journeys(
        self,
        from_query: str,
        to_query: Optional[str] = None,
        travel_date: Optional[date] = None,
        from_time: Optional[str] = None,
        to_time: Optional[str] = None,
        limit: int = 50,
    ) -> JourneysResponse:
        origin_station = await self.resolve_station(from_query)
        dest_station: Optional[Station] = None
        if to_query and to_query.strip():
            dest_station = await self.resolve_station(to_query)
            if dest_station.code == origin_station.code:
                raise ValueError("Origin and destination stations must be different")

        today_dublin = datetime.now(DUBLIN_TZ).date()
        effective_date = travel_date or today_dublin

        # Validate time filters upfront so malformed values always return 422
        from_secs = parse_filter_time_seconds(from_time) if from_time else None
        to_secs = parse_filter_time_seconds(to_time) if to_time else None

        if self.gtfs_static.is_loaded():
            orig_mapped = self.gtfs_static.resolve_stop_for_station(origin_station)
            if orig_mapped is None:
                raise NotFoundError(
                    f"No GTFS stop mapping found for station '{origin_station.code}' ({origin_station.name})"
                )
            orig_stop_id, orig_stop_name = orig_mapped

            dest_stop_id: Optional[str] = None
            dest_stop_name: Optional[str] = None
            if dest_station is not None:
                dest_mapped = self.gtfs_static.resolve_stop_for_station(dest_station)
                if dest_mapped is None:
                    raise NotFoundError(
                        f"No GTFS stop mapping found for station '{dest_station.code}' ({dest_station.name})"
                    )
                dest_stop_id, dest_stop_name = dest_mapped

            items = self.gtfs_static.get_journeys(
                origin_stop_id=orig_stop_id,
                origin_stop_name=orig_stop_name,
                dest_stop_id=dest_stop_id,
                dest_stop_name=dest_stop_name,
                service_date=effective_date,
                from_time=from_time,
                to_time=to_time,
                limit=limit,
            )

            realtime_enriched = False
            any_live = False
            if effective_date == today_dublin:
                try:
                    dep_resp = await self.get_station_departures(origin_station.code, mins=90)
                    realtime_enriched = True
                    by_code = {
                        d.train_code.strip().upper(): d
                        for d in dep_resp.data
                        if d.train_code
                    }
                    for item in items:
                        matched = self._match_realtime_departure(item, by_code, dep_resp.data)
                        if matched is not None:
                            any_live = True
                            item.realtime = True
                            item.due_in_mins = matched.due_in_mins
                            item.late_mins = matched.late_mins
                            item.expected_departure = matched.expected_departure
                            item.status = matched.status
                            item.last_location = matched.last_location
                            if not item.train_code and matched.train_code:
                                item.train_code = matched.train_code
                except (UpstreamError, CircuitBreakerOpenError):
                    pass

            source = (
                "nta_gtfs_static+irish_rail_realtime_xml"
                if any_live
                else "nta_gtfs_static"
            )
            return JourneysResponse(
                origin_station=origin_station,
                destination_station=dest_station,
                date=effective_date.isoformat(),
                from_time=from_time,
                to_time=to_time,
                realtime_enriched=realtime_enriched,
                data=items,
                meta=self._build_meta(
                    self._gtfs_static_fetched_at(),
                    "hit",
                    self.settings.gtfs_min_refresh_seconds,
                    len(items),
                    source=source,
                    attribution=NTA_ATTRIBUTION,
                ),
            )

        # Fallback when GTFS static DB is not loaded
        if effective_date != today_dublin:
            raise GtfsStaticNotLoadedError(
                f"GTFS static schedule data is not loaded yet; cannot query future date {effective_date.isoformat()}."
            )

        dep_resp = await self.get_station_departures(origin_station.code, mins=90)
        dest_needles: set[str] = set()
        if dest_station is not None:
            dest_needles.add(_normalize_station_name(dest_station.name))
            dest_needles.add(dest_station.name.lower())
            if dest_station.alias:
                dest_needles.add(_normalize_station_name(dest_station.alias))
                dest_needles.add(dest_station.alias.lower())
            dest_needles.discard("")

        fallback_items: list[JourneyItem] = []
        for dep in dep_resp.data:
            dep_hhmm = dep.scheduled_departure or dep.expected_departure
            if not dep_hhmm:
                continue
            if dest_needles:
                dep_dest_raw = dep.destination.lower()
                dep_dest_norm = _normalize_station_name(dep.destination)
                if not any(
                    n in dep_dest_raw or (dep_dest_norm and (n in dep_dest_norm or dep_dest_norm in n))
                    for n in dest_needles
                ):
                    continue
            try:
                dep_secs = parse_filter_time_seconds(dep_hhmm)
            except ValueError:
                continue
            if from_secs is not None and dep_secs < from_secs:
                continue
            if to_secs is not None and dep_secs > to_secs:
                continue

            fallback_items.append(
                JourneyItem(
                    trip_id=None,
                    train_code=dep.train_code,
                    route_short_name=dep.train_type,
                    route_name=dep.train_type,
                    headsign=dep.destination,
                    origin_stop_name=origin_station.name,
                    destination_stop_name=dest_station.name if dest_station else dep.destination,
                    departure_time=dep_hhmm,
                    departure_time_display=dep_hhmm[:5],
                    arrival_time=None,
                    arrival_time_display=None,
                    duration_mins=None,
                    is_next_day=False,
                    realtime=True,
                    due_in_mins=dep.due_in_mins,
                    late_mins=dep.late_mins,
                    expected_departure=dep.expected_departure,
                    status=dep.status,
                    last_location=dep.last_location,
                )
            )
            if len(fallback_items) >= limit:
                break

        return JourneysResponse(
            origin_station=origin_station,
            destination_station=dest_station,
            date=effective_date.isoformat(),
            from_time=from_time,
            to_time=to_time,
            realtime_enriched=True,
            data=fallback_items,
            meta=dep_resp.meta.model_copy(update={"count": len(fallback_items)}),
        )

    async def get_gtfs_r_trip_updates(
        self,
        *,
        trip_id: Optional[str] = None,
        route_id: Optional[str] = None,
        stop_id: Optional[str] = None,
        irish_rail_only: bool = True,
    ) -> GtfsRealtimeTripUpdatesResponse:
        async def _load():
            return await self.gtfs_realtime.fetch_trip_updates()

        (feed_ts, updates), fetched_at, cache_state = await self.cache.get_or_fetch(
            "gtfs_r:trip_updates", self.settings.ttl_gtfs_r_seconds, _load
        )

        filtered = updates
        if irish_rail_only:
            ir_trips, ir_routes = self.gtfs_static.get_irish_rail_ids()
            if ir_trips or ir_routes:
                filtered = [
                    u
                    for u in filtered
                    if u.trip_id in ir_trips or (u.route_id is not None and u.route_id in ir_routes)
                ]
        if trip_id:
            filtered = [u for u in filtered if u.trip_id == trip_id]
        if route_id:
            filtered = [u for u in filtered if u.route_id == route_id]
        if stop_id:
            filtered = [
                u
                for u in filtered
                if any(s.stop_id == stop_id for s in u.stop_time_updates)
            ]

        return GtfsRealtimeTripUpdatesResponse(
            feed_timestamp=feed_ts,
            irish_rail_only=irish_rail_only,
            data=filtered,
            meta=self._build_meta(
                fetched_at,
                cache_state,
                self.settings.ttl_gtfs_r_seconds,
                len(filtered),
                source="nta_gtfs_realtime_v2",
                attribution=NTA_ATTRIBUTION,
            ),
        )

    async def get_gtfs_r_vehicles(
        self,
        *,
        trip_id: Optional[str] = None,
        route_id: Optional[str] = None,
        irish_rail_only: bool = True,
    ) -> GtfsRealtimeVehiclesResponse:
        async def _load():
            return await self.gtfs_realtime.fetch_vehicles()

        (feed_ts, vehicles), fetched_at, cache_state = await self.cache.get_or_fetch(
            "gtfs_r:vehicles", self.settings.ttl_gtfs_r_seconds, _load
        )

        filtered = vehicles
        if irish_rail_only:
            ir_trips, ir_routes = self.gtfs_static.get_irish_rail_ids()
            if ir_trips or ir_routes:
                filtered = [
                    v
                    for v in filtered
                    if (v.trip_id is not None and v.trip_id in ir_trips)
                    or (v.route_id is not None and v.route_id in ir_routes)
                ]
        if trip_id:
            filtered = [v for v in filtered if v.trip_id == trip_id]
        if route_id:
            filtered = [v for v in filtered if v.route_id == route_id]

        return GtfsRealtimeVehiclesResponse(
            feed_timestamp=feed_ts,
            irish_rail_only=irish_rail_only,
            data=filtered,
            meta=self._build_meta(
                fetched_at,
                cache_state,
                self.settings.ttl_gtfs_r_seconds,
                len(filtered),
                source="nta_gtfs_realtime_v2",
                attribution=NTA_ATTRIBUTION,
            ),
        )
