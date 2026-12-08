"""
SHWASA - GPS & Hourly PM2.5 Integration Service (`exposure_service.py`)

Connects GPS records from `location_records` with hourly station PM2.5 readings
from `environmental_readings` using `stations` coordinates in `shwasa.db`.

Key rules:
1. Convert UTC GPS timestamps (ISO-8601) to IST (UTC+05:30) and floor to the
   hour (`YYYY-MM-DD HH:00:00`) to align with `environmental_readings.timestamp`.
2. Rank monitoring stations by great-circle Haversine distance (`haversine_km`).
3. Prefer an exact hourly non-null PM2.5 match at the nearest station.
4. Allow a bounded, explicit fallback window (`DEFAULT_MAX_FALLBACK_HOURS = 3`):
   - `exact_hour`: Nearest station at the exact target IST hour.
   - `nearest_station_recent_hour`: Nearest station's most recent non-null reading
     within `[target_hour - max_fallback_hours, target_hour]`.
   - `nearby_station_exact_hour`: Next-closest active station at the exact hour
     (when `allow_nearby_station_fallback=True`).
   - `nearby_station_recent_hour`: Next-closest active station within
     `[target_hour - max_fallback_hours, target_hour]`
     (when `allow_nearby_station_fallback=True`).
5. Never silently use readings older than `max_fallback_hours`; return
   `status="no_recent_reading"` with `reading=None` instead.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from database import get_connection
except ModuleNotFoundError:
    # pyrefly: ignore[missing-import]
    from Database import get_connection

from location_services import haversine_km

IST = timezone(timedelta(hours=5, minutes=30))
IST_HOUR_FMT = "%Y-%m-%d %H:00:00"
IST_FULL_FMT = "%Y-%m-%d %H:%M:%S"
DEFAULT_MAX_FALLBACK_HOURS = 3

__all__ = [
    "IST",
    "DEFAULT_MAX_FALLBACK_HOURS",
    "is_valid_coordinate",
    "parse_utc_to_ist",
    "floor_ist_hour",
    "get_gps_records",
    "get_valid_stations",
    "rank_stations_by_distance",
    "match_gps_record_to_pm25",
    "integrate_gps_and_pm25",
]


def is_valid_coordinate(latitude: Any, longitude: Any) -> bool:
    """Return True if latitude/longitude are finite numbers in valid WGS84 bounds."""
    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError):
        return False

    return (
        math.isfinite(lat)
        and math.isfinite(lon)
        and -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
    )


def parse_utc_to_ist(timestamp_str: Any) -> datetime:
    """
    Parse a UTC ISO-8601 timestamp string and convert it to IST (UTC+05:30).

    Naive timestamps (without timezone offset) are interpreted as UTC.
    Raises ValueError if the input is empty or not a valid ISO-8601 timestamp.
    """
    if timestamp_str is None or not str(timestamp_str).strip():
        raise ValueError("Empty timestamp")

    raw = str(timestamp_str).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"

    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def floor_ist_hour(dt_ist: datetime) -> datetime:
    """Floor an IST datetime to the start of its hour (minute=0, second=0)."""
    if dt_ist.tzinfo is None:
        dt_ist = dt_ist.replace(tzinfo=IST)
    else:
        dt_ist = dt_ist.astimezone(IST)
    return dt_ist.replace(minute=0, second=0, microsecond=0)


def get_gps_records(
    conn=None,
    start_time_utc: str | None = None,
    end_time_utc: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """
    Retrieve GPS records from `location_records` ordered chronologically.

    Does not create or mutate any database tables.
    """
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()

    try:
        clauses: list[str] = []
        params: list[Any] = []
        if start_time_utc is not None:
            clauses.append("timestamp >= ?")
            params.append(start_time_utc)
        if end_time_utc is not None:
            clauses.append("timestamp <= ?")
            params.append(end_time_utc)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = ""
        if limit is not None:
            if int(limit) <= 0:
                return []
            limit_sql = "LIMIT ?"
            params.append(int(limit))

        rows = conn.execute(
            f"""
            SELECT id, timestamp, latitude, longitude
            FROM location_records
            {where_sql}
            ORDER BY timestamp ASC, id ASC
            {limit_sql}
            """,
            params,
        ).fetchall()

        return [
            {
                "id": row["id"],
                "timestamp": row["timestamp"],
                "latitude": row["latitude"],
                "longitude": row["longitude"],
            }
            for row in rows
        ]
    finally:
        if owns_conn:
            conn.close()


def get_valid_stations(conn) -> list[dict[str, Any]]:
    """Load all stations from `stations` that have valid WGS84 coordinates."""
    rows = conn.execute(
        """
        SELECT station_id, station_name, latitude, longitude, provider, cpcb_site_code
        FROM stations
        WHERE latitude IS NOT NULL AND longitude IS NOT NULL
        ORDER BY station_id ASC
        """
    ).fetchall()

    valid: list[dict[str, Any]] = []
    for row in rows:
        if is_valid_coordinate(row["latitude"], row["longitude"]):
            valid.append(
                {
                    "station_id": row["station_id"],
                    "station_name": row["station_name"],
                    "latitude": float(row["latitude"]),
                    "longitude": float(row["longitude"]),
                    "provider": row["provider"],
                    "cpcb_site_code": row["cpcb_site_code"],
                }
            )
    return valid


def rank_stations_by_distance(
    latitude: float,
    longitude: float,
    stations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return stations sorted ascending by Haversine distance (km) from (latitude, longitude)."""
    ranked: list[dict[str, Any]] = []
    for st in stations:
        dist_km = haversine_km(latitude, longitude, st["latitude"], st["longitude"])
        ranked.append(
            {
                **st,
                "distance_km": round(dist_km, 3),
            }
        )
    ranked.sort(key=lambda item: (item["distance_km"], item["station_id"]))
    return ranked


