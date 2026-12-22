"""Pure, hardened XML parsers for Irish Rail Realtime API responses."""

from __future__ import annotations

from datetime import datetime
import xml.etree.ElementTree as ET  # type hints only; parsing goes through defusedxml

from defusedxml.ElementTree import fromstring as _safe_fromstring
from typing import Optional

from .models import CurrentTrain, Departure, Station, TrainMovement

NS = {"ir": "http://api.irishrail.ie/realtime/"}


def _text(elem: ET.Element, tag: str) -> Optional[str]:
    child = elem.find(f"ir:{tag}", NS)
    if child is None:
        child = elem.find(tag)
    if child is None or child.text is None:
        return None
    val = child.text.strip()
    return val if val != "" else None


def _int(elem: ET.Element, tag: str) -> Optional[int]:
    raw = _text(elem, tag)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _float(elem: ET.Element, tag: str) -> Optional[float]:
    raw = _text(elem, tag)
    if raw is None:
        return None
    try:
        val = float(raw)
        # Irish Rail uses 0 / 0.0 for missing coordinates on some stations/trains
        return val
    except ValueError:
        return None


def _bool_flag(elem: ET.Element, tag: str) -> Optional[bool]:
    raw = _text(elem, tag)
    if raw is None:
        return None
    if raw == "1":
        return True
    if raw == "0":
        return False
    return None


