"""Tests for station deduplication, Fast/Slow alias resolution, and Near Me GPS UI."""

from __future__ import annotations

import httpx
import pytest

from irish_rail_api.app import create_app
from irish_rail_api.cache import AsyncTTLCache
from irish_rail_api.config import Settings
from irish_rail_api.upstream import IrishRailClient
from irish_rail_api.xml_parser import (
    STATION_CODE_ALIASES,
    canonical_station_code,
    deduplicate_stations,
    parse_stations_xml,
)

DUPLICATE_STATIONS_XML = """<?xml version="1.0" encoding="utf-8"?>
<ArrayOfObjStation xmlns="http://api.irishrail.ie/realtime/">
  <objStation>
    <StationDesc>Adamstown</StationDesc>
    <StationAlias />
    <StationLatitude>53.3353</StationLatitude>
    <StationLongitude>-6.45233</StationLongitude>
    <StationCode>ADAMF</StationCode>
    <StationId>975</StationId>
  </objStation>
  <objStation>
    <StationDesc>Adamstown</StationDesc>
    <StationAlias />
    <StationLatitude>53.3353</StationLatitude>
    <StationLongitude>-7</StationLongitude>
    <StationCode>ADAMS</StationCode>
    <StationId>1075</StationId>
  </objStation>
  <objStation>
    <StationDesc>Adamstown</StationDesc>
    <StationAlias />
    <StationLatitude>53.3353</StationLatitude>
    <StationLongitude>-6.45233</StationLongitude>
    <StationCode>ADMTN</StationCode>
    <StationId>75</StationId>
  </objStation>
  <objStation>
    <StationDesc>Park West and Cherry Orchard</StationDesc>
    <StationAlias>Park West (Cherry Orchard )</StationAlias>
    <StationLatitude>53.334</StationLatitude>
    <StationLongitude>-6.37868</StationLongitude>
    <StationCode>CHORC</StationCode>
    <StationId>76</StationId>
  </objStation>
  <objStation>
    <StationDesc>Park West and Cherry Orchard</StationDesc>
    <StationAlias>Park West (Cherry Orchard )</StationAlias>
    <StationLatitude>53.334</StationLatitude>
    <StationLongitude>-6.37868</StationLongitude>
    <StationCode>PWESF</StationCode>
    <StationId>976</StationId>
  </objStation>
  <objStation>
    <StationDesc>PARK WEST</StationDesc>
    <StationAlias>Park West (Cherry Orchard )</StationAlias>
    <StationLatitude>53.334</StationLatitude>
    <StationLongitude>-6.37868</StationLongitude>
    <StationCode>PWESS</StationCode>
    <StationId>1076</StationId>
  </objStation>
  <objStation>
    <StationDesc>Clondalkin</StationDesc>
    <StationAlias>Fonthill ( Clondalkin )</StationAlias>
    <StationLatitude>53.3334</StationLatitude>
    <StationLongitude>-6.40628</StationLongitude>
    <StationCode>CLDKN</StationCode>
    <StationId>77</StationId>
  </objStation>
  <objStation>
    <StationDesc>Clondalkin</StationDesc>
    <StationAlias>Fonthill ( Clondalkin )</StationAlias>
    <StationLatitude>53.3334</StationLatitude>
    <StationLongitude>-6.40628</StationLongitude>
    <StationCode>CLONF</StationCode>
    <StationId>977</StationId>
  </objStation>
  <objStation>
    <StationDesc>Clondalkin</StationDesc>
    <StationAlias>Fonthill ( Clondalkin )</StationAlias>
    <StationLatitude>53.3334</StationLatitude>
    <StationLongitude>-6.40628</StationLongitude>
    <StationCode>CLONS</StationCode>
    <StationId>1077</StationId>
  </objStation>
  <objStation>
    <StationDesc>Hazelhatch</StationDesc>
    <StationAlias>Celbridge (Hazelhatch )</StationAlias>
    <StationLatitude>53.3223</StationLatitude>
    <StationLongitude>-6.52356</StationLongitude>
    <StationCode>HZLCH</StationCode>
    <StationId>78</StationId>
  </objStation>
  <objStation>
    <StationDesc>Hazelhatch</StationDesc>
    <StationAlias>Celbridge (Hazelhatch )</StationAlias>
    <StationLatitude>53.3223</StationLatitude>
    <StationLongitude>-6.52356</StationLongitude>
    <StationCode>HAZEF</StationCode>
    <StationId>978</StationId>
  </objStation>
  <objStation>
    <StationDesc>Hazelhatch</StationDesc>
    <StationAlias>Celbridge (Hazelhatch )</StationAlias>
    <StationLatitude>53.3223</StationLatitude>
    <StationLongitude>-6.52356</StationLongitude>
    <StationCode>HAZES</StationCode>
    <StationId>1078</StationId>
  </objStation>
  <objStation>
    <StationDesc>Kishoge</StationDesc>
    <StationAlias />
    <StationLatitude>53.3345</StationLatitude>
    <StationLongitude>-6.43038</StationLongitude>
    <StationCode>KISHO</StationCode>
    <StationId>506</StationId>
  </objStation>
  <objStation>
    <StationDesc>Kishoge</StationDesc>
    <StationAlias />
    <StationLatitude>53.3345</StationLatitude>
    <StationLongitude>-6.43038</StationLongitude>
    <StationCode>KISHF</StationCode>
    <StationId>906</StationId>
  </objStation>
  <objStation>
    <StationDesc>Kishoge</StationDesc>
    <StationAlias />
    <StationLatitude>53.3345</StationLatitude>
    <StationLongitude>-6.43038</StationLongitude>
    <StationCode>KISHS</StationCode>
    <StationId>1006</StationId>
  </objStation>
</ArrayOfObjStation>
"""

