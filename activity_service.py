"""
SHWASA - Today's Activity Timeline & Persistent Activity Block Service (`activity_service.py`)

Connects GPS records from `location_records` with matched hourly PM2.5 readings
from `exposure_service.py` to:
1. Build a chronological timeline of tracked periods, isolated fixes, and explicit
   GPS tracking gaps (`build_today_activity_timeline`, `get_today_activity_timeline_from_db`).
2. Persist today's activity blocks into `activity_blocks` without duplicates while
   preserving manual user edits (`sync_today_activity_blocks_to_db`,
   `get_saved_activity_blocks`, `sync_and_get_today_activity_blocks`).
3. Validate and save manual timeline corrections (category, start/end times) and
   recalculate affected duration, PM2.5, and exposure proxy (`update_activity_block`).

Conservative category policy:
- Never infers Walking, Driving, or Indoor/Outdoor from GPS alone.
- Uses neutral categories: `"Location tracked"`, `"Stationary"`, `"Moving"`,
  `"Unknown"`, and `"Untracked gap"`.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import sqlite3
import time
from typing import Any

try:
    from database import get_connection
except ModuleNotFoundError:
    # pyrefly: ignore[missing-import]
    from Database import get_connection

from exposure_service import (
    DEFAULT_MAX_FALLBACK_HOURS,
    IST,
    IST_FULL_FMT,
    get_gps_records,
    get_valid_stations,
    integrate_gps_and_pm25,
    is_valid_coordinate,
    match_gps_record_to_pm25,
    parse_utc_to_ist,
)

DEFAULT_MAX_GPS_GAP_MINUTES = 15.0
SQLITE_WRITE_RETRY_ATTEMPTS = 3
SQLITE_WRITE_RETRY_BACKOFF_SECONDS = 0.025
SQLITE_WRITE_LOCK_SLICE_MS = 250
NEUTRAL_ACTIVITY_LABEL = "Location tracked"
GAP_ACTIVITY_LABEL = "Untracked gap"

ALLOWED_TRACKED_CATEGORIES = (
    "Location tracked",
    "Stationary",
    "Moving",
    "Unknown",
)
ALLOWED_ALL_CATEGORIES = ALLOWED_TRACKED_CATEGORIES + (GAP_ACTIVITY_LABEL,)

__all__ = [
    "DEFAULT_MAX_GPS_GAP_MINUTES",
    "NEUTRAL_ACTIVITY_LABEL",
    "GAP_ACTIVITY_LABEL",
    "ALLOWED_TRACKED_CATEGORIES",
    "ALLOWED_ALL_CATEGORIES",
    "build_today_activity_timeline",
    "get_today_activity_timeline_from_db",
    "sync_today_activity_blocks_to_db",
    "get_saved_activity_blocks",
    "sync_and_get_today_activity_blocks",
    "update_activity_block",
]


def _extract_ist_datetime(record: dict[str, Any]) -> datetime | None:
    """Parse a matched GPS record's timestamp into IST, returning None if invalid."""
    if record.get("status") == "invalid_timestamp":
        return None

    gps = record.get("gps") or {}
    raw_ts = gps.get("timestamp_utc") or gps.get("timestamp") or gps.get("timestamp_ist")
    if not raw_ts:
        return None

    try:
        return parse_utc_to_ist(raw_ts)
    except ValueError:
        return None


def _classify_match(record: dict[str, Any]) -> tuple[str, str, float | None, str | None]:
    """
    Return `(match_status, match_label, pm25, reading_timestamp_ist)` for a
    matched GPS-PM2.5 record.
    """
    reading = record.get("reading")
    match_meta = record.get("match_meta") or {}

    if not isinstance(reading, dict) or reading.get("pm25") is None:
        return ("missing_reading", "Missing PM2.5", None, None)

    pm25_val = float(reading["pm25"])
    reading_ts = reading.get("reading_timestamp_ist")
    fallback_used = bool(match_meta.get("fallback_used")) or (
        record.get("status") == "matched_fallback"
    )
    if fallback_used:
        return ("fallback", "Fallback Match", pm25_val, reading_ts)
    return ("exact", "Exact Match", pm25_val, reading_ts)


def _match_label_for_status(match_status: str | None) -> str:
    if match_status == "exact":
        return "Exact Match"
    if match_status == "fallback":
        return "Fallback Match"
    if match_status == "gap":
        return "No Exposure Assumed"
    return "Missing PM2.5"


def _compute_centroid(coords: list[tuple[float, float]]) -> tuple[float | None, float | None]:
    if not coords:
        return None, None
    lat_avg = sum(c[0] for c in coords) / len(coords)
    lon_avg = sum(c[1] for c in coords) / len(coords)
    return round(lat_avg, 6), round(lon_avg, 6)


def _extract_valid_coord(record: dict[str, Any]) -> tuple[float, float] | None:
    gps = record.get("gps") or {}
    lat, lon = gps.get("latitude"), gps.get("longitude")
    if is_valid_coordinate(lat, lon):
        return (float(lat), float(lon))
    return None