def _query_station_reading(
    conn,
    station_id: str,
    target_hour_ist: datetime,
    min_hour_ist: datetime | None,
) -> dict[str, Any] | None:
    """
    Query the newest non-null PM2.5 reading for `station_id` at or before
    `target_hour_ist`, bounded below by `min_hour_ist` (inclusive).
    """
    target_str = target_hour_ist.strftime(IST_HOUR_FMT)
    if min_hour_ist is None:
        row = conn.execute(
            """
            SELECT timestamp, pm25, temperature, humidity, wind_speed, wind_direction
            FROM environmental_readings
            WHERE station_id = ?
              AND pm25 IS NOT NULL
              AND timestamp = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (station_id, target_str),
        ).fetchone()
    else:
        min_str = min_hour_ist.strftime(IST_HOUR_FMT)
        row = conn.execute(
            """
            SELECT timestamp, pm25, temperature, humidity, wind_speed, wind_direction
            FROM environmental_readings
            WHERE station_id = ?
              AND pm25 IS NOT NULL
              AND timestamp >= ?
              AND timestamp <= ?
            ORDER BY timestamp DESC, id DESC
            LIMIT 1
            """,
            (station_id, min_str, target_str),
        ).fetchone()

    if row is None:
        return None

    try:
        pm25_val = float(row["pm25"])
    except (TypeError, ValueError):
        return None

    if not math.isfinite(pm25_val):
        return None

    reading_dt = datetime.strptime(row["timestamp"], IST_FULL_FMT).replace(tzinfo=IST)
    age_hours = round((target_hour_ist - reading_dt).total_seconds() / 3600.0, 2)

    return {
        "pm25": pm25_val,
        "reading_timestamp_ist": row["timestamp"],
        "reading_age_hours": age_hours,
        "temperature": row["temperature"],
        "humidity": row["humidity"],
        "wind_speed": row["wind_speed"],
        "wind_direction": row["wind_direction"],
    }


def _build_unmatched_result(
    gps_record: dict[str, Any],
    status: str,
    error: str,
    max_fallback_hours: int,
    gps_ist_info: dict[str, str | None] | None = None,
    closest_station: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a consistent structured response for unmatched/invalid GPS records."""
    lat_raw = gps_record.get("latitude")
    lon_raw = gps_record.get("longitude")
    lat_val = float(lat_raw) if is_valid_coordinate(lat_raw, 0.0) else None
    lon_val = float(lon_raw) if is_valid_coordinate(0.0, lon_raw) else None

    ist_info = gps_ist_info or {
        "timestamp_ist": None,
        "ist_hour": None,
    }

    return {
        "gps_id": gps_record.get("id"),
        "status": status,
        "gps": {
            "latitude": lat_val,
            "longitude": lon_val,
            "timestamp_utc": gps_record.get("timestamp"),
            "timestamp_ist": ist_info["timestamp_ist"],
            "ist_hour": ist_info["ist_hour"],
        },
        "station": (
            {
                "station_id": closest_station["station_id"],
                "station_name": closest_station["station_name"],
                "cpcb_site_code": closest_station["cpcb_site_code"],
                "distance_km": closest_station["distance_km"],
            }
            if closest_station
            else None
        ),
        "reading": None,
        "match_meta": {
            "match_type": "none",
            "fallback_used": False,
            "fallback_reason": None,
            "max_fallback_hours": max_fallback_hours,
            "closest_station_id": closest_station["station_id"] if closest_station else None,
            "closest_station_name": closest_station["station_name"] if closest_station else None,
            "closest_station_distance_km": closest_station["distance_km"] if closest_station else None,
        },
        "error": error,
    }


def match_gps_record_to_pm25(
    gps_record: dict[str, Any],
    conn=None,
    stations: list[dict[str, Any]] | None = None,
    max_fallback_hours: int = DEFAULT_MAX_FALLBACK_HOURS,
    allow_nearby_station_fallback: bool = True,
) -> dict[str, Any]:
    """
    Match a single GPS record dict (`id`, `timestamp`, `latitude`, `longitude`)
    to its nearest monitoring station and hourly PM2.5 reading.

    Fallback order (bounded by `max_fallback_hours`):
      1. `exact_hour`: Nearest station at exact IST hour.
      2. `nearest_station_recent_hour`: Nearest station within `max_fallback_hours`
         prior to the target IST hour.
      3. `nearby_station_exact_hour`: Next-closest station at exact IST hour
         (if `allow_nearby_station_fallback=True`).
      4. `nearby_station_recent_hour`: Next-closest station within `max_fallback_hours`
         prior to the target IST hour (if `allow_nearby_station_fallback=True`).
    """
    if max_fallback_hours < 0:
        raise ValueError("max_fallback_hours must be >= 0")

    if not is_valid_coordinate(gps_record.get("latitude"), gps_record.get("longitude")):
        return _build_unmatched_result(
            gps_record,
            status="invalid_coordinates",
            error="GPS record has missing or out-of-range latitude/longitude.",
            max_fallback_hours=max_fallback_hours,
        )

    try:
        dt_ist = parse_utc_to_ist(gps_record.get("timestamp"))
    except ValueError as exc:
        return _build_unmatched_result(
            gps_record,
            status="invalid_timestamp",
            error=f"Invalid GPS timestamp: {exc}",
            max_fallback_hours=max_fallback_hours,
        )

    target_hour_ist = floor_ist_hour(dt_ist)
    ist_info = {
        "timestamp_ist": dt_ist.strftime(IST_FULL_FMT),
        "ist_hour": target_hour_ist.strftime(IST_HOUR_FMT),
    }

    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()

    try:
        station_list = stations if stations is not None else get_valid_stations(conn)
        if not station_list:
            return _build_unmatched_result(
                gps_record,
                status="no_stations",
                error="No monitoring stations with valid coordinates found.",
                max_fallback_hours=max_fallback_hours,
                gps_ist_info=ist_info,
            )

        lat = float(gps_record["latitude"])
        lon = float(gps_record["longitude"])
        ranked_stations = rank_stations_by_distance(lat, lon, station_list)
        closest = ranked_stations[0]
        min_hour_ist = target_hour_ist - timedelta(hours=max_fallback_hours)

        matched_station = None
        matched_reading = None
        match_type = "none"
        fallback_reason = None

        # 1. Exact hourly match at nearest station
        exact_nearest = _query_station_reading(
            conn, closest["station_id"], target_hour_ist, min_hour_ist=None
        )
        if exact_nearest is not None:
            matched_station = closest
            matched_reading = exact_nearest
            match_type = "exact_hour"

        # 2. Bounded recent-hour fallback at nearest station
        elif max_fallback_hours > 0:
            recent_nearest = _query_station_reading(
                conn, closest["station_id"], target_hour_ist, min_hour_ist=min_hour_ist
            )
            if recent_nearest is not None:
                matched_station = closest
                matched_reading = recent_nearest
                match_type = "nearest_station_recent_hour"
                fallback_reason = (
                    f"Exact hour missing at {closest['station_id']}; "
                    f"used reading {recent_nearest['reading_age_hours']}h earlier."
                )

        # 3 & 4. Next-closest station fallback (exact hour first, then bounded recent)
        if matched_reading is None and allow_nearby_station_fallback:
            for candidate in ranked_stations[1:]:
                exact_nearby = _query_station_reading(
                    conn, candidate["station_id"], target_hour_ist, min_hour_ist=None
                )
                if exact_nearby is not None:
                    matched_station = candidate
                    matched_reading = exact_nearby
                    match_type = "nearby_station_exact_hour"
                    fallback_reason = (
                        f"No recent reading at closest station {closest['station_id']}; "
                        f"used exact-hour reading from {candidate['station_id']} "
                        f"({candidate['distance_km']} km away)."
                    )
                    break

            if matched_reading is None and max_fallback_hours > 0:
                for candidate in ranked_stations[1:]:
                    recent_nearby = _query_station_reading(
                        conn, candidate["station_id"], target_hour_ist, min_hour_ist=min_hour_ist
                    )
                    if recent_nearby is not None:
                        matched_station = candidate
                        matched_reading = recent_nearby
                        match_type = "nearby_station_recent_hour"
                        fallback_reason = (
                            f"No recent reading at closest station {closest['station_id']}; "
                            f"used {recent_nearby['reading_age_hours']}h-old reading from "
                            f"{candidate['station_id']} ({candidate['distance_km']} km away)."
                        )
                        break

        if matched_reading is None or matched_station is None:
            return _build_unmatched_result(
                gps_record,
                status="no_recent_reading",
                error=(
                    f"No non-null PM2.5 reading found within {max_fallback_hours}h "
                    f"of {ist_info['ist_hour']} IST."
                ),
                max_fallback_hours=max_fallback_hours,
                gps_ist_info=ist_info,
                closest_station=closest,
            )

        fallback_used = match_type != "exact_hour"
        return {
            "gps_id": gps_record.get("id"),
            "status": "matched_fallback" if fallback_used else "matched",
            "gps": {
                "latitude": lat,
                "longitude": lon,
                "timestamp_utc": gps_record.get("timestamp"),
                "timestamp_ist": ist_info["timestamp_ist"],
                "ist_hour": ist_info["ist_hour"],
            },
            "station": {
                "station_id": matched_station["station_id"],
                "station_name": matched_station["station_name"],
                "cpcb_site_code": matched_station["cpcb_site_code"],
                "distance_km": matched_station["distance_km"],
            },
            "reading": matched_reading,
            "match_meta": {
                "match_type": match_type,
                "fallback_used": fallback_used,
                "fallback_reason": fallback_reason,
                "max_fallback_hours": max_fallback_hours,
                "closest_station_id": closest["station_id"],
                "closest_station_name": closest["station_name"],
                "closest_station_distance_km": closest["distance_km"],
            },
            "error": None,
        }
    finally:
        if owns_conn:
            conn.close()


def integrate_gps_and_pm25(
    conn=None,
    start_time_utc: str | None = None,
    end_time_utc: str | None = None,
    limit: int | None = None,
    max_fallback_hours: int = DEFAULT_MAX_FALLBACK_HOURS,
    allow_nearby_station_fallback: bool = True,
) -> dict[str, Any]:
    """
    Retrieve GPS records from `location_records` and match each record with its
    nearest monitoring station and hourly PM2.5 reading from `environmental_readings`.
    """
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()

    try:
        gps_records = get_gps_records(
            conn=conn,
            start_time_utc=start_time_utc,
            end_time_utc=end_time_utc,
            limit=limit,
        )
        if not gps_records:
            return {
                "status": "no_gps_records",
                "total_records": 0,
                "matched_exact_count": 0,
                "matched_fallback_count": 0,
                "unmatched_count": 0,
                "invalid_count": 0,
                "max_fallback_hours": max_fallback_hours,
                "records": [],
            }

        stations = get_valid_stations(conn)
        results: list[dict[str, Any]] = []
        matched_exact_count = 0
        matched_fallback_count = 0
        unmatched_count = 0
        invalid_count = 0

        for gps_rec in gps_records:
            matched = match_gps_record_to_pm25(
                gps_record=gps_rec,
                conn=conn,
                stations=stations,
                max_fallback_hours=max_fallback_hours,
                allow_nearby_station_fallback=allow_nearby_station_fallback,
            )
            results.append(matched)

            status = matched["status"]
            if status == "matched":
                matched_exact_count += 1
            elif status == "matched_fallback":
                matched_fallback_count += 1
            elif status in ("invalid_coordinates", "invalid_timestamp"):
                invalid_count += 1
            else:
                unmatched_count += 1

        overall_status = "no_stations" if not stations else "ok"
        return {
            "status": overall_status,
            "total_records": len(results),
            "matched_exact_count": matched_exact_count,
            "matched_fallback_count": matched_fallback_count,
            "unmatched_count": unmatched_count,
            "invalid_count": invalid_count,
            "max_fallback_hours": max_fallback_hours,
            "records": results,
        }
    finally:
        if owns_conn:
            conn.close()


if __name__ == "__main__":
    import json

    print(json.dumps(integrate_gps_and_pm25(), indent=2))
