"""NTA GTFS Static SQLite loader, polite ETag/Last-Modified cache, and schedule queries.

Data source: National Transport Authority (TFI) GTFS_Irish_Rail.zip
Licence: Creative Commons Attribution 4.0 (CC BY 4.0) - National Transport Authority.
"""

from __future__ import annotations

import csv
from datetime import date, datetime, timezone
import io
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Optional
import zipfile
import httpx

from .config import Settings
from .models import GtfsStaticStatus, JourneyItem, ScheduledDeparture, Station

NTA_ATTRIBUTION = "National Transport Authority (CC BY 4.0)"

WEEKDAY_COLUMNS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


class GtfsStaticNotLoadedError(RuntimeError):
    """Raised when a GTFS static schedule is requested before the SQLite DB is loaded."""


def normalize_gtfs_time(raw: str) -> tuple[int, str, bool]:
    """Parse GTFS HH:MM:SS (supporting >=24:00:00) into (total_seconds, 'HH:MM', is_next_day)."""
    parts = raw.strip().split(":")
    if len(parts) < 2:
        raise ValueError(f"Invalid GTFS time: {raw!r}")
    hours = int(parts[0])
    minutes = int(parts[1])
    seconds = int(parts[2]) if len(parts) >= 3 else 0
    total_seconds = hours * 3600 + minutes * 60 + seconds
    is_next_day = hours >= 24
    display_hour = hours % 24
    return total_seconds, f"{display_hour:02d}:{minutes:02d}", is_next_day


def _check_zip_limits(zf: "zipfile.ZipFile", max_total_uncompressed: int, max_ratio: int = 200) -> None:
    """Zip-bomb guard: cap total declared uncompressed size and per-member compression ratio.
    zipfile itself refuses to read past a member's declared file_size (and checks CRC)."""
    total = 0
    for info in zf.infolist():
        total += info.file_size
        if total > max_total_uncompressed:
            raise ValueError("GTFS ZIP exceeds uncompressed size cap")
        if info.file_size > 1024 * 1024 and info.file_size > max_ratio * max(info.compress_size, 1):
            raise ValueError("GTFS ZIP member has suspicious compression ratio")


def parse_filter_time_seconds(hh_mm: str) -> int:
    """Parse HH:MM or HH:MM:SS filter time (allowing >=24:00 for post-midnight)."""
    parts = hh_mm.strip().split(":")
    if len(parts) < 2:
        raise ValueError(f"Time must be HH:MM (got {hh_mm!r})")
    if len(parts) > 3 or not all(p.isdigit() and 1 <= len(p) <= 2 for p in parts):
        raise ValueError(f"Time must be HH:MM or HH:MM:SS (got {hh_mm[:16]!r})")
    hours = int(parts[0])
    minutes = int(parts[1])
    seconds = int(parts[2]) if len(parts) >= 3 else 0
    if hours > 47 or hours < 0 or minutes < 0 or minutes >= 60 or seconds < 0 or seconds >= 60:
        raise ValueError(f"Invalid time value: {hh_mm!r}")
    return hours * 3600 + minutes * 60 + seconds


def _normalize_station_name(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"\([^)]*\)", " ", s)  # strip (Kent), (Ceannt), (Daly), (Bagenalstown)
    s = re.sub(r"^dublin\s+", "", s)   # Dublin Connolly -> connolly
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


