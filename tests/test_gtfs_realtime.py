"""Offline tests for NTA GTFS-Realtime v2 client, endpoints, filtering, and graceful degradation."""

from pathlib import Path
import httpx
import pytest

from irish_rail_api.app import create_app
from irish_rail_api.cache import AsyncTTLCache
from irish_rail_api.config import Settings
from irish_rail_api.gtfs_realtime import (
    NtaGtfsRealtimeClient,
    parse_trip_updates_json,
    parse_vehicles_json,
)
from irish_rail_api.gtfs_static import NTA_ATTRIBUTION, GtfsStaticStore
from irish_rail_api.upstream import IrishRailClient
from tests.test_gtfs_static import _build_mini_gtfs_zip

FIXTURES = Path(__file__).parent / "fixtures"

SAMPLE_TRIP_UPDATES = {
    "header": {"gtfs_realtime_version": "2.0", "timestamp": 1797883000},
    "entity": [
        {
            "id": "ent-ir-1",
            "trip_update": {
                "trip": {
                    "trip_id": "T1",
                    "route_id": "BRAY-HOWTH-O",
                    "start_date": "20261221",
                    "start_time": "08:02:00",
                    "schedule_relationship": "SCHEDULED",
                },
                "vehicle": {"id": "V-IR-10"},
                "timestamp": 1797882990,
                "stop_time_update": [
                    {
                        "stop_sequence": 1,
                        "stop_id": "8220IR0007",
                        "arrival": {"delay": 120},
                        "departure": {"delay": 180},
                        "schedule_relationship": "SCHEDULED",
                    }
                ],
            },
        },
        {
            "id": "ent-bus-1",
            "trip_update": {
                "trip": {
                    "trip_id": "BUS_46A_99",
                    "route_id": "DUB-BUS-46A",
                    "start_date": "20261221",
                },
                "stop_time_update": [],
            },
        },
    ],
}

SAMPLE_VEHICLES = {
    "header": {"gtfsRealtimeVersion": "2.0", "timestamp": 1797883005},
    "entity": [
        {
            "id": "veh-ir-1",
            "vehicle": {
                "trip": {"tripId": "T1", "routeId": "BRAY-HOWTH-O"},
                "position": {"latitude": 53.3512, "longitude": -6.2497, "bearing": 45.0, "speed": 12.5},
                "vehicle": {"id": "V-IR-10"},
                "timestamp": 1797883000,
                "currentStatus": "IN_TRANSIT_TO",
                "stopId": "8220IR0007",
            },
        },
        {
            "id": "veh-bus-1",
            "vehicle": {
                "trip": {"tripId": "BUS_46A_99", "routeId": "DUB-BUS-46A"},
                "position": {"latitude": 53.34, "longitude": -6.26},
                "vehicle": {"id": "BUS-99"},
            },
        },
    ],
}


def test_parse_gtfs_r_json_snake_and_camel_case():
    ts, updates = parse_trip_updates_json(SAMPLE_TRIP_UPDATES)
    assert ts == 1797883000
    assert len(updates) == 2
    assert updates[0].trip_id == "T1"
    assert updates[0].stop_time_updates[0].departure_delay_seconds == 180

    vts, vehicles = parse_vehicles_json(SAMPLE_VEHICLES)
    assert vts == 1797883005
    assert len(vehicles) == 2
    assert vehicles[0].trip_id == "T1"
    assert vehicles[0].latitude == pytest.approx(53.3512)
    assert vehicles[0].current_status == "IN_TRANSIT_TO"