def _make_tracked_entry(
    entry_type: str,
    start_dt: datetime,
    end_dt: datetime,
    duration_seconds: float,
    interval_count: int,
    record: dict[str, Any],
    point_coords: dict[int, tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Build a structured timeline entry for a tracked period or single GPS fix."""
    station = record.get("station") or {}
    match_meta = record.get("match_meta") or {}
    match_status, match_label, pm25_val, reading_ts = _classify_match(record)
    duration_minutes = duration_seconds / 60.0

    coords_map = point_coords or {}
    rep_lat, rep_lon = _compute_centroid(list(coords_map.values()))

    if entry_type == "tracked_period" and pm25_val is not None and duration_seconds > 0:
        exposure_proxy = round(pm25_val * (duration_seconds / 3600.0), 4)
        exposure_complete = 1 if match_status == "exact" else 0
    else:
        exposure_proxy = None
        exposure_complete = 0

    return {
        "entry_type": entry_type,
        "activity_label": NEUTRAL_ACTIVITY_LABEL,
        "category": NEUTRAL_ACTIVITY_LABEL,
        "start_time_ist": start_dt.strftime(IST_FULL_FMT),
        "end_time_ist": end_dt.strftime(IST_FULL_FMT),
        "start_time_short": start_dt.strftime("%H:%M"),
        "end_time_short": end_dt.strftime("%H:%M"),
        "duration_minutes": round(duration_minutes, 1),
        "_duration_seconds": duration_seconds,
        "_point_coords": coords_map,
        "interval_count": interval_count,
        "latitude": rep_lat,
        "longitude": rep_lon,
        "pm25": round(pm25_val, 1) if pm25_val is not None else None,
        "_raw_pm25": pm25_val,
        "exposure_proxy": exposure_proxy,
        "exposure_complete": exposure_complete,
        "station_id": station.get("station_id"),
        "station_name": station.get("station_name"),
        "distance_km": station.get("distance_km"),
        "match_status": match_status,
        "match_label": match_label,
        "match_type": match_meta.get("match_type", "none"),
        "fallback_used": match_status == "fallback",
        "fallback_reason": match_meta.get("fallback_reason"),
        "reading_timestamp_ist": reading_ts,
    }


def _make_gap_entry(
    start_dt: datetime,
    end_dt: datetime,
    duration_seconds: float,
) -> dict[str, Any]:
    """Build a structured timeline entry for a GPS tracking gap (no exposure assumed)."""
    duration_minutes = duration_seconds / 60.0
    return {
        "entry_type": "gps_gap",
        "activity_label": GAP_ACTIVITY_LABEL,
        "category": GAP_ACTIVITY_LABEL,
        "start_time_ist": start_dt.strftime(IST_FULL_FMT),
        "end_time_ist": end_dt.strftime(IST_FULL_FMT),
        "start_time_short": start_dt.strftime("%H:%M"),
        "end_time_short": end_dt.strftime("%H:%M"),
        "duration_minutes": round(duration_minutes, 1),
        "_duration_seconds": duration_seconds,
        "_point_coords": {},
        "interval_count": 0,
        "latitude": None,
        "longitude": None,
        "pm25": None,
        "_raw_pm25": None,
        "exposure_proxy": None,
        "exposure_complete": 0,
        "station_id": None,
        "station_name": None,
        "distance_km": None,
        "match_status": "gap",
        "match_label": "No Exposure Assumed",
        "match_type": "none",
        "fallback_used": False,
        "fallback_reason": None,
        "reading_timestamp_ist": None,
    }


def _can_merge_tracked_periods(prev_entry: dict[str, Any], next_entry: dict[str, Any]) -> bool:
    """Return True if two consecutive tracked periods share the same station & reading state."""
    return (
        prev_entry["entry_type"] == "tracked_period"
        and next_entry["entry_type"] == "tracked_period"
        and prev_entry["station_id"] == next_entry["station_id"]
        and prev_entry["pm25"] == next_entry["pm25"]
        and prev_entry["match_status"] == next_entry["match_status"]
        and prev_entry["reading_timestamp_ist"] == next_entry["reading_timestamp_ist"]
    )


def _strip_internal_fields(entry: dict[str, Any]) -> dict[str, Any]:
    """Remove private intermediate keys before returning timeline entries."""
    return {k: v for k, v in entry.items() if not k.startswith("_")}


def _begin_write_transaction(conn) -> None:
    """Acquire SQLite's writer slot, retrying only transient lock acquisition failures.

    Callers must read data that could change concurrently only after this returns.
    That makes retries safe: each attempt starts from fresh database state.
    """
    previous_timeout_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute(f"PRAGMA busy_timeout = {min(previous_timeout_ms, SQLITE_WRITE_LOCK_SLICE_MS)}")
    try:
        for attempt in range(SQLITE_WRITE_RETRY_ATTEMPTS):
            try:
                conn.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt + 1 >= SQLITE_WRITE_RETRY_ATTEMPTS:
                    raise
                time.sleep(SQLITE_WRITE_RETRY_BACKOFF_SECONDS * (attempt + 1))
    finally:
        conn.execute(f"PRAGMA busy_timeout = {previous_timeout_ms}")


def build_today_activity_timeline(
    matched_data: dict[str, Any] | list[dict[str, Any]],
    target_date_ist: date | None = None,
    max_gps_gap_minutes: float = DEFAULT_MAX_GPS_GAP_MINUTES,
) -> dict[str, Any]:
    """
    Build a chronological timeline of today's tracked periods and GPS gaps
    from `exposure_service.integrate_gps_and_pm25()` output.
    """
    if max_gps_gap_minutes <= 0:
        raise ValueError("max_gps_gap_minutes must be positive")

    if target_date_ist is None:
        target_date_ist = datetime.now(IST).date()

    records = (
        list(matched_data.get("records") or [])
        if isinstance(matched_data, dict)
        else list(matched_data)
    )

    invalid_timestamp_count = 0
    today_dated: list[tuple[datetime, int, dict[str, Any]]] = []

    for idx, rec in enumerate(records):
        dt_ist = _extract_ist_datetime(rec)
        if dt_ist is None:
            invalid_timestamp_count += 1
            continue
        if dt_ist.date() == target_date_ist:
            today_dated.append((dt_ist, idx, rec))

    today_dated.sort(
        key=lambda item: (
            item[0],
            item[2].get("gps_id") if item[2].get("gps_id") is not None else item[1],
            item[1],
        )
    )

    if not today_dated:
        return {
            "status": "no_activity_data",
            "date_ist": target_date_ist.isoformat(),
            "total_today_records": 0,
            "invalid_timestamp_count": invalid_timestamp_count,
            "tracked_period_count": 0,
            "gap_count": 0,
            "exact_match_period_count": 0,
            "fallback_match_period_count": 0,
            "missing_reading_period_count": 0,
            "max_gps_gap_minutes": max_gps_gap_minutes,
            "timeline": [],
        }

    has_valid_interval = [False] * len(today_dated)
    raw_segments: list[dict[str, Any]] = []

    for i in range(len(today_dated) - 1):
        start_dt, _, start_rec = today_dated[i]
        end_dt, _, end_rec = today_dated[i + 1]
        elapsed_seconds = (end_dt - start_dt).total_seconds()

        if elapsed_seconds <= 0:
            continue

        elapsed_minutes = elapsed_seconds / 60.0
        if elapsed_minutes > max_gps_gap_minutes:
            raw_segments.append(
                {
                    "kind": "gap",
                    "start_idx": i,
                    "entry": _make_gap_entry(start_dt, end_dt, elapsed_seconds),
                }
            )
        else:
            has_valid_interval[i] = True
            has_valid_interval[i + 1] = True
            pts: dict[int, tuple[float, float]] = {}
            c1 = _extract_valid_coord(start_rec)
            c2 = _extract_valid_coord(end_rec)
            if c1 is not None:
                pts[i] = c1
            if c2 is not None:
                pts[i + 1] = c2

            raw_segments.append(
                {
                    "kind": "tracked",
                    "start_idx": i,
                    "entry": _make_tracked_entry(
                        entry_type="tracked_period",
                        start_dt=start_dt,
                        end_dt=end_dt,
                        duration_seconds=elapsed_seconds,
                        interval_count=1,
                        record=start_rec,
                        point_coords=pts,
                    ),
                }
            )

    covered_timestamps = {
        today_dated[idx][0] for idx, covered in enumerate(has_valid_interval) if covered
    }
    timeline_raw: list[tuple[datetime, int, dict[str, Any]]] = []
    for idx, (dt_ist, _, rec) in enumerate(today_dated):
        if not has_valid_interval[idx] and dt_ist not in covered_timestamps:
            is_dup_of_previous = idx > 0 and today_dated[idx - 1][0] == dt_ist
            if not is_dup_of_previous:
                pts = {}
                c = _extract_valid_coord(rec)
                if c is not None:
                    pts[idx] = c
                point_entry = _make_tracked_entry(
                    entry_type="tracked_point",
                    start_dt=dt_ist,
                    end_dt=dt_ist,
                    duration_seconds=0.0,
                    interval_count=0,
                    record=rec,
                    point_coords=pts,
                )
                timeline_raw.append((dt_ist, 0, point_entry))

    for seg in raw_segments:
        start_dt = today_dated[seg["start_idx"]][0]
        order_rank = 1 if seg["kind"] == "tracked" else 2
        timeline_raw.append((start_dt, order_rank, seg["entry"]))

    timeline_raw.sort(key=lambda item: (item[0], item[1]))

    merged: list[dict[str, Any]] = []
    for _, _, entry in timeline_raw:
        if merged and _can_merge_tracked_periods(merged[-1], entry):
            prev = merged[-1]
            prev["end_time_ist"] = entry["end_time_ist"]
            prev["end_time_short"] = entry["end_time_short"]
            prev["_duration_seconds"] += entry["_duration_seconds"]
            prev["duration_minutes"] = round(prev["_duration_seconds"] / 60.0, 1)
            prev["interval_count"] += entry["interval_count"]
            prev["_point_coords"].update(entry["_point_coords"])
            rep_lat, rep_lon = _compute_centroid(list(prev["_point_coords"].values()))
            prev["latitude"] = rep_lat
            prev["longitude"] = rep_lon
            raw_pm25 = prev.get("_raw_pm25")
            if raw_pm25 is not None and prev["_duration_seconds"] > 0:
                prev["exposure_proxy"] = round(
                    raw_pm25 * (prev["_duration_seconds"] / 3600.0), 4
                )
        else:
            merged.append(entry)

    timeline = [_strip_internal_fields(e) for e in merged]
    tracked_entries = [
        e for e in timeline if e["entry_type"] in ("tracked_period", "tracked_point")
    ]
    gap_entries = [e for e in timeline if e["entry_type"] == "gps_gap"]

    return {
        "status": "ok",
        "date_ist": target_date_ist.isoformat(),
        "total_today_records": len(today_dated),
        "invalid_timestamp_count": invalid_timestamp_count,
        "tracked_period_count": len(tracked_entries),
        "gap_count": len(gap_entries),
        "exact_match_period_count": sum(
            1 for e in tracked_entries if e["match_status"] == "exact"
        ),
        "fallback_match_period_count": sum(
            1 for e in tracked_entries if e["match_status"] == "fallback"
        ),
        "missing_reading_period_count": sum(
            1 for e in tracked_entries if e["match_status"] == "missing_reading"
        ),
        "max_gps_gap_minutes": max_gps_gap_minutes,
        "timeline": timeline,
    }


def get_today_activity_timeline_from_db(
    conn=None,
    target_date_ist: date | None = None,
    max_fallback_hours: int = DEFAULT_MAX_FALLBACK_HOURS,
    allow_nearby_station_fallback: bool = True,
    max_gps_gap_minutes: float = DEFAULT_MAX_GPS_GAP_MINUTES,
) -> dict[str, Any]:
    """
    Retrieve GPS records and hourly PM2.5 matches from `shwasa.db` and build
    today's chronological activity timeline. Read-only against `shwasa.db`.
    """
    matched_data = integrate_gps_and_pm25(
        conn=conn,
        max_fallback_hours=max_fallback_hours,
        allow_nearby_station_fallback=allow_nearby_station_fallback,
    )
    return build_today_activity_timeline(
        matched_data=matched_data,
        target_date_ist=target_date_ist,
        max_gps_gap_minutes=max_gps_gap_minutes,
    )


def _parse_ist_timestamp(ts_str: str) -> datetime:
    return datetime.strptime(ts_str, IST_FULL_FMT).replace(tzinfo=IST)


def _subtract_manual_intervals(
    entry: dict[str, Any],
    manual_spans: list[tuple[datetime, datetime]],
) -> list[dict[str, Any]]:
    """
    Clip an auto-generated block around manually corrected spans `[m_start, m_end]`
    so manual blocks are never overwritten or duplicated.
    """
    b_start = _parse_ist_timestamp(entry["start_time_ist"])
    b_end = _parse_ist_timestamp(entry["end_time_ist"])

    if entry["entry_type"] == "tracked_point":
        for m_start, m_end in manual_spans:
            if m_start <= b_start <= m_end:
                return []
        return [entry]

    segments: list[tuple[datetime, datetime]] = [(b_start, b_end)]
    for m_start, m_end in manual_spans:
        if m_end <= m_start:
            continue
        next_segments: list[tuple[datetime, datetime]] = []
        for s_start, s_end in segments:
            # No overlap
            if m_end <= s_start or m_start >= s_end:
                next_segments.append((s_start, s_end))
                continue
            if s_start < m_start:
                next_segments.append((s_start, m_start))
            if m_end < s_end:
                next_segments.append((m_end, s_end))
        segments = next_segments

    clipped: list[dict[str, Any]] = []
    for seg_start, seg_end in segments:
        dur_sec = (seg_end - seg_start).total_seconds()
        if dur_sec <= 0:
            continue
        copy_entry = dict(entry)
        copy_entry["start_time_ist"] = seg_start.strftime(IST_FULL_FMT)
        copy_entry["end_time_ist"] = seg_end.strftime(IST_FULL_FMT)
        copy_entry["start_time_short"] = seg_start.strftime("%H:%M")
        copy_entry["end_time_short"] = seg_end.strftime("%H:%M")
        copy_entry["duration_minutes"] = round(dur_sec / 60.0, 1)
        if copy_entry["entry_type"] == "tracked_period" and copy_entry["pm25"] is not None:
            copy_entry["exposure_proxy"] = round(
                float(copy_entry["pm25"]) * (dur_sec / 3600.0), 4
            )
        clipped.append(copy_entry)

    return clipped


def _row_signature(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row["start_time"],
        row["end_time"],
        row["block_type"],
        row["latitude"],
        row["longitude"],
        row["category"],
        row["pm25"],
        row["exposure_proxy"],
        row["duration_minutes"],
        row["exposure_complete"],
        row["station_id"],
        row["match_status"],
        row["match_type"],
    )


def sync_today_activity_blocks_to_db(
    conn=None,
    target_date_ist: date | None = None,
    max_fallback_hours: int = DEFAULT_MAX_FALLBACK_HOURS,
    allow_nearby_station_fallback: bool = True,
    max_gps_gap_minutes: float = DEFAULT_MAX_GPS_GAP_MINUTES,
) -> dict[str, Any]:
    """
    Generate today's activity blocks from GPS + hourly PM2.5 integration and
    persist them to `activity_blocks`:
    - Prevents duplicate inserts (no-op write when auto blocks are unchanged).
    - Preserves all manually corrected rows (`is_manual = 1`) and excludes both
      their original and corrected intervals from generated activity.
    """
    if target_date_ist is None:
        target_date_ist = datetime.now(IST).date()
    date_str = target_date_ist.isoformat()

    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()

    transaction_started = False
    try:
        # Build the expensive GPS/PM2.5 view before taking SQLite's writer lock.
        timeline_res = get_today_activity_timeline_from_db(
            conn=conn,
            target_date_ist=target_date_ist,
            max_fallback_hours=max_fallback_hours,
            allow_nearby_station_fallback=allow_nearby_station_fallback,
            max_gps_gap_minutes=max_gps_gap_minutes,
        )

        def load_existing_rows():
            return conn.execute(
                """
                SELECT *
                FROM activity_blocks
                WHERE activity_date = ?
                   OR (activity_date IS NULL AND substr(start_time, 1, 10) = ?)
                ORDER BY start_time ASC, id ASC
                """,
                (date_str, date_str),
            ).fetchall()

        def prepare_auto_blocks(rows):
            manual_rows = [dict(r) for r in rows if int(r["is_manual"] or 0) == 1]
            auto_rows = [dict(r) for r in rows if int(r["is_manual"] or 0) == 0]

            manual_spans: list[tuple[datetime, datetime]] = []
            for mr in manual_rows:
                raw_spans = [
                    (mr.get("original_start_time"), mr.get("original_end_time")),
                    (mr["start_time"], mr["end_time"]),
                ]
                for span_start, span_end in raw_spans:
                    if not span_start or not span_end:
                        continue
                    try:
                        manual_spans.append(
                            (_parse_ist_timestamp(span_start), _parse_ist_timestamp(span_end))
                        )
                    except ValueError:
                        continue

            desired_auto: list[dict[str, Any]] = []
            seen_keys: set[tuple[str, str, str]] = set()
            for entry in timeline_res.get("timeline") or []:
                for block in _subtract_manual_intervals(entry, manual_spans):
                    dedup_key = (
                        block["start_time_ist"],
                        block["end_time_ist"],
                        block["entry_type"],
                    )
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    desired_auto.append(
                        {
                            "start_time": block["start_time_ist"],
                            "end_time": block["end_time_ist"],
                            "block_type": block["entry_type"],
                            "latitude": block["latitude"],
                            "longitude": block["longitude"],
                            "category": block["category"],
                            "pm25": block["pm25"],
                            "exposure_proxy": block["exposure_proxy"],
                            "duration_minutes": block["duration_minutes"],
                            "exposure_complete": block["exposure_complete"],
                            "station_id": block["station_id"],
                            "station_name": block["station_name"],
                            "match_status": block["match_status"],
                            "match_type": block["match_type"],
                        }
                    )
            return manual_rows, auto_rows, desired_auto

        existing_rows = load_existing_rows()
        manual_rows, auto_rows, desired_auto = prepare_auto_blocks(existing_rows)
        existing_sigs = [_row_signature(r) for r in auto_rows]
        desired_sigs = [_row_signature(r) for r in desired_auto]

        if existing_sigs == desired_sigs:
            return {
                "status": timeline_res["status"],
                "date_ist": date_str,
                "inserted_count": 0,
                "deleted_count": 0,
                "preserved_manual_count": len(manual_rows),
                "total_saved_count": len(existing_rows),
            }

        # Serialize only actual reconciliation writes, then re-check all rows so
        # an edit or parallel sync completed during generation always wins.
        _begin_write_transaction(conn)
        transaction_started = True
        existing_rows = load_existing_rows()
        manual_rows, auto_rows, desired_auto = prepare_auto_blocks(existing_rows)
        existing_sigs = [_row_signature(r) for r in auto_rows]
        desired_sigs = [_row_signature(r) for r in desired_auto]
        if existing_sigs == desired_sigs:
            conn.commit()
            transaction_started = False
            return {
                "status": timeline_res["status"],
                "date_ist": date_str,
                "inserted_count": 0,
                "deleted_count": 0,
                "preserved_manual_count": len(manual_rows),
                "total_saved_count": len(existing_rows),
            }

        now_str = datetime.now(IST).strftime(IST_FULL_FMT)
        existing_by_sig: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        for row in auto_rows:
            existing_by_sig.setdefault(_row_signature(row), []).append(row)

        rows_to_insert: list[dict[str, Any]] = []
        for block in desired_auto:
            signature = _row_signature(block)
            matches = existing_by_sig.get(signature)
            if matches:
                matches.pop(0)
            else:
                rows_to_insert.append(block)

        rows_to_delete = [row for matches in existing_by_sig.values() for row in matches]
        if rows_to_delete:
            conn.executemany(
                "DELETE FROM activity_blocks WHERE id = ?",
                [(row["id"],) for row in rows_to_delete],
            )

        if rows_to_insert:
            conn.executemany(
                """
                INSERT INTO activity_blocks (
                    start_time, end_time, latitude, longitude, category,
                    pm25, exposure_proxy, duration_minutes, exposure_complete,
                    block_type, station_id, station_name, match_status,
                    match_type, is_manual, activity_date, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                [
                    (
                        b["start_time"],
                        b["end_time"],
                        b["latitude"],
                        b["longitude"],
                        b["category"],
                        b["pm25"],
                        b["exposure_proxy"],
                        b["duration_minutes"],
                        b["exposure_complete"],
                        b["block_type"],
                        b["station_id"],
                        b["station_name"],
                        b["match_status"],
                        b["match_type"],
                        date_str,
                        now_str,
                    )
                    for b in rows_to_insert
                ],
            )

        conn.commit()
        transaction_started = False
        return {
            "status": timeline_res["status"],
            "date_ist": date_str,
            "inserted_count": len(rows_to_insert),
            "deleted_count": len(rows_to_delete),
            "preserved_manual_count": len(manual_rows),
            "total_saved_count": len(desired_auto) + len(manual_rows),
        }
    except BaseException:
        if transaction_started:
            conn.rollback()
        raise
    finally:
        if owns_conn:
            conn.close()


def _format_saved_block(row: Any) -> dict[str, Any]:
    start_str = str(row["start_time"])
    end_str = str(row["end_time"])
    block_type = row["block_type"] or (
        "gps_gap" if row["category"] == GAP_ACTIVITY_LABEL else "tracked_period"
    )
    match_status = row["match_status"] or (
        "gap"
        if block_type == "gps_gap"
        else ("missing_reading" if row["pm25"] is None else "exact")
    )
    category = row["category"] or (
        GAP_ACTIVITY_LABEL if block_type == "gps_gap" else NEUTRAL_ACTIVITY_LABEL
    )
    return {
        "id": row["id"],
        "entry_type": block_type,
        "block_type": block_type,
        "category": category,
        "activity_label": category,
        "start_time_ist": start_str,
        "end_time_ist": end_str,
        "start_time_short": start_str[11:16] if len(start_str) >= 16 else start_str,
        "end_time_short": end_str[11:16] if len(end_str) >= 16 else end_str,
        "duration_minutes": float(row["duration_minutes"] or 0.0),
        "latitude": row["latitude"],
        "longitude": row["longitude"],
        "pm25": float(row["pm25"]) if row["pm25"] is not None else None,
        "exposure_proxy": (
            float(row["exposure_proxy"]) if row["exposure_proxy"] is not None else None
        ),
        "exposure_complete": bool(int(row["exposure_complete"] or 0)),
        "station_id": row["station_id"],
        "station_name": row["station_name"],
        "match_status": match_status,
        "match_label": _match_label_for_status(match_status),
        "match_type": row["match_type"] or "none",
        "is_manual": bool(int(row["is_manual"] or 0)),
        "activity_date": row["activity_date"] or start_str[:10],
        "updated_at": row["updated_at"],
    }


def get_saved_activity_blocks(
    conn=None,
    target_date_ist: date | None = None,
) -> dict[str, Any]:
    """Read saved `activity_blocks` for `target_date_ist` ordered chronologically."""
    if target_date_ist is None:
        target_date_ist = datetime.now(IST).date()
    date_str = target_date_ist.isoformat()

    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()

    try:
        rows = conn.execute(
            """
            SELECT *
            FROM activity_blocks
            WHERE activity_date = ?
               OR (activity_date IS NULL AND substr(start_time, 1, 10) = ?)
            ORDER BY start_time ASC, end_time ASC, id ASC
            """,
            (date_str, date_str),
        ).fetchall()

        blocks = [_format_saved_block(r) for r in rows]
        if not blocks:
            return {
                "status": "no_activity_data",
                "date_ist": date_str,
                "tracked_period_count": 0,
                "gap_count": 0,
                "manual_count": 0,
                "incomplete_count": 0,
                "total_exposure_proxy": 0.0,
                "timeline": [],
            }

        tracked = [b for b in blocks if b["block_type"] != "gps_gap"]
        gaps = [b for b in blocks if b["block_type"] == "gps_gap"]
        manual_count = sum(1 for b in blocks if b["is_manual"])
        incomplete_count = sum(1 for b in tracked if not b["exposure_complete"])
        total_proxy = round(
            sum(b["exposure_proxy"] for b in blocks if b["exposure_proxy"] is not None),
            4,
        )

        return {
            "status": "ok",
            "date_ist": date_str,
            "tracked_period_count": len(tracked),
            "gap_count": len(gaps),
            "manual_count": manual_count,
            "incomplete_count": incomplete_count,
            "total_exposure_proxy": total_proxy,
            "timeline": blocks,
        }
    finally:
        if owns_conn:
            conn.close()


def sync_and_get_today_activity_blocks(
    conn=None,
    target_date_ist: date | None = None,
    max_fallback_hours: int = DEFAULT_MAX_FALLBACK_HOURS,
    allow_nearby_station_fallback: bool = True,
    max_gps_gap_minutes: float = DEFAULT_MAX_GPS_GAP_MINUTES,
) -> dict[str, Any]:
    """Synchronize today's GPS-derived activity blocks to SQLite and return all saved blocks."""
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()

    try:
        sync_info = sync_today_activity_blocks_to_db(
            conn=conn,
            target_date_ist=target_date_ist,
            max_fallback_hours=max_fallback_hours,
            allow_nearby_station_fallback=allow_nearby_station_fallback,
            max_gps_gap_minutes=max_gps_gap_minutes,
        )
        saved = get_saved_activity_blocks(conn=conn, target_date_ist=target_date_ist)
        saved["sync_info"] = sync_info
        return saved
    finally:
        if owns_conn:
            conn.close()


def _parse_time_on_date(date_str: str, time_input: str) -> datetime:
    """Parse 'HH:MM', 'HH:MM:SS', or 'YYYY-MM-DD HH:MM:SS' into an IST datetime."""
    raw = str(time_input or "").strip()
    if not raw:
        raise ValueError("Time cannot be empty.")

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(raw, fmt).replace(tzinfo=IST)
            if dt.date().isoformat() != date_str:
                raise ValueError(f"Timestamp must stay on {date_str}.")
            return dt
        except ValueError as exc:
            if "Timestamp must stay on" in str(exc):
                raise

    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            parsed_time = datetime.strptime(raw, fmt).time()
            base_date = datetime.strptime(date_str, "%Y-%m-%d").date()
            return datetime.combine(base_date, parsed_time, tzinfo=IST)
        except ValueError:
            continue

    raise ValueError(f"Invalid time format '{raw}'. Use HH:MM or HH:MM:SS.")


def _recalculate_block_metrics(
    conn,
    start_dt: datetime,
    end_dt: datetime,
    category: str,
    fallback_lat: float | None,
    fallback_lon: float | None,
    max_fallback_hours: int,
    allow_nearby_station_fallback: bool,
) -> dict[str, Any]:
    """Recalculate duration, representative coords, PM2.5, and exposure proxy for an edited block."""
    elapsed_seconds = (end_dt - start_dt).total_seconds()
    duration_minutes = round(elapsed_seconds / 60.0, 1)
    duration_hours = elapsed_seconds / 3600.0

    if category == GAP_ACTIVITY_LABEL:
        return {
            "block_type": "gps_gap",
            "latitude": None,
            "longitude": None,
            "pm25": None,
            "exposure_proxy": None,
            "duration_minutes": duration_minutes,
            "exposure_complete": 0,
            "station_id": None,
            "station_name": None,
            "match_status": "gap",
            "match_type": "none",
        }

    block_type = "tracked_point" if elapsed_seconds == 0 else "tracked_period"
    stations = get_valid_stations(conn)
    gps_rows = get_gps_records(conn=conn)

    in_range: list[tuple[datetime, dict[str, Any]]] = []
    for row in gps_rows:
        try:
            pt_dt = parse_utc_to_ist(row["timestamp"])
        except ValueError:
            continue
        if start_dt <= pt_dt <= end_dt:
            in_range.append((pt_dt, row))

    in_range.sort(key=lambda item: (item[0], item[1]["id"]))

    matched_points: list[tuple[datetime, dict[str, Any]]] = []
    coords: list[tuple[float, float]] = []
    for pt_dt, row in in_range:
        if is_valid_coordinate(row["latitude"], row["longitude"]):
            coords.append((float(row["latitude"]), float(row["longitude"])))
        matched = match_gps_record_to_pm25(
            row,
            conn=conn,
            stations=stations,
            max_fallback_hours=max_fallback_hours,
            allow_nearby_station_fallback=allow_nearby_station_fallback,
        )
        matched_points.append((pt_dt, matched))

    if coords:
        rep_lat, rep_lon = _compute_centroid(coords)
    elif is_valid_coordinate(fallback_lat, fallback_lon):
        rep_lat, rep_lon = round(float(fallback_lat), 6), round(float(fallback_lon), 6)
    else:
        rep_lat, rep_lon = None, None

    if elapsed_seconds == 0:
        target_match = (
            matched_points[0][1]
            if matched_points
            else (
                match_gps_record_to_pm25(
                    {
                        "id": None,
                        "timestamp": start_dt.astimezone(timezone.utc).isoformat(),
                        "latitude": rep_lat,
                        "longitude": rep_lon,
                    },
                    conn=conn,
                    stations=stations,
                    max_fallback_hours=max_fallback_hours,
                    allow_nearby_station_fallback=allow_nearby_station_fallback,
                )
                if rep_lat is not None and rep_lon is not None
                else None
            )
        )
        if target_match:
            m_status, _, pm25_val, _ = _classify_match(target_match)
            st = target_match.get("station") or {}
            m_type = (target_match.get("match_meta") or {}).get("match_type", "none")
        else:
            m_status, pm25_val, st, m_type = "missing_reading", None, {}, "none"
        return {
            "block_type": block_type,
            "latitude": rep_lat,
            "longitude": rep_lon,
            "pm25": round(pm25_val, 1) if pm25_val is not None else None,
            "exposure_proxy": None,
            "duration_minutes": 0.0,
            "exposure_complete": 0,
            "station_id": st.get("station_id"),
            "station_name": st.get("station_name"),
            "match_status": m_status,
            "match_type": m_type,
        }

    # Build sub-spans across [start_dt, end_dt]
    spans: list[tuple[float, dict[str, Any]]] = []
    if matched_points:
        first_dt, first_m = matched_points[0]
        if first_dt > start_dt:
            spans.append(((first_dt - start_dt).total_seconds(), first_m))
        for i in range(len(matched_points) - 1):
            cur_dt, cur_m = matched_points[i]
            nxt_dt, _ = matched_points[i + 1]
            dur_s = (nxt_dt - cur_dt).total_seconds()
            if dur_s > 0:
                spans.append((dur_s, cur_m))
        last_dt, last_m = matched_points[-1]
        if end_dt > last_dt:
            spans.append(((end_dt - last_dt).total_seconds(), last_m))
    elif rep_lat is not None and rep_lon is not None:
        synthetic_match = match_gps_record_to_pm25(
            {
                "id": None,
                "timestamp": start_dt.astimezone(timezone.utc).isoformat(),
                "latitude": rep_lat,
                "longitude": rep_lon,
            },
            conn=conn,
            stations=stations,
            max_fallback_hours=max_fallback_hours,
            allow_nearby_station_fallback=allow_nearby_station_fallback,
        )
        spans.append((elapsed_seconds, synthetic_match))

    if not spans:
        return {
            "block_type": block_type,
            "latitude": rep_lat,
            "longitude": rep_lon,
            "pm25": None,
            "exposure_proxy": None,
            "duration_minutes": duration_minutes,
            "exposure_complete": 0,
            "station_id": None,
            "station_name": None,
            "match_status": "missing_reading",
            "match_type": "none",
        }

    valid_dur_hours = 0.0
    weighted_proxy = 0.0
    any_missing = False
    any_fallback = False
    rep_station: dict[str, Any] = {}
    rep_match_type = "none"

    for dur_s, match_obj in spans:
        m_status, _, pm25_val, _ = _classify_match(match_obj)
        st = match_obj.get("station") or {}
        if not rep_station and st.get("station_id"):
            rep_station = st
        m_type = (match_obj.get("match_meta") or {}).get("match_type", "none")
        if rep_match_type == "none" and m_type != "none":
            rep_match_type = m_type

        if pm25_val is None:
            any_missing = True
        else:
            dur_h = dur_s / 3600.0
            valid_dur_hours += dur_h
            weighted_proxy += pm25_val * dur_h
            if m_status == "fallback":
                any_fallback = True

    if valid_dur_hours > 0 and not any_missing:
        avg_pm25 = round(weighted_proxy / valid_dur_hours, 1)
        exposure_proxy = round(weighted_proxy, 4)
        match_status = "fallback" if any_fallback else "exact"
        exposure_complete = 1 if match_status == "exact" else 0
    elif valid_dur_hours > 0 and any_missing:
        avg_pm25 = round(weighted_proxy / valid_dur_hours, 1)
        exposure_proxy = round(weighted_proxy, 4)
        match_status = "missing_reading"
        exposure_complete = 0
    else:
        avg_pm25 = None
        exposure_proxy = None
        match_status = "missing_reading"
        exposure_complete = 0

    return {
        "block_type": block_type,
        "latitude": rep_lat,
        "longitude": rep_lon,
        "pm25": avg_pm25,
        "exposure_proxy": exposure_proxy,
        "duration_minutes": duration_minutes,
        "exposure_complete": exposure_complete,
        "station_id": rep_station.get("station_id"),
        "station_name": rep_station.get("station_name"),
        "match_status": match_status,
        "match_type": rep_match_type,
    }


def update_activity_block(
    block_id: int,
    category: str,
    start_time_str: str,
    end_time_str: str,
    conn=None,
    max_fallback_hours: int = DEFAULT_MAX_FALLBACK_HOURS,
    allow_nearby_station_fallback: bool = True,
) -> dict[str, Any]:
    """
    Validate and save manual timeline corrections for an `activity_blocks` row,
    preventing overlaps, recalculating duration/PM2.5/exposure_proxy, and
    marking `is_manual = 1` so future auto-syncs preserve the user's edit.
    """
    if category not in ALLOWED_ALL_CATEGORIES:
        return {
            "ok": False,
            "error": (
                f"Unsupported category '{category}'. Choose one of: "
                f"{', '.join(ALLOWED_ALL_CATEGORIES)}."
            ),
        }

    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()

    transaction_started = False
    try:
        _begin_write_transaction(conn)
        transaction_started = True

        row = conn.execute(
            "SELECT * FROM activity_blocks WHERE id = ?",
            (int(block_id),),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Activity block #{block_id} not found."}

        date_str = row["activity_date"] or str(row["start_time"])[:10]
        try:
            new_start_dt = _parse_time_on_date(date_str, start_time_str)
            new_end_dt = _parse_time_on_date(date_str, end_time_str)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        if new_end_dt < new_start_dt:
            return {"ok": False, "error": "End time must not be earlier than start time."}

        orig_type = row["block_type"] or "tracked_period"
        if new_end_dt == new_start_dt and (
            category == GAP_ACTIVITY_LABEL or orig_type != "tracked_point"
        ):
            return {
                "ok": False,
                "error": "End time must be strictly after start time for a period or gap.",
            }

        # Check overlaps against all other blocks on the same date
        others = conn.execute(
            """
            SELECT id, start_time, end_time
            FROM activity_blocks
            WHERE id != ?
              AND (activity_date = ? OR (activity_date IS NULL AND substr(start_time, 1, 10) = ?))
            """,
            (int(block_id), date_str, date_str),
        ).fetchall()

        for other in others:
            o_start = _parse_ist_timestamp(other["start_time"])
            o_end = _parse_ist_timestamp(other["end_time"])

            overlaps = False
            if new_end_dt > new_start_dt and o_end > o_start:
                overlaps = new_start_dt < o_end and new_end_dt > o_start
            elif new_end_dt == new_start_dt and o_end > o_start:
                overlaps = o_start < new_start_dt < o_end
            elif new_end_dt > new_start_dt and o_start == o_end:
                overlaps = new_start_dt < o_start < new_end_dt
            else:
                overlaps = new_start_dt == o_start

            if overlaps:
                return {
                    "ok": False,
                    "error": (
                        f"Time range overlaps with block #{other['id']} "
                        f"({o_start.strftime('%H:%M:%S')}–{o_end.strftime('%H:%M:%S')})."
                    ),
                }

        recalc = _recalculate_block_metrics(
            conn=conn,
            start_dt=new_start_dt,
            end_dt=new_end_dt,
            category=category,
            fallback_lat=row["latitude"],
            fallback_lon=row["longitude"],
            max_fallback_hours=max_fallback_hours,
            allow_nearby_station_fallback=allow_nearby_station_fallback,
        )

        now_str = datetime.now(IST).strftime(IST_FULL_FMT)
        original_start_time = row["original_start_time"] or row["start_time"]
        original_end_time = row["original_end_time"] or row["end_time"]
        conn.execute(
            """
            UPDATE activity_blocks
            SET original_start_time = COALESCE(original_start_time, ?),
                original_end_time = COALESCE(original_end_time, ?),
                start_time = ?,
                end_time = ?,
                latitude = ?,
                longitude = ?,
                category = ?,
                pm25 = ?,
                exposure_proxy = ?,
                duration_minutes = ?,
                exposure_complete = ?,
                block_type = ?,
                station_id = ?,
                station_name = ?,
                match_status = ?,
                match_type = ?,
                is_manual = 1,
                activity_date = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                original_start_time,
                original_end_time,
                new_start_dt.strftime(IST_FULL_FMT),
                new_end_dt.strftime(IST_FULL_FMT),
                recalc["latitude"],
                recalc["longitude"],
                category,
                recalc["pm25"],
                recalc["exposure_proxy"],
                recalc["duration_minutes"],
                recalc["exposure_complete"],
                recalc["block_type"],
                recalc["station_id"],
                recalc["station_name"],
                recalc["match_status"],
                recalc["match_type"],
                date_str,
                now_str,
                int(block_id),
            ),
        )
        conn.commit()
        transaction_started = False

        updated_row = conn.execute(
            "SELECT * FROM activity_blocks WHERE id = ?",
            (int(block_id),),
        ).fetchone()
        return {"ok": True, "block": _format_saved_block(updated_row)}
    finally:
        if transaction_started:
            conn.rollback()
        if owns_conn:
            conn.close()


if __name__ == "__main__":
    import json

    print(json.dumps(get_today_activity_timeline_from_db(), indent=2))