class GtfsStaticStore:
    """Manages an indexed SQLite copy of NTA GTFS_Irish_Rail.zip."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self.db_path = Path(settings.gtfs_db_path)
        self._ids_cache_mtime: Optional[float] = None
        self._cached_trip_ids: set[str] = set()
        self._cached_route_ids: set[str] = set()

    def is_loaded(self) -> bool:
        return self.db_path.exists() and self.db_path.stat().st_size > 0

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def get_status(self) -> GtfsStaticStatus:
        if not self.is_loaded():
            return GtfsStaticStatus(loaded=False)
        with self._connect() as conn:
            meta = dict(conn.execute("SELECT key, value FROM feed_meta").fetchall())
            stops_count = conn.execute("SELECT COUNT(*) FROM stops").fetchone()[0]
            routes_count = conn.execute("SELECT COUNT(*) FROM routes").fetchone()[0]
            trips_count = conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0]
        return GtfsStaticStatus(
            loaded=True,
            etag=meta.get("etag"),
            last_modified=meta.get("last_modified"),
            fetched_at=meta.get("fetched_at"),
            feed_start_date=meta.get("feed_start_date"),
            feed_end_date=meta.get("feed_end_date"),
            stops_count=stops_count,
            routes_count=routes_count,
            trips_count=trips_count,
        )

    def get_irish_rail_ids(self) -> tuple[set[str], set[str]]:
        """Return (trip_ids, route_ids) from the loaded GTFS static DB for GTFS-R filtering."""
        if not self.is_loaded():
            return set(), set()
        mtime = self.db_path.stat().st_mtime
        if self._ids_cache_mtime == mtime:
            return self._cached_trip_ids, self._cached_route_ids
        with self._connect() as conn:
            trip_ids = {r[0] for r in conn.execute("SELECT trip_id FROM trips")}
            route_ids = {r[0] for r in conn.execute("SELECT route_id FROM routes")}
        self._cached_trip_ids = trip_ids
        self._cached_route_ids = route_ids
        self._ids_cache_mtime = mtime
        return trip_ids, route_ids

    def load_from_zip_path(
        self,
        zip_path: Path | str,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        fetched_at: Optional[datetime] = None,
    ) -> GtfsStaticStatus:
        return self.load_from_zip_bytes(
            Path(zip_path).read_bytes(),
            etag=etag,
            last_modified=last_modified,
            fetched_at=fetched_at,
        )

    def load_from_zip_bytes(
        self,
        zip_bytes: bytes,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        fetched_at: Optional[datetime] = None,
    ) -> GtfsStaticStatus:
        """Parse GTFS zip into a temporary SQLite DB and atomically swap into place."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.db_path.with_suffix(self.db_path.suffix + ".tmp")
        if tmp_path.exists():
            tmp_path.unlink()

        now_utc = (fetched_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

        try:
            conn = sqlite3.connect(str(tmp_path))
            try:
                conn.execute("PRAGMA journal_mode = OFF")
                conn.execute("PRAGMA synchronous = OFF")
                self._create_schema(conn)

                if len(zip_bytes) > self._settings.max_gtfs_zip_bytes:
                    raise ValueError("GTFS ZIP exceeds compressed size cap")
                with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                    _check_zip_limits(zf, self._settings.max_gtfs_uncompressed_bytes)
                    names = set(zf.namelist())

                    def read_csv(filename: str):
                        if filename not in names:
                            return []
                        with zf.open(filename) as raw:
                            return list(csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig")))

                    # agency.txt
                    agencies = read_csv("agency.txt")
                    conn.executemany(
                        "INSERT INTO agency (agency_id, agency_name, agency_url, agency_timezone) VALUES (?, ?, ?, ?)",
                        [
                            (
                                (r.get("agency_id") or "").strip(),
                                (r.get("agency_name") or "").strip(),
                                (r.get("agency_url") or "").strip(),
                                (r.get("agency_timezone") or "").strip(),
                            )
                            for r in agencies
                        ],
                    )

                    # routes.txt
                    routes = read_csv("routes.txt")
                    conn.executemany(
                        "INSERT INTO routes (route_id, agency_id, route_short_name, route_long_name, route_type) VALUES (?, ?, ?, ?, ?)",
                        [
                            (
                                (r.get("route_id") or "").strip(),
                                (r.get("agency_id") or "").strip(),
                                (r.get("route_short_name") or "").strip() or None,
                                (r.get("route_long_name") or "").strip() or None,
                                int(r["route_type"]) if (r.get("route_type") or "").strip().isdigit() else None,
                            )
                            for r in routes
                        ],
                    )

                    # stops.txt
                    stops = read_csv("stops.txt")
                    stop_name_by_id: dict[str, str] = {}
                    stop_rows = []
                    for r in stops:
                        sid = (r.get("stop_id") or "").strip()
                        sname = (r.get("stop_name") or "").strip()
                        scode = (r.get("stop_code") or "").strip() or None
                        lat = float(r["stop_lat"]) if (r.get("stop_lat") or "").strip() else None
                        lon = float(r["stop_lon"]) if (r.get("stop_lon") or "").strip() else None
                        stop_name_by_id[sid] = sname
                        stop_rows.append((sid, scode, sname, _normalize_station_name(sname), lat, lon))
                    conn.executemany(
                        "INSERT INTO stops (stop_id, stop_code, stop_name, norm_name, stop_lat, stop_lon) VALUES (?, ?, ?, ?, ?, ?)",
                        stop_rows,
                    )

                    # calendar.txt
                    calendars = read_csv("calendar.txt")
                    conn.executemany(
                        """INSERT INTO calendar
                           (service_id, monday, tuesday, wednesday, thursday, friday, saturday, sunday, start_date, end_date)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        [
                            (
                                (r.get("service_id") or "").strip(),
                                int(r.get("monday") or 0),
                                int(r.get("tuesday") or 0),
                                int(r.get("wednesday") or 0),
                                int(r.get("thursday") or 0),
                                int(r.get("friday") or 0),
                                int(r.get("saturday") or 0),
                                int(r.get("sunday") or 0),
                                (r.get("start_date") or "").strip(),
                                (r.get("end_date") or "").strip(),
                            )
                            for r in calendars
                        ],
                    )

                    # calendar_dates.txt
                    cal_dates = read_csv("calendar_dates.txt")
                    conn.executemany(
                        "INSERT INTO calendar_dates (service_id, date, exception_type) VALUES (?, ?, ?)",
                        [
                            (
                                (r.get("service_id") or "").strip(),
                                (r.get("date") or "").strip(),
                                int(r.get("exception_type") or 0),
                            )
                            for r in cal_dates
                        ],
                    )

                    # stop_times.txt (streamed to avoid double memory, also track last stop per trip)
                    last_stop_seq: dict[str, tuple[int, str]] = {}
                    if "stop_times.txt" in names:
                        with zf.open("stop_times.txt") as raw:
                            reader = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"))
                            batch = []
                            for r in reader:
                                tid = (r.get("trip_id") or "").strip()
                                sid = (r.get("stop_id") or "").strip()
                                seq = int(r.get("stop_sequence") or 0)
                                arr = (r.get("arrival_time") or "").strip()
                                dep = (r.get("departure_time") or "").strip()
                                dep_secs, _, _ = normalize_gtfs_time(dep or arr)
                                pickup = int(r["pickup_type"]) if (r.get("pickup_type") or "").strip().isdigit() else None
                                dropoff = int(r["drop_off_type"]) if (r.get("drop_off_type") or "").strip().isdigit() else None
                                batch.append((tid, arr, dep, dep_secs, sid, seq, pickup, dropoff))

                                prev = last_stop_seq.get(tid)
                                if prev is None or seq > prev[0]:
                                    last_stop_seq[tid] = (seq, sid)

                                if len(batch) >= 5000:
                                    conn.executemany(
                                        """INSERT INTO stop_times
                                           (trip_id, arrival_time, departure_time, departure_secs, stop_id, stop_sequence, pickup_type, drop_off_type)
                                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                        batch,
                                    )
                                    batch.clear()
                            if batch:
                                conn.executemany(
                                    """INSERT INTO stop_times
                                       (trip_id, arrival_time, departure_time, departure_secs, stop_id, stop_sequence, pickup_type, drop_off_type)
                                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                    batch,
                                )

                    # trips.txt (with precomputed last_stop_name fallback for blank headsigns)
                    trips = read_csv("trips.txt")
                    trip_rows = []
                    for r in trips:
                        tid = (r.get("trip_id") or "").strip()
                        last_sid = last_stop_seq.get(tid, (0, ""))[1]
                        last_name = stop_name_by_id.get(last_sid)
                        headsign = (r.get("trip_headsign") or "").strip() or None
                        trip_rows.append(
                            (
                                tid,
                                (r.get("route_id") or "").strip(),
                                (r.get("service_id") or "").strip(),
                                headsign,
                                (r.get("trip_short_name") or "").strip() or None,
                                int(r["direction_id"]) if (r.get("direction_id") or "").strip().isdigit() else None,
                                last_name,
                            )
                        )
                    conn.executemany(
                        """INSERT INTO trips
                           (trip_id, route_id, service_id, trip_headsign, trip_short_name, direction_id, last_stop_name)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        trip_rows,
                    )

                    # feed_info.txt (optional) + metadata
                    meta_items: dict[str, str] = {"fetched_at": now_iso}
                    if etag:
                        meta_items["etag"] = etag
                    if last_modified:
                        meta_items["last_modified"] = last_modified
                    feed_info = read_csv("feed_info.txt")
                    if feed_info:
                        fi = feed_info[0]
                        if fi.get("feed_start_date"):
                            meta_items["feed_start_date"] = self._fmt_yyyymmdd(fi["feed_start_date"])
                        if fi.get("feed_end_date"):
                            meta_items["feed_end_date"] = self._fmt_yyyymmdd(fi["feed_end_date"])
                        if fi.get("feed_version"):
                            meta_items["feed_version"] = fi["feed_version"].strip()
                    else:
                        # Derive date range from calendar if feed_info.txt absent
                        row = conn.execute(
                            "SELECT MIN(start_date), MAX(end_date) FROM calendar"
                        ).fetchone()
                        if row and row[0] and row[1]:
                            meta_items["feed_start_date"] = self._fmt_yyyymmdd(row[0])
                            meta_items["feed_end_date"] = self._fmt_yyyymmdd(row[1])

                    conn.executemany(
                        "INSERT INTO feed_meta (key, value) VALUES (?, ?)",
                        list(meta_items.items()),
                    )

                self._create_indexes(conn)
                conn.commit()
            finally:
                conn.close()

            os.replace(tmp_path, self.db_path)
            self._ids_cache_mtime = None  # invalidate in-memory ID cache
            return self.get_status()
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise

    @staticmethod
    def _fmt_yyyymmdd(val: str) -> str:
        s = val.strip()
        if len(s) == 8 and s.isdigit():
            return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
        return s

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE feed_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE agency (
                agency_id TEXT PRIMARY KEY,
                agency_name TEXT,
                agency_url TEXT,
                agency_timezone TEXT
            );
            CREATE TABLE routes (
                route_id TEXT PRIMARY KEY,
                agency_id TEXT,
                route_short_name TEXT,
                route_long_name TEXT,
                route_type INTEGER
            );
            CREATE TABLE stops (
                stop_id TEXT PRIMARY KEY,
                stop_code TEXT,
                stop_name TEXT NOT NULL,
                norm_name TEXT NOT NULL,
                stop_lat REAL,
                stop_lon REAL
            );
            CREATE TABLE calendar (
                service_id TEXT PRIMARY KEY,
                monday INTEGER,
                tuesday INTEGER,
                wednesday INTEGER,
                thursday INTEGER,
                friday INTEGER,
                saturday INTEGER,
                sunday INTEGER,
                start_date TEXT,
                end_date TEXT
            );
            CREATE TABLE calendar_dates (
                service_id TEXT NOT NULL,
                date TEXT NOT NULL,
                exception_type INTEGER NOT NULL
            );
            CREATE TABLE trips (
                trip_id TEXT PRIMARY KEY,
                route_id TEXT NOT NULL,
                service_id TEXT NOT NULL,
                trip_headsign TEXT,
                trip_short_name TEXT,
                direction_id INTEGER,
                last_stop_name TEXT
            );
            CREATE TABLE stop_times (
                trip_id TEXT NOT NULL,
                arrival_time TEXT NOT NULL,
                departure_time TEXT NOT NULL,
                departure_secs INTEGER NOT NULL,
                stop_id TEXT NOT NULL,
                stop_sequence INTEGER NOT NULL,
                pickup_type INTEGER,
                drop_off_type INTEGER
            );
            """
        )

    @staticmethod
    def _create_indexes(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE INDEX idx_stops_code ON stops(stop_code);
            CREATE INDEX idx_stops_norm_name ON stops(norm_name);
            CREATE INDEX idx_cal_dates_date ON calendar_dates(date);
            CREATE INDEX idx_trips_service ON trips(service_id);
            CREATE INDEX idx_trips_route ON trips(route_id);
            CREATE INDEX idx_stop_times_stop_dep ON stop_times(stop_id, departure_secs);
            CREATE INDEX idx_stop_times_trip_seq ON stop_times(trip_id, stop_sequence);
            """
        )

    async def refresh_from_url(
        self,
        *,
        force: bool = False,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> dict[str, object]:
        """Politely refresh GTFS static zip respecting min refresh interval, ETag, and Last-Modified."""
        status = self.get_status()
        if status.loaded and status.fetched_at and not force:
            try:
                last_dt = datetime.fromisoformat(status.fetched_at.replace("Z", "+00:00"))
                age = (datetime.now(timezone.utc) - last_dt).total_seconds()
                if age < self._settings.gtfs_min_refresh_seconds:
                    return {
                        "action": "skipped_fresh",
                        "age_seconds": round(age, 1),
                        "min_refresh_seconds": self._settings.gtfs_min_refresh_seconds,
                        "status": status.model_dump(),
                    }
            except ValueError:
                pass

        headers = {"User-Agent": self._settings.user_agent}
        if status.loaded and status.etag:
            headers["If-None-Match"] = status.etag
        if status.loaded and status.last_modified:
            headers["If-Modified-Since"] = status.last_modified

        owns = http_client is None
        client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(60.0), follow_redirects=True
        )
        try:
            resp = await client.get(self._settings.gtfs_static_url, headers=headers)
        finally:
            if owns:
                await client.aclose()

        if resp.status_code == 304:
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO feed_meta (key, value) VALUES ('fetched_at', ?)",
                    (now_iso,),
                )
                conn.commit()
            return {
                "action": "not_modified_304",
                "status": self.get_status().model_dump(),
            }

        resp.raise_for_status()
        cap = self._settings.max_gtfs_zip_bytes
        declared = resp.headers.get("content-length")
        if (declared and declared.isdigit() and int(declared) > cap) or len(resp.content) > cap:
            raise ValueError("GTFS ZIP download exceeds size cap")
        new_status = self.load_from_zip_bytes(
            resp.content,
            etag=resp.headers.get("etag"),
            last_modified=resp.headers.get("last-modified"),
        )
        return {
            "action": "updated",
            "bytes": len(resp.content),
            "status": new_status.model_dump(),
        }

    def resolve_stop_for_station(self, station: Station) -> Optional[tuple[str, str]]:
        """Map an Irish Rail XML Station to a GTFS (stop_id, stop_name).

        Strategy:
          1. Exact NTA stop_code == f"999{station.id:03d}" (matches 148/152 Irish Rail stops directly).
          2. Exact normalised name match (e.g. "Dublin Connolly" -> "connolly", "Cork" -> "cork").
          3. Normalised alias match or substring match.
          4. Nearest GTFS stop within 1.5 km using lat/lon.
        """
        if not self.is_loaded():
            raise GtfsStaticNotLoadedError(
                "GTFS static schedule data is not loaded yet."
            )

        with self._connect() as conn:
            # 1. Exact stop_code match
            expected_code = f"999{station.id:03d}"
            row = conn.execute(
                "SELECT stop_id, stop_name FROM stops WHERE stop_code = ?",
                (expected_code,),
            ).fetchone()
            if row:
                return row["stop_id"], row["stop_name"]

            # 2. Exact normalised name or alias match
            candidates = [_normalize_station_name(station.name)]
            if station.alias:
                candidates.append(_normalize_station_name(station.alias))
            for cand in candidates:
                if not cand:
                    continue
                row = conn.execute(
                    "SELECT stop_id, stop_name FROM stops WHERE norm_name = ?",
                    (cand,),
                ).fetchone()
                if row:
                    return row["stop_id"], row["stop_name"]

            # 3. Substring match on normalised name
            all_stops = conn.execute(
                "SELECT stop_id, stop_name, norm_name, stop_lat, stop_lon FROM stops"
            ).fetchall()
            for cand in candidates:
                if not cand:
                    continue
                for s in all_stops:
                    if cand in s["norm_name"] or s["norm_name"] in cand:
                        return s["stop_id"], s["stop_name"]

            # 4. Nearest coordinate within 1.5 km
            if station.latitude is not None and station.longitude is not None:
                best = None
                best_dist = 1.5
                for s in all_stops:
                    if s["stop_lat"] is None or s["stop_lon"] is None:
                        continue
                    dist = _haversine_km(
                        station.latitude, station.longitude, s["stop_lat"], s["stop_lon"]
                    )
                    if dist < best_dist:
                        best_dist = dist
                        best = (s["stop_id"], s["stop_name"])
                if best:
                    return best
        return None

    def active_service_ids(self, service_date: date) -> set[str]:
        """Compute active GTFS service_ids for a date using calendar.txt + calendar_dates.txt."""
        if not self.is_loaded():
            raise GtfsStaticNotLoadedError(
                "GTFS static schedule data is not loaded yet."
            )
        yyyymmdd = service_date.strftime("%Y%m%d")
        weekday_col = WEEKDAY_COLUMNS[service_date.weekday()]

        with self._connect() as conn:
            active = {
                r[0]
                for r in conn.execute(
                    f"SELECT service_id FROM calendar WHERE {weekday_col} = 1 AND start_date <= ? AND end_date >= ?",
                    (yyyymmdd, yyyymmdd),
                )
            }
            for service_id, exc_type in conn.execute(
                "SELECT service_id, exception_type FROM calendar_dates WHERE date = ?",
                (yyyymmdd,),
            ):
                if exc_type == 1:
                    active.add(service_id)
                elif exc_type == 2:
                    active.discard(service_id)
        return active

    def get_station_schedule(
        self,
        *,
        stop_id: str,
        stop_name: str,
        service_date: date,
        from_time: Optional[str] = None,
        to_time: Optional[str] = None,
        destination: Optional[str] = None,
        limit: int = 50,
    ) -> list[ScheduledDeparture]:
        active = self.active_service_ids(service_date)
        if not active:
            return []

        from_secs = parse_filter_time_seconds(from_time) if from_time else None
        to_secs = parse_filter_time_seconds(to_time) if to_time else None
        dest_needle = destination.strip().lower() if destination else None

        placeholders = ",".join("?" for _ in active)
        sql = f"""
            SELECT
                st.trip_id,
                st.arrival_time,
                st.departure_time,
                st.departure_secs,
                st.stop_sequence,
                st.pickup_type,
                st.drop_off_type,
                t.route_id,
                t.service_id,
                t.trip_headsign,
                t.trip_short_name,
                t.last_stop_name,
                r.route_short_name,
                r.route_long_name
            FROM stop_times st
            JOIN trips t ON t.trip_id = st.trip_id
            JOIN routes r ON r.route_id = t.route_id
            WHERE st.stop_id = ?
              AND t.service_id IN ({placeholders})
        """
        params: list[object] = [stop_id, *sorted(active)]
        if from_secs is not None:
            sql += " AND st.departure_secs >= ?"
            params.append(from_secs)
        if to_secs is not None:
            sql += " AND st.departure_secs <= ?"
            params.append(to_secs)
        sql += " ORDER BY st.departure_secs ASC, st.trip_id ASC"

        iso_date = service_date.isoformat()
        results: list[ScheduledDeparture] = []
        with self._connect() as conn:
            for row in conn.execute(sql, params):
                headsign = row["trip_headsign"] or row["last_stop_name"]
                if dest_needle:
                    haystack = " ".join(
                        filter(
                            None,
                            [headsign, row["last_stop_name"]],
                        )
                    ).lower()
                    if dest_needle not in haystack:
                        continue
                _, arr_disp, _ = normalize_gtfs_time(row["arrival_time"])
                _, dep_disp, is_next_day = normalize_gtfs_time(row["departure_time"])
                results.append(
                    ScheduledDeparture(
                        trip_id=row["trip_id"],
                        train_code=row["trip_short_name"],
                        route_id=row["route_id"],
                        route_short_name=row["route_short_name"],
                        route_long_name=row["route_long_name"],
                        service_id=row["service_id"],
                        service_date=iso_date,
                        stop_id=stop_id,
                        stop_name=stop_name,
                        stop_sequence=row["stop_sequence"],
                        headsign=headsign,
                        arrival_time=row["arrival_time"],
                        departure_time=row["departure_time"],
                        arrival_time_display=arr_disp,
                        departure_time_display=dep_disp,
                        is_next_day=is_next_day,
                        pickup_type=row["pickup_type"],
                        drop_off_type=row["drop_off_type"],
                    )
                )
                if len(results) >= limit:
                    break
        return results

    def get_journeys(
        self,
        *,
        origin_stop_id: str,
        origin_stop_name: str,
        dest_stop_id: Optional[str] = None,
        dest_stop_name: Optional[str] = None,
        service_date: date,
        from_time: Optional[str] = None,
        to_time: Optional[str] = None,
        limit: int = 50,
    ) -> list[JourneyItem]:
        """Query direct scheduled journeys from origin_stop_id (optionally to dest_stop_id)."""
        active = self.active_service_ids(service_date)
        if not active:
            return []

        from_secs = parse_filter_time_seconds(from_time) if from_time else None
        to_secs = parse_filter_time_seconds(to_time) if to_time else None
        placeholders = ",".join("?" for _ in active)

        if dest_stop_id is not None:
            sql = f"""
                SELECT
                    st_orig.trip_id,
                    st_orig.departure_time AS orig_departure_time,
                    st_orig.departure_secs AS orig_departure_secs,
                    st_dest.arrival_time AS dest_arrival_time,
                    st_dest.departure_time AS dest_departure_time,
                    t.trip_headsign,
                    t.trip_short_name,
                    t.last_stop_name,
                    r.route_short_name,
                    r.route_long_name
                FROM stop_times st_orig
                JOIN stop_times st_dest
                  ON st_dest.trip_id = st_orig.trip_id
                 AND st_dest.stop_id = ?
                 AND st_orig.stop_sequence < st_dest.stop_sequence
                JOIN trips t ON t.trip_id = st_orig.trip_id
                JOIN routes r ON r.route_id = t.route_id
                WHERE st_orig.stop_id = ?
                  AND t.service_id IN ({placeholders})
                  AND (st_orig.pickup_type IS NULL OR st_orig.pickup_type != 1)
                  AND (st_dest.drop_off_type IS NULL OR st_dest.drop_off_type != 1)
            """
            params: list[object] = [dest_stop_id, origin_stop_id, *sorted(active)]
        else:
            sql = f"""
                SELECT
                    st_orig.trip_id,
                    st_orig.departure_time AS orig_departure_time,
                    st_orig.departure_secs AS orig_departure_secs,
                    NULL AS dest_arrival_time,
                    NULL AS dest_departure_time,
                    t.trip_headsign,
                    t.trip_short_name,
                    t.last_stop_name,
                    r.route_short_name,
                    r.route_long_name
                FROM stop_times st_orig
                JOIN trips t ON t.trip_id = st_orig.trip_id
                JOIN routes r ON r.route_id = t.route_id
                WHERE st_orig.stop_id = ?
                  AND t.service_id IN ({placeholders})
                  AND (st_orig.pickup_type IS NULL OR st_orig.pickup_type != 1)
            """
            params = [origin_stop_id, *sorted(active)]

        if from_secs is not None:
            sql += " AND st_orig.departure_secs >= ?"
            params.append(from_secs)
        if to_secs is not None:
            sql += " AND st_orig.departure_secs <= ?"
            params.append(to_secs)
        sql += " ORDER BY st_orig.departure_secs ASC, st_orig.trip_id ASC LIMIT ?"
        params.append(limit)

        results: list[JourneyItem] = []
        with self._connect() as conn:
            for row in conn.execute(sql, params):
                headsign = row["trip_headsign"] or row["last_stop_name"]
                dep_raw = row["orig_departure_time"]
                dep_secs, dep_disp, is_next_day = normalize_gtfs_time(dep_raw)

                arr_raw: Optional[str] = None
                arr_disp: Optional[str] = None
                duration_mins: Optional[int] = None
                if dest_stop_id is not None:
                    arr_raw = row["dest_arrival_time"] or row["dest_departure_time"]
                    if arr_raw:
                        arr_secs, arr_disp, _ = normalize_gtfs_time(arr_raw)
                        duration_mins = max(0, round((arr_secs - dep_secs) / 60))

                route_name = row["route_long_name"] or row["route_short_name"]
                results.append(
                    JourneyItem(
                        trip_id=row["trip_id"],
                        train_code=row["trip_short_name"],
                        route_short_name=row["route_short_name"],
                        route_name=route_name,
                        headsign=headsign,
                        origin_stop_name=origin_stop_name,
                        destination_stop_name=dest_stop_name if dest_stop_id is not None else headsign,
                        departure_time=dep_raw,
                        departure_time_display=dep_disp,
                        arrival_time=arr_raw,
                        arrival_time_display=arr_disp,
                        duration_mins=duration_mins,
                        is_next_day=is_next_day,
                        realtime=False,
                    )
                )
        return results
