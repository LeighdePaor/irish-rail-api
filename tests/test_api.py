"""End-to-end offline API tests using FastAPI ASGITransport and real XML fixtures."""

from pathlib import Path
import httpx
import pytest

from irish_rail_api.app import create_app
from irish_rail_api.cache import AsyncTTLCache
from irish_rail_api.config import Settings
from irish_rail_api.upstream import IrishRailClient

FIXTURES = Path(__file__).parent / "fixtures"


def _make_mock_transport(fail_departures: bool = False):
    stations_xml = (FIXTURES / "stations.xml").read_text(encoding="utf-8")
    cnlly_xml = (FIXTURES / "station_data_cnlly.xml").read_text(encoding="utf-8")
    trains_xml = (FIXTURES / "current_trains.xml").read_text(encoding="utf-8")
    movements_xml = (FIXTURES / "train_movements.xml").read_text(encoding="utf-8")
    empty_moves_xml = '<ArrayOfObjTrainMovements xmlns="http://api.irishrail.ie/realtime/" />'

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("getAllStationsXML") or path.endswith("getAllStationsXML_WithStationType"):
            return httpx.Response(200, text=stations_xml)
        if path.endswith("getStationDataByCodeXML_WithNumMins"):
            if fail_departures:
                return httpx.Response(503, text="Upstream down")
            return httpx.Response(200, text=cnlly_xml)
        if path.endswith("getCurrentTrainsXML") or path.endswith("getCurrentTrainsXML_WithTrainType"):
            return httpx.Response(200, text=trains_xml)
        if path.endswith("getTrainMovementsXML"):
            if request.url.params.get("TrainId") == "NOPE":
                return httpx.Response(200, text=empty_moves_xml)
            return httpx.Response(200, text=movements_xml)
        return httpx.Response(404, text="Not found")

    return httpx.MockTransport(handler)


@pytest.fixture
async def api_client(tmp_path: Path):
    settings = Settings(
        min_request_interval_seconds=0.0,
        max_retries=0,
        gtfs_db_path=str(tmp_path / "missing_gtfs.sqlite"),
        nta_gtfs_r_api_key=None,
    )
    upstream_http = httpx.AsyncClient(transport=_make_mock_transport())
    ir_client = IrishRailClient(settings, http_client=upstream_http)
    cache = AsyncTTLCache(max_stale_seconds=300)
    app = create_app(settings=settings, client=ir_client, cache=cache)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    await upstream_http.aclose()


async def test_health_endpoint(api_client: httpx.AsyncClient):
    r = await api_client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["version"] == "0.2.0"
    assert body["upstream"]["state"] == "closed"
    assert body["gtfs_static"]["loaded"] is False
    assert body["gtfs_realtime"]["status"] == "disabled_no_api_key"


async def test_stations_list_search_and_single(api_client: httpx.AsyncClient):
    r = await api_client.get("/stations?q=Heuston")
    assert r.status_code == 200
    body = r.json()
    assert body["meta"]["cache"] == "miss"
    assert any(s["code"] == "HSTON" for s in body["data"])

    r2 = await api_client.get("/stations/cnlly")
    assert r2.status_code == 200
    assert r2.json()["data"]["code"] == "CNLLY"
    assert r2.json()["meta"]["cache"] == "hit"

    r3 = await api_client.get("/stations/ZZZZZ")
    assert r3.status_code == 404


async def test_station_departures_filters_and_validation(api_client: httpx.AsyncClient):
    r1 = await api_client.get("/stations/cnlly/departures?mins=60")
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["station"]["code"] == "CNLLY"
    assert b1["mins"] == 60
    assert b1["meta"]["cache"] == "miss"
    assert b1["meta"]["count"] == len(b1["data"]) > 0

    r2 = await api_client.get("/stations/CNLLY/departures?mins=60")
    assert r2.status_code == 200
    assert r2.json()["meta"]["cache"] == "hit"

    r3 = await api_client.get("/stations/CNLLY/departures?mins=60&train_type=DART")
    assert r3.status_code == 200
    for dep in r3.json()["data"]:
        assert "dart" in (dep["train_type"] or "").lower()

    r4 = await api_client.get("/stations/CNLLY/departures?mins=2")
    assert r4.status_code == 422
    r5 = await api_client.get("/stations/CNLLY/departures?mins=120")
    assert r5.status_code == 422

    r6 = await api_client.get("/stations/NOPE9/departures")
    assert r6.status_code == 404


