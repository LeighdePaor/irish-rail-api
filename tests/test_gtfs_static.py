"""Offline tests for NTA GTFS Static SQLite loader, ETag/304 refresh, calendar logic, and schedule API."""

from datetime import date
import io
from pathlib import Path
import zipfile
import httpx
import pytest

from irish_rail_api.app import create_app
from irish_rail_api.cache import AsyncTTLCache
from irish_rail_api.config import Settings
from irish_rail_api.gtfs_static import (
    NTA_ATTRIBUTION,
    GtfsStaticStore,
    normalize_gtfs_time,
)
from irish_rail_api.models import Station
from irish_rail_api.upstream import IrishRailClient

FIXTURES = Path(__file__).parent / "fixtures"


def _build_mini_gtfs_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "feed_info.txt",
            "feed_publisher_name,feed_publisher_url,feed_lang,feed_start_date,feed_end_date,feed_version\n"
            "National Transport Authority,https://www.nationaltransport.ie/,en,20261220,20271220,TEST-V1\n",
        )
        zf.writestr(
            "agency.txt",
            "agency_id,agency_name,agency_url,agency_timezone\n"
            "IR,Iarnród Éireann / Irish Rail,https://www.irishrail.ie/,Europe/Dublin\n",
        )
        zf.writestr(
            "routes.txt",
            "route_id,agency_id,route_short_name,route_long_name,route_type\n"
            "BRAY-HOWTH-O,IR,DART,Bray - Howth - Outbound,2\n"
            "DUB-CORK-O,IR,InterCity,Dublin - Cork - Outbound,2\n",
        )
        zf.writestr(
            "stops.txt",
            "stop_id,stop_code,stop_name,stop_lat,stop_lon\n"
            "8220IR0007,999100,Connolly,53.351252,-6.249704\n"
            "8220IR0132,999001,Dublin Heuston,53.346404,-6.293487\n"
            "8240IR0017,999106,Howth,53.3891,-6.0740\n"
            "8370IR0126,999030,Cork (Kent),51.901363,-8.458343\n"
            "8240IR9999,,Pelletstown,53.3752,-6.3138\n",
        )
        # SVC_WK runs Mon-Fri 20261220..20270131; SVC_EXTRA only added via calendar_dates
        zf.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "SVC_WK,1,1,1,1,1,0,0,20261220,20270131\n"
            "SVC_SAT,0,0,0,0,0,1,0,20261220,20270131\n",
        )
        # 2026-12-25 (Fri): remove SVC_WK (exception_type=2), add SVC_HOL (exception_type=1)
        zf.writestr(
            "calendar_dates.txt",
            "service_id,date,exception_type\n"
            "SVC_WK,20261225,2\n"
            "SVC_HOL,20261225,1\n",
        )
        # T1 has explicit headsign; T2 has blank headsign (falls back to last_stop_name = Howth)
        # T3 is post-midnight (24:15:00); T4 runs only on SVC_HOL (2026-12-25)
        zf.writestr(
            "trips.txt",
            "route_id,service_id,trip_id,trip_headsign,trip_short_name,direction_id\n"
            "BRAY-HOWTH-O,SVC_WK,T1,Howth,E801,0\n"
            "BRAY-HOWTH-O,SVC_WK,T2,,E802,0\n"
            "BRAY-HOWTH-O,SVC_WK,T3,Howth,E899,0\n"
            "DUB-CORK-O,SVC_HOL,T4,Cork (Kent),A201,0\n",
        )
        zf.writestr(
            "stop_times.txt",
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type\n"
            "T1,08:00:00,08:02:00,8220IR0007,1,0,0\n"
            "T1,08:30:00,08:30:00,8240IR0017,2,0,0\n"
            "T2,09:15:00,09:16:00,8220IR0007,1,0,0\n"
            "T2,09:45:00,09:45:00,8240IR0017,2,0,0\n"
            "T3,24:14:00,24:15:00,8220IR0007,1,0,0\n"
            "T3,24:45:00,24:45:00,8240IR0017,2,0,0\n"
            "T4,10:00:00,10:00:00,8220IR0132,1,0,0\n"
            "T4,12:30:00,12:30:00,8370IR0126,2,0,0\n",
        )
    return buf.getvalue()