async def test_gtfs_r_graceful_degradation_when_key_unset(tmp_path: Path):
    stations_xml = (FIXTURES / "stations.xml").read_text(encoding="utf-8")

    def ir_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=stations_xml)

    settings = Settings(
        min_request_interval_seconds=0.0,
        nta_gtfs_r_api_key=None,
        gtfs_db_path=str(tmp_path / "gtfs.sqlite"),
    )
    ir_http = httpx.AsyncClient(transport=httpx.MockTransport(ir_handler))
    app = create_app(
        settings=settings,
        client=IrishRailClient(settings, http_client=ir_http),
        cache=AsyncTTLCache(),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Overall health remains OK; gtfs_realtime clearly shows disabled_no_api_key
        h = await client.get("/health")
        assert h.status_code == 200
        hb = h.json()
        assert hb["status"] == "ok"
        assert hb["gtfs_realtime"]["configured"] is False
        assert hb["gtfs_realtime"]["status"] == "disabled_no_api_key"

        # Primary Irish Rail XML endpoints continue working normally
        st = await client.get("/stations?q=Connolly")
        assert st.status_code == 200
        assert any(s["code"] == "CNLLY" for s in st.json()["data"])

        # GTFS-R endpoints return clean 503 with setup instructions
        tu = await client.get("/gtfs-r/trip-updates")
        assert tu.status_code == 503
        assert tu.json()["env_var"] == "NTA_GTFS_R_API_KEY"
        assert "developer.nationaltransport.ie" in tu.json()["setup_url"]

        vh = await client.get("/gtfs-r/vehicles")
        assert vh.status_code == 503

    await ir_http.aclose()


async def test_gtfs_r_configured_filtering_caching_and_retries(tmp_path: Path):
    db_path = tmp_path / "gtfs.sqlite"
    settings = Settings(
        min_request_interval_seconds=0.0,
        max_retries=2,
        backoff_base_seconds=0.01,
        backoff_max_seconds=0.02,
        gtfs_db_path=str(db_path),
        nta_gtfs_r_api_key="test-secret-key",
    )
    store = GtfsStaticStore(settings)
    store.load_from_zip_bytes(_build_mini_gtfs_zip())

    seen_headers: list[dict[str, str]] = []
    trip_attempts = 0

    def nta_handler(request: httpx.Request) -> httpx.Response:
        nonlocal trip_attempts
        seen_headers.append(dict(request.headers))
        assert request.headers.get("x-api-key") == "test-secret-key"
        assert request.url.params.get("format") == "json"
        if request.url.path.endswith("/TripUpdates"):
            trip_attempts += 1
            if trip_attempts == 1:
                return httpx.Response(503, text="Temporary blip")
            return httpx.Response(200, json=SAMPLE_TRIP_UPDATES)
        if request.url.path.endswith("/Vehicles"):
            return httpx.Response(200, json=SAMPLE_VEHICLES)
        return httpx.Response(404)

    nta_http = httpx.AsyncClient(transport=httpx.MockTransport(nta_handler))
    gtfs_r = NtaGtfsRealtimeClient(settings, http_client=nta_http)
    app = create_app(
        settings=settings,
        cache=AsyncTTLCache(),
        gtfs_static=store,
        gtfs_realtime=gtfs_r,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        h = await client.get("/health")
        assert h.json()["gtfs_realtime"]["configured"] is True
        assert h.json()["gtfs_realtime"]["status"] == "ok"

        # First TripUpdates call retries 503 -> 200, filters to Irish Rail only (T1)
        r1 = await client.get("/gtfs-r/trip-updates")
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["meta"]["source"] == "nta_gtfs_realtime_v2"
        assert b1["meta"]["attribution"] == NTA_ATTRIBUTION
        assert b1["meta"]["cache"] == "miss"
        assert [u["trip_id"] for u in b1["data"]] == ["T1"]
        assert trip_attempts == 2

        # Second call hits cache (no extra upstream attempt) and can show all operators
        r2 = await client.get("/gtfs-r/trip-updates?irish_rail_only=false")
        assert r2.status_code == 200
        assert r2.json()["meta"]["cache"] == "hit"
        assert len(r2.json()["data"]) == 2
        assert trip_attempts == 2

        # Vehicles endpoint filtered to Irish Rail
        rv = await client.get("/gtfs-r/vehicles")
        assert rv.status_code == 200
        vb = rv.json()
        assert [v["trip_id"] for v in vb["data"]] == ["T1"]
        assert vb["meta"]["attribution"] == NTA_ATTRIBUTION

    await nta_http.aclose()