EMPTY_DEPS_XML = '<ArrayOfObjStationData xmlns="http://api.irishrail.ie/realtime/" />'


def test_deduplicate_stations_removes_all_fast_slow_duplicates():
    raw = parse_stations_xml(DUPLICATE_STATIONS_XML)
    assert len(raw) == 15

    deduped = deduplicate_stations(raw)
    codes = [s.code for s in deduped]
    assert codes == ["ADMTN", "CLDKN", "HZLCH", "KISHO", "CHORC"]
    assert len(deduped) == 5
    for alias in STATION_CODE_ALIASES:
        assert alias not in codes


def test_canonical_station_code_mappings():
    assert canonical_station_code("adamf") == "ADMTN"
    assert canonical_station_code("ADAMS") == "ADMTN"
    assert canonical_station_code("PWESF") == "CHORC"
    assert canonical_station_code("PWESS") == "CHORC"
    assert canonical_station_code("CLONF") == "CLDKN"
    assert canonical_station_code("CLONS") == "CLDKN"
    assert canonical_station_code("HAZEF") == "HZLCH"
    assert canonical_station_code("HAZES") == "HZLCH"
    assert canonical_station_code("KISHF") == "KISHO"
    assert canonical_station_code("KISHS") == "KISHO"
    assert canonical_station_code("CNLLY") == "CNLLY"


@pytest.mark.asyncio
async def test_stations_endpoint_dedup_and_alias_resolution():
    requested_dep_codes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("getAllStationsXML"):
            return httpx.Response(200, text=DUPLICATE_STATIONS_XML)
        if request.url.path.endswith("getStationDataByCodeXML_WithNumMins"):
            requested_dep_codes.append(request.url.params.get("StationCode", ""))
            return httpx.Response(200, text=EMPTY_DEPS_XML)
        return httpx.Response(404)

    settings = Settings(min_request_interval_seconds=0.0, max_retries=0)
    upstream_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ir_client = IrishRailClient(settings, http_client=upstream_http)
    app = create_app(settings=settings, client=ir_client, cache=AsyncTTLCache())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Default /stations returns deduplicated canonical list (5 stations, no ADAMF/ADAMS/PWESS)
        r = await client.get("/stations")
        assert r.status_code == 200
        codes = [s["code"] for s in r.json()["data"]]
        assert codes == ["ADMTN", "CLDKN", "HZLCH", "KISHO", "CHORC"]

        # /stations?q=adam returns only ADMTN
        r_q = await client.get("/stations?q=adam")
        assert r_q.status_code == 200
        assert [s["code"] for s in r_q.json()["data"]] == ["ADMTN"]

        # /stations?include_all=true returns all 15 raw entries
        r_all = await client.get("/stations?include_all=true")
        assert r_all.status_code == 200
        assert len(r_all.json()["data"]) == 15

        # Backward-compatible alias resolution on /stations/{code} and /stations/{code}/departures
        r_alias = await client.get("/stations/ADAMF")
        assert r_alias.status_code == 200
        assert r_alias.json()["data"]["code"] == "ADMTN"
        assert r_alias.json()["data"]["id"] == 75

        r_pwess = await client.get("/stations/PWESS")
        assert r_pwess.status_code == 200
        assert r_pwess.json()["data"]["code"] == "CHORC"

        r_dep = await client.get("/stations/ADAMS/departures")
        assert r_dep.status_code == 200
        assert r_dep.json()["station"]["code"] == "ADMTN"
        assert requested_dep_codes == ["ADMTN"]

        # Root UI and static JS contain Near Me button + geolocation + Haversine logic
        r_root = await client.get("/")
        assert r_root.status_code == 200
        assert 'id="near-me-btn"' in r_root.text
        assert 'aria-label="Find nearest station"' in r_root.text
        assert "geolocation=(self)" in r_root.headers["permissions-policy"]
        assert "camera=()" in r_root.headers["permissions-policy"]
        assert "microphone=()" in r_root.headers["permissions-policy"]

        r_js = await client.get("/static/app.js")
        assert r_js.status_code == 200
        assert "navigator.geolocation.getCurrentPosition" in r_js.text
        assert "haversineKm" in r_js.text

    await upstream_http.aclose()