def test_normalize_gtfs_time_post_midnight():
    secs, disp, next_day = normalize_gtfs_time("08:05:00")
    assert (secs, disp, next_day) == (8 * 3600 + 300, "08:05", False)

    secs2, disp2, next_day2 = normalize_gtfs_time("24:15:00")
    assert (secs2, disp2, next_day2) == (24 * 3600 + 900, "00:15", True)


def test_gtfs_sqlite_load_calendar_exceptions_and_station_mapping(tmp_path: Path):
    db_path = tmp_path / "gtfs.sqlite"
    settings = Settings(gtfs_db_path=str(db_path))
    store = GtfsStaticStore(settings)
    assert not store.is_loaded()

    status = store.load_from_zip_bytes(
        _build_mini_gtfs_zip(),
        etag='"v1"',
        last_modified="Sun, 20 Dec 2026 23:15:50 GMT",
    )
    assert status.loaded is True
    assert status.stops_count == 5
    assert status.routes_count == 2
    assert status.trips_count == 4
    assert status.feed_start_date == "2026-12-20"
    assert status.feed_end_date == "2027-12-20"
    assert status.etag == '"v1"'

    # 1. Station mapping via 999{StationId:03d}
    cnlly = Station(code="CNLLY", id=100, name="Dublin Connolly", latitude=53.3513, longitude=-6.2497)
    assert store.resolve_stop_for_station(cnlly) == ("8220IR0007", "Connolly")

    # 2. Station mapping via normalised name (no stop_code in GTFS)
    peltn = Station(code="PELTN", id=1520, name="Pelletstown", latitude=53.3752, longitude=-6.3138)
    assert store.resolve_stop_for_station(peltn) == ("8240IR9999", "Pelletstown")

    # 3. Station mapping via coordinate fallback (different name, < 1.5km)
    nearby = Station(code="NEAR1", id=9999, name="Unknown Name", latitude=53.3465, longitude=-6.2935)
    assert store.resolve_stop_for_station(nearby) == ("8220IR0132", "Dublin Heuston")

    # 4. Weekday schedule (Tue 2026-12-22): SVC_WK active -> T1, T2, T3
    tue_sched = store.get_station_schedule(
        stop_id="8220IR0007", stop_name="Connolly", service_date=date(2026, 12, 22)
    )
    assert [s.trip_id for s in tue_sched] == ["T1", "T2", "T3"]
    # T2 had blank trip_headsign -> fell back to last_stop_name "Howth"
    assert tue_sched[1].headsign == "Howth"
    # T3 is post-midnight 24:15:00
    assert tue_sched[2].departure_time == "24:15:00"
    assert tue_sched[2].departure_time_display == "00:15"
    assert tue_sched[2].is_next_day is True

    # 5. Time window filter
    morning = store.get_station_schedule(
        stop_id="8220IR0007",
        stop_name="Connolly",
        service_date=date(2026, 12, 22),
        from_time="08:30",
        to_time="10:00",
    )
    assert [s.trip_id for s in morning] == ["T2"]

    # 6. Calendar exceptions on 2026-12-25: SVC_WK removed, SVC_HOL added
    xmas_cnlly = store.get_station_schedule(
        stop_id="8220IR0007", stop_name="Connolly", service_date=date(2026, 12, 25)
    )
    assert xmas_cnlly == []
    xmas_hston = store.get_station_schedule(
        stop_id="8220IR0132", stop_name="Dublin Heuston", service_date=date(2026, 12, 25)
    )
    assert [s.trip_id for s in xmas_hston] == ["T4"]