async def test_trains_and_movements(api_client: httpx.AsyncClient):
    r = await api_client.get("/trains?status=R")
    assert r.status_code == 200
    body = r.json()
    assert body["meta"]["count"] == len(body["data"])
    for t in body["data"]:
        assert t["status"] == "R"

    r_bad = await api_client.get("/trains?status=X")
    assert r_bad.status_code == 422

    r_mv = await api_client.get("/trains/E943?date=2026-12-21")
    assert r_mv.status_code == 200
    mv = r_mv.json()
    assert mv["train_code"] == "E943"
    assert mv["meta"]["count"] == len(mv["data"]) > 0

    r_none = await api_client.get("/trains/NOPE?date=2026-12-21")
    assert r_none.status_code == 404


async def test_next_train_endpoint(api_client: httpx.AsyncClient):
    r = await api_client.get("/next-train?from=Connolly&limit=2")
    assert r.status_code == 200
    body = r.json()
    assert body["origin_station"]["code"] == "CNLLY"
    assert body["next_train"] is not None
    assert len(body["departures"]) <= 2

    dest = body["next_train"]["destination"]
    r2 = await api_client.get(f"/next-train?from=CNLLY&to={dest}")
    assert r2.status_code == 200
    assert r2.json()["next_train"] is not None
    for d in r2.json()["departures"]:
        assert dest.lower() in d["destination"].lower()

    r3 = await api_client.get("/next-train?from=NonExistentStationXYZ")
    assert r3.status_code == 404


async def test_root_serves_mobile_web_ui_and_hidden_from_openapi(api_client: httpx.AsyncClient):
    r = await api_client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "Irish Rail Times" in r.text
    assert 'name="viewport"' in r.text
    assert "/static/app.js" in r.text

    h = await api_client.head("/")
    assert h.status_code == 200
    assert "text/html" in h.headers["content-type"]

    css = await api_client.get("/static/styles.css")
    assert css.status_code == 200
    js = await api_client.get("/static/app.js")
    assert js.status_code == 200

    spec = (await api_client.get("/openapi.json")).json()
    assert "/" not in spec["paths"]
    assert "/journeys" in spec["paths"]


async def test_journeys_realtime_fallback_and_validation(api_client: httpx.AsyncClient):
    # GTFS static is unloaded in api_client -> falls back to live XML for today
    r = await api_client.get("/journeys?from=CNLLY&to=HOWTH&from_time=19:50&to_time=21:00")
    assert r.status_code == 200
    body = r.json()
    assert body["origin_station"]["code"] == "CNLLY"
    assert body["destination_station"]["code"] == "HOWTH"
    assert body["realtime_enriched"] is True
    assert len(body["data"]) > 0
    assert all(item["realtime"] is True for item in body["data"])
    assert any(item["train_code"] == "E943" for item in body["data"])

    # Unknown station -> 404
    r_404 = await api_client.get("/journeys?from=ZZZZZ")
    assert r_404.status_code == 404

    # Same origin & destination -> 422
    r_same = await api_client.get("/journeys?from=CNLLY&to=CNLLY")
    assert r_same.status_code == 422

    # Invalid time format -> 422
    r_bad_time = await api_client.get("/journeys?from=CNLLY&from_time=99:99")
    assert r_bad_time.status_code == 422

    # Future date without GTFS static -> 503
    r_future = await api_client.get("/journeys?from=CNLLY&date=2099-01-01")
    assert r_future.status_code == 503
