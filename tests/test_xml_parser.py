"""Offline unit tests for Irish Rail XML parsers using real fixtures and edge cases."""

from pathlib import Path
from irish_rail_api.xml_parser import (
    parse_current_trains_xml,
    parse_station_data_xml,
    parse_stations_xml,
    parse_train_movements_xml,
)

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_stations_fixture():
    xml_text = (FIXTURES / "stations.xml").read_text(encoding="utf-8")
    stations = parse_stations_xml(xml_text)
    assert len(stations) > 100
    by_code = {s.code: s for s in stations}
    assert "CNLLY" in by_code
    assert "HSTON" in by_code
    assert "Dublin Connolly" in by_code["CNLLY"].name
    assert by_code["CNLLY"].latitude is not None
    # Sorted alphabetically by name
    names = [s.name.lower() for s in stations]
    assert names == sorted(names)


def test_parse_station_data_fixture():
    xml_text = (FIXTURES / "station_data_cnlly.xml").read_text(encoding="utf-8")
    departures = parse_station_data_xml(xml_text)
    assert len(departures) > 0
    first = departures[0]
    assert first.station_code == "CNLLY"
    # Trailing spaces stripped (real XML had <Traincode>E943 </Traincode>)
    assert first.train_code == first.train_code.strip()
    assert len(first.train_date) == 10 and first.train_date.count("-") == 2
    # Sorted by due_in_mins ascending
    dues = [d.due_in_mins for d in departures if d.due_in_mins is not None]
    assert dues == sorted(dues)


def test_parse_current_trains_fixture():
    xml_text = (FIXTURES / "current_trains.xml").read_text(encoding="utf-8")
    trains = parse_current_trains_xml(xml_text)
    assert len(trains) > 0
    for t in trains:
        assert t.status in ("R", "N", "T")
        if t.public_message:
            # Literal backslash-n normalized to real newlines
            assert "\\n" not in t.public_message


def test_parse_train_movements_fixture():
    xml_text = (FIXTURES / "train_movements.xml").read_text(encoding="utf-8")
    code, tdate, origin, dest, movements = parse_train_movements_xml(xml_text)
    assert code is not None and code == code.strip()
    assert tdate is not None and len(tdate) == 10
    assert origin and dest
    assert len(movements) > 2
    orders = [m.location_order for m in movements]
    assert orders == sorted(orders)
    # Origin stop has 00:00:00 arrival normalized to None
    first = movements[0]
    assert first.location_type == "O"
    assert first.scheduled_arrival is None
    assert first.expected_arrival is None
    # Destination stop has 00:00:00 departure normalized to None
    last = movements[-1]
    assert last.location_type == "D"
    assert last.scheduled_departure is None
    assert last.expected_departure is None


def test_station_data_midnight_and_zero_time_edge_cases():
    xml_text = """<?xml version="1.0" encoding="utf-8"?>
    <ArrayOfObjStationData xmlns="http://api.irishrail.ie/realtime/">
      <objStationData>
        <Traincode> E101  </Traincode>
        <Stationfullname>Dublin Connolly</Stationfullname>
        <Stationcode>cnlly</Stationcode>
        <Querytime>23:55:00</Querytime>
        <Traindate>21 Dec 2026</Traindate>
        <Origin>Dublin Connolly</Origin>
        <Destination>Bray</Destination>
        <Origintime>00:00</Origintime>
        <Destinationtime>00:45</Destinationtime>
        <Status>No Information</Status>
        <Lastlocation />
        <Duein>5</Duein>
        <Late>0</Late>
        <Exparrival>00:00</Exparrival>
        <Expdepart>00:00</Expdepart>
        <Scharrival>00:00</Scharrival>
        <Schdepart>00:00</Schdepart>
        <Direction>Southbound</Direction>
        <Traintype>DART</Traintype>
        <Locationtype>O</Locationtype>
      </objStationData>
      <objStationData>
        <Traincode>E102</Traincode>
        <Stationfullname>Dublin Connolly</Stationfullname>
        <Stationcode>CNLLY</Stationcode>
        <Querytime>23:55:00</Querytime>
        <Traindate>21 Dec 2026</Traindate>
        <Origin>Howth</Origin>
        <Destination>Bray</Destination>
        <Origintime>23:30</Origintime>
        <Destinationtime>00:45</Destinationtime>
        <Status>En Route</Status>
        <Lastlocation>Departed Clontarf Road</Lastlocation>
        <Duein>5</Duein>
        <Late>0</Late>
        <Exparrival>00:00</Exparrival>
        <Expdepart>00:01</Expdepart>
        <Scharrival>00:00</Scharrival>
        <Schdepart>00:01</Schdepart>
        <Direction>Southbound</Direction>
        <Traintype>DART</Traintype>
        <Locationtype>S</Locationtype>
      </objStationData>
      <objStationData>
        <Traincode>E103</Traincode>
        <Stationfullname>Dublin Connolly</Stationfullname>
        <Stationcode>CNLLY</Stationcode>
        <Querytime>23:55:00</Querytime>
        <Traindate>21 Dec 2026</Traindate>
        <Origin>Bray</Origin>
        <Destination>Dublin Connolly</Destination>
        <Origintime>23:10</Origintime>
        <Destinationtime>23:59</Destinationtime>
        <Status>En Route</Status>
        <Lastlocation>Arrived Tara Street</Lastlocation>
        <Duein>4</Duein>
        <Late>0</Late>
        <Exparrival>23:59</Exparrival>
        <Expdepart>00:00</Expdepart>
        <Scharrival>23:59</Scharrival>
        <Schdepart>00:00</Schdepart>
        <Direction>Northbound</Direction>
        <Traintype>DART</Traintype>
        <Locationtype>D</Locationtype>
      </objStationData>
    </ArrayOfObjStationData>
    """
    deps = parse_station_data_xml(xml_text)
    by_code = {d.train_code: d for d in deps}

    # Origin: arrival 00:00 suppressed to None, departure 00:00 kept
    assert by_code["E101"].station_code == "CNLLY"
    assert by_code["E101"].scheduled_arrival is None
    assert by_code["E101"].expected_arrival is None
    assert by_code["E101"].scheduled_departure == "00:00"
    assert by_code["E101"].last_location is None

    # Intermediate stop: genuine midnight 00:00 arrival preserved!
    assert by_code["E102"].scheduled_arrival == "00:00"
    assert by_code["E102"].expected_arrival == "00:00"

    # Destination: departure 00:00 suppressed to None, arrival kept
    assert by_code["E103"].scheduled_departure is None
    assert by_code["E103"].expected_departure is None
    assert by_code["E103"].expected_arrival == "23:59"


def test_empty_xml_lists():
    empty_stations = '<ArrayOfObjStation xmlns="http://api.irishrail.ie/realtime/" />'
    empty_deps = '<ArrayOfObjStationData xmlns="http://api.irishrail.ie/realtime/" />'
    empty_trains = '<ArrayOfObjTrainPositions xmlns="http://api.irishrail.ie/realtime/" />'
    empty_moves = '<ArrayOfObjTrainMovements xmlns="http://api.irishrail.ie/realtime/" />'

    assert parse_stations_xml(empty_stations) == []
    assert parse_station_data_xml(empty_deps) == []
    assert parse_current_trains_xml(empty_trains) == []
    assert parse_train_movements_xml(empty_moves) == (None, None, None, None, [])