async def test_gtfs_polite_refresh_etag_304_and_skip_fresh(tmp_path: Path):
    db_path = tmp_path / "gtfs.sqlite"
    zip_bytes = _build_mini_gtfs_zip()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.headers))
        if request.headers.get("if-none-match") == '"etag-123"':
            return httpx.Response(304)
        return httpx.Response(
            200,
            content=zip_bytes,
            headers={"ETag": '"etag-123"', "Last-Modified": "Sun, 20 Dec 2026 23:15:50 GMT"},
        )

    settings = Settings(gtfs_db_path=str(db_path), gtfs_min_refresh_seconds=86400)
    store = GtfsStaticStore(settings)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r1 = await store.refresh_from_url(http_client=client)
        assert r1["action"] == "updated"
        assert len(calls) == 1

        # Second call without force skips network completely (within 24h)
        r2 = await store.refresh_from_url(http_client=client)
        assert r2["action"] == "skipped_fresh"
        assert len(calls) == 1

        # Forced call sends If-None-Match & If-Modified-Since and handles 304 without rebuild
        r3 = await store.refresh_from_url(force=True, http_client=client)
        assert r3["action"] == "not_modified_304"
        assert len(calls) == 2
        assert calls[1].get("if-none-match") == '"etag-123"'
        assert calls[1].get("if-modified-since") == "Sun, 20 Dec 2026 23:15:50 GMT"