def _normalize_date(raw: Optional[str]) -> str:
    """Convert Irish Rail '21 Dec 2026' to ISO '2026-12-21' when parseable."""
    if not raw:
        return ""
    for fmt in ("%d %b %Y", "%d %B %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return raw


def _clean_time(raw: Optional[str], *, suppress_zero: bool = False) -> Optional[str]:
    if raw is None:
        return None
    if suppress_zero and raw in ("00:00", "00:00:00"):
        return None
    return raw


def _find_all(root: ET.Element, tag: str) -> list[ET.Element]:
    found = root.findall(f"ir:{tag}", NS)
    if not found:
        found = root.findall(tag)
    return found


def parse_stations_xml(xml_text: str) -> list[Station]:
    root = _safe_fromstring(xml_text)
    stations: list[Station] = []
    seen_codes: set[str] = set()
    for node in _find_all(root, "objStation"):
        code = (_text(node, "StationCode") or "").upper()
        name = _text(node, "StationDesc") or ""
        station_id = _int(node, "StationId")
        if not code or station_id is None:
            continue
        if code in seen_codes:
            continue
        seen_codes.add(code)
        lat = _float(node, "StationLatitude")
        lon = _float(node, "StationLongitude")
        if lat == 0.0 and lon == 0.0:
            lat, lon = None, None
        stations.append(
            Station(
                code=code,
                id=station_id,
                name=name,
                alias=_text(node, "StationAlias"),
                latitude=lat,
                longitude=lon,
            )
        )
    stations.sort(key=lambda s: (s.name.lower(), s.code))
    return stations


def parse_station_data_xml(xml_text: str) -> list[Departure]:
    root = _safe_fromstring(xml_text)
    departures: list[Departure] = []
    for node in _find_all(root, "objStationData"):
        train_code = _text(node, "Traincode")
        station_code = (_text(node, "Stationcode") or "").upper()
        if not train_code or not station_code:
            continue
        loc_type = _text(node, "Locationtype")
        is_origin = loc_type == "O"
        is_dest = loc_type == "D"
        departures.append(
            Departure(
                train_code=train_code,
                train_date=_normalize_date(_text(node, "Traindate")),
                train_type=_text(node, "Traintype"),
                station_code=station_code,
                station_name=_text(node, "Stationfullname") or station_code,
                origin=_text(node, "Origin") or "",
                origin_time=_clean_time(_text(node, "Origintime")),
                destination=_text(node, "Destination") or "",
                destination_time=_clean_time(_text(node, "Destinationtime")),
                direction=_text(node, "Direction"),
                status=_text(node, "Status"),
                last_location=_text(node, "Lastlocation"),
                due_in_mins=_int(node, "Duein"),
                late_mins=_int(node, "Late"),
                scheduled_arrival=_clean_time(_text(node, "Scharrival"), suppress_zero=is_origin),
                scheduled_departure=_clean_time(_text(node, "Schdepart"), suppress_zero=is_dest),
                expected_arrival=_clean_time(_text(node, "Exparrival"), suppress_zero=is_origin),
                expected_departure=_clean_time(_text(node, "Expdepart"), suppress_zero=is_dest),
                location_type=loc_type,
                query_time=_text(node, "Querytime"),
            )
        )
    departures.sort(key=lambda d: (d.due_in_mins is None, d.due_in_mins or 0, d.train_code))
    return departures


def parse_current_trains_xml(xml_text: str) -> list[CurrentTrain]:
    root = _safe_fromstring(xml_text)
    trains: list[CurrentTrain] = []
    for node in _find_all(root, "objTrainPositions"):
        train_code = _text(node, "TrainCode")
        if not train_code:
            continue
        lat = _float(node, "TrainLatitude")
        lon = _float(node, "TrainLongitude")
        if lat == 0.0 and lon == 0.0:
            lat, lon = None, None
        raw_msg = _text(node, "PublicMessage")
        clean_msg = raw_msg.replace("\\n", "\n") if raw_msg else None
        trains.append(
            CurrentTrain(
                train_code=train_code,
                train_date=_normalize_date(_text(node, "TrainDate")),
                status=(_text(node, "TrainStatus") or "").upper(),
                latitude=lat,
                longitude=lon,
                direction=_text(node, "Direction"),
                public_message=clean_msg,
            )
        )
    trains.sort(key=lambda t: t.train_code)
    return trains


def parse_train_movements_xml(
    xml_text: str,
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], list[TrainMovement]]:
    """Returns (train_code, train_date, origin, destination, movements)."""
    root = _safe_fromstring(xml_text)
    movements: list[TrainMovement] = []
    train_code: Optional[str] = None
    train_date: Optional[str] = None
    origin: Optional[str] = None
    destination: Optional[str] = None

    for node in _find_all(root, "objTrainMovements"):
        if train_code is None:
            train_code = _text(node, "TrainCode")
            train_date = _normalize_date(_text(node, "TrainDate"))
            origin = _text(node, "TrainOrigin")
            destination = _text(node, "TrainDestination")
        order = _int(node, "LocationOrder")
        loc_code = (_text(node, "LocationCode") or "").upper()
        if order is None or not loc_code:
            continue
        loc_type = _text(node, "LocationType")
        is_origin = loc_type == "O"
        is_dest = loc_type == "D"
        raw_stop_type = _text(node, "StopType")
        stop_type = None if raw_stop_type in (None, "-") else raw_stop_type
        movements.append(
            TrainMovement(
                location_order=order,
                location_code=loc_code,
                location_name=_text(node, "LocationFullName"),
                location_type=loc_type,
                stop_type=stop_type,
                scheduled_arrival=_clean_time(_text(node, "ScheduledArrival"), suppress_zero=is_origin),
                scheduled_departure=_clean_time(_text(node, "ScheduledDeparture"), suppress_zero=is_dest),
                expected_arrival=_clean_time(_text(node, "ExpectedArrival"), suppress_zero=is_origin),
                expected_departure=_clean_time(_text(node, "ExpectedDeparture"), suppress_zero=is_dest),
                arrival=_clean_time(_text(node, "Arrival"), suppress_zero=True),
                departure=_clean_time(_text(node, "Departure"), suppress_zero=True),
                auto_arrival=_bool_flag(node, "AutoArrival"),
                auto_depart=_bool_flag(node, "AutoDepart"),
            )
        )

    movements.sort(key=lambda m: m.location_order)
    return train_code, train_date, origin, destination, movements