async def test_schedule_endpoint_and_next_train_fallback(tmp_path: Path):
    db_path = tmp_path / "gtfs.sqlite"
    stations_xml = (FIXTURES / "stations.xml").read_text(encoding="utf-8")
    empty_deps_xml = '<ArrayOfObjStationData xmlns="http://api.irishrail.ie/realtime/" />'

    def ir_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("getAllStationsXML"):
            return httpx.Response(200, text=stations_xml)
        return httpx.Response(200, text=empty_deps_xml)

    settings = Settings(
        min_request_interval_seconds=0.0,
        max_retries=0,
        gtfs_db_path=str(db_path),
    )
    store = GtfsStaticStore(settings)

    upstream_http = httpx.AsyncClient(transport=httpx.MockTransport(ir_handler))
    ir_client = IrishRailClient(settings, http_client=upstream_http)
    app = create_app(
        settings=settings,
        client=ir_client,
        cache=AsyncTTLCache(),
        gtfs_static=store,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Before DB is loaded -> 503 with helpful hint
        r_unloaded = await client.get("/stations/CNLLY/schedule?date=2026-12-22")
        assert r_unloaded.status_code == 503

        # Load mini GTFS DB
        store.load_from_zip_bytes(_build_mini_gtfs_zip())

        # Schedule endpoint works with CC BY 4.0 attribution
        r_sched = await client.get(
            "/stations/CNLLY/schedule?date=2026-12-22&from_time=08:00&to_time=10:00&destination=Howth"
        )
        assert r_sched.status_code == 200
        body = r_sched.json()
        assert body["gtfs_stop_id"] == "8220IR0007"
        assert body["meta"]["source"] == "nta_gtfs_static"
        assert body["meta"]["attribution"] == NTA_ATTRIBUTION
        assert [d["trip_id"] for d in body["data"]] == ["T1", "T2"]

        # Bad time format -> 422
        r_bad = await client.get("/stations/CNLLY/schedule?date=2026-12-22&from_time=notatime")
        assert r_bad.status_code == 422

        # /next-train with future/non-today date routes straight to GTFS static (deterministic at any hour)
        r_future = await client.get("/next-train?from=CNLLY&to=Howth&date=2027-01-12&limit=2")
        assert r_future.status_code == 200
        fb = r_future.json()
        assert fb["meta"]["source"] == "nta_gtfs_static"
        assert fb["meta"]["attribution"] == NTA_ATTRIBUTION
        assert len(fb["scheduled_departures"]) == 2
        assert fb["date"] == "2027-01-12"

    await upstream_http.aclose()


def _build_journey_gtfs_zip() -> bytes:
    """Build a GTFS zip with intermediate stop (Clontarf Road), terminus (Howth), and a live-matching trip E943."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "feed_info.txt",
            "feed_publisher_name,feed_publisher_url,feed_lang,feed_start_date,feed_end_date,feed_version\n"
            "National Transport Authority,https://www.nationaltransport.ie/,en,20261201,20271231,TEST-J1\n",
        )
        zf.writestr(
            "agency.txt",
            "agency_id,agency_name,agency_url,agency_timezone\n"
            "IR,Iarnród Éireann / Irish Rail,https://www.irishrail.ie/,Europe/Dublin\n",
        )
        zf.writestr(
            "routes.txt",
            "route_id,agency_id,route_short_name,route_long_name,route_type\n"
            "DART-N,IR,DART,Bray - Howth,2\n"
            "IC-CORK,IR,InterCity,Dublin Heuston - Cork,2\n",
        )
        zf.writestr(
            "stops.txt",
            "stop_id,stop_code,stop_name,stop_lat,stop_lon\n"
            "8220IR0007,999100,Connolly,53.351252,-6.249704\n"
            "8220IR0008,999109,Clontarf Road,53.3629,-6.2275\n"
            "8240IR0017,999106,Howth,53.3891,-6.0740\n"
            "8220IR0132,999001,Dublin Heuston,53.346404,-6.293487\n"
            "8370IR0126,999030,Cork (Kent),51.901363,-8.458343\n",
        )
        zf.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "SVC_ALL,1,1,1,1,1,1,1,20261201,20271231\n",
        )
        zf.writestr(
            "calendar_dates.txt",
            "service_id,date,exception_type\n",
        )
        zf.writestr(
            "trips.txt",
            "route_id,service_id,trip_id,trip_headsign,trip_short_name,direction_id\n"
            "DART-N,SVC_ALL,TJ1,Howth,E801,0\n"
            "DART-N,SVC_ALL,TJ2,Howth,E943,0\n"
            "IC-CORK,SVC_ALL,TJ3,Cork (Kent),A201,0\n",
        )
        zf.writestr(
            "stop_times.txt",
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type\n"
            "TJ1,08:00:00,08:02:00,8220IR0007,1,0,0\n"
            "TJ1,08:07:00,08:08:00,8220IR0008,2,0,0\n"
            "TJ1,08:30:00,08:30:00,8240IR0017,3,0,0\n"
            "TJ2,20:02:00,20:03:00,8220IR0007,1,0,0\n"
            "TJ2,20:08:00,20:09:00,8220IR0008,2,0,0\n"
            "TJ2,20:30:00,20:30:00,8240IR0017,3,0,0\n"
            "TJ3,09:00:00,09:00:00,8220IR0132,1,0,0\n"
            "TJ3,11:35:00,11:35:00,8370IR0126,2,0,0\n",
        )
    return buf.getvalue()


async def test_journeys_endpoint_intermediate_stop_timebox_future_and_live_enrichment(
    tmp_path: Path,
):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    db_path = tmp_path / "gtfs_journeys.sqlite"
    settings = Settings(
        min_request_interval_seconds=0.0,
        max_retries=0,
        gtfs_db_path=str(db_path),
    )
    store = GtfsStaticStore(settings)
    store.load_from_zip_bytes(_build_journey_gtfs_zip())

    stations_xml = (FIXTURES / "stations.xml").read_text(encoding="utf-8")
    cnlly_xml = (FIXTURES / "station_data_cnlly.xml").read_text(encoding="utf-8")

    def ir_handler(request: httpx.Request) -> httpx.Response:
        if "getAllStationsXML" in request.url.path:
            return httpx.Response(200, text=stations_xml)
        if "getStationDataByCodeXML" in request.url.path:
            return httpx.Response(200, text=cnlly_xml)
        return httpx.Response(404)

    upstream_http = httpx.AsyncClient(transport=httpx.MockTransport(ir_handler))
    ir_client = IrishRailClient(settings, http_client=upstream_http)
    app = create_app(
        settings=settings,
        client=ir_client,
        cache=AsyncTTLCache(),
        gtfs_static=store,
    )

    today_iso = datetime.now(ZoneInfo("Europe/Dublin")).date().isoformat()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Intermediate stop match (Connolly -> Clontarf Road, where train terminates at Howth)
        r_mid = await client.get(
            "/journeys?from=CNLLY&to=CTARF&date=2026-12-23&from_time=07:30&to_time=09:00"
        )
        assert r_mid.status_code == 200
        b_mid = r_mid.json()
        assert b_mid["origin_station"]["code"] == "CNLLY"
        assert b_mid["destination_station"]["code"] == "CTARF"
        assert b_mid["realtime_enriched"] is False
        assert len(b_mid["data"]) == 1
        j = b_mid["data"][0]
        assert j["trip_id"] == "TJ1"
        assert j["departure_time_display"] == "08:02"
        assert j["arrival_time_display"] == "08:07"
        assert j["duration_mins"] == 5
        assert j["headsign"] == "Howth"
        assert j["realtime"] is False

        # 2. Reverse direction (Howth -> Connolly) should NOT match northbound trips
        r_rev = await client.get("/journeys?from=HOWTH&to=CNLLY&date=2026-12-23")
        assert r_rev.status_code == 200
        assert r_rev.json()["data"] == []

        # 3. Terminus match (Heuston -> Cork) on future date
        r_ic = await client.get(
            "/journeys?from=HSTON&to=CORK&date=2026-12-24&from_time=08:00&to_time=10:00"
        )
        assert r_ic.status_code == 200
        ic_items = r_ic.json()["data"]
        assert len(ic_items) == 1
        assert ic_items[0]["departure_time_display"] == "09:00"
        assert ic_items[0]["arrival_time_display"] == "11:35"
        assert ic_items[0]["duration_mins"] == 155
        assert ic_items[0]["route_short_name"] == "InterCity"

        # 4. Today realtime enrichment: TJ2 (E943) matches live XML fixture
        r_today = await client.get(
            f"/journeys?from=CNLLY&to=HOWTH&date={today_iso}&from_time=19:30&to_time=21:00"
        )
        assert r_today.status_code == 200
        b_today = r_today.json()
        assert b_today["realtime_enriched"] is True
        assert b_today["meta"]["source"] == "nta_gtfs_static+irish_rail_realtime_xml"
        assert len(b_today["data"]) == 1
        live_j = b_today["data"][0]
        assert live_j["trip_id"] == "TJ2"
        assert live_j["train_code"] == "E943"
        assert live_j["realtime"] is True
        assert live_j["due_in_mins"] == 12
        assert live_j["late_mins"] == 1
        assert live_j["expected_departure"] == "20:04"
        assert live_j["status"] == "En Route"
        assert live_j["last_location"] == "Departed Lansdowne Road"
        assert live_j["arrival_time_display"] == "20:30"
        assert live_j["duration_mins"] == 27

        # 5. Optional 'to' omitted returns all departures from Connolly in time window
        r_all = await client.get("/journeys?from=CNLLY&date=2026-12-23")
        assert r_all.status_code == 200
        b_all = r_all.json()
        assert b_all["destination_station"] is None
        assert [x["trip_id"] for x in b_all["data"]] == ["TJ1", "TJ2"]
        assert b_all["data"][0]["arrival_time"] is None
        assert b_all["data"][0]["duration_mins"] is None

        # 6. Unknown station -> 404
        r_404 = await client.get("/journeys?from=CNLLY&to=NOPE999&date=2026-12-23")
        assert r_404.status_code == 404

    await upstream_http.aclose()
