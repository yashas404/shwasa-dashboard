"""
SHWASA - Time-Weighted PM2.5 Exposure Calculator (`exposure_calculator.py`)

Computes time-weighted average PM2.5 (µg/m³) and cumulative exposure proxy (µg·h/m³)
from chronologically ordered GPS-to-PM2.5 matched records produced by
`exposure_service.py`.

Calculation rules & assumptions:
1. Chronological ordering:
   - Records with valid timestamps are sorted ascending by exact timestamp.
   - Records with missing or invalid timestamps cannot be placed on a timeline
     and are excluded and counted (`invalid_timestamp_count`).
2. Actual elapsed intervals:
   - Each interval spans consecutive valid-timestamp records `(r_i, r_{i+1})`,
     with `duration_hours_i = (t_{i+1} - t_i).total_seconds() / 3600.0`.
   - Intervals are never padded to fixed 5-minute or 1-hour blocks.
   - `r_i`'s matched PM2.5 reading is applied across `[t_i, t_{i+1}]`.
3. Duplicate timestamps (`duration_seconds <= 0`):
   - Excluded and counted (`duplicate_timestamp_count`, `excluded_interval_count`).
4. Maximum GPS gap (`DEFAULT_MAX_GPS_GAP_MINUTES = 15.0`):
   - Intervals exceeding `max_gps_gap_minutes` are excluded (`gap_excluded_interval_count`,
     `excluded_interval_count`) so long periods without GPS data are not assumed
     to carry exposure.
5. Missing & fallback readings:
   - Intervals where `r_i` lacks a valid finite PM2.5 reading are excluded
     (`missing_reading_interval_count`).
   - Fallback readings (`match_meta.fallback_used == True`) are excluded by default
     (`include_fallback_readings=False`) and counted in
     `excluded_fallback_interval_count`. Pass `include_fallback_readings=True`
     to include bounded fallback readings explicitly.
6. Formulas (over valid included intervals):
   - `exposure_proxy = sum(pm25_i * duration_hours_i)`  (µg·h/m³)
   - `time_weighted_pm25 = exposure_proxy / sum(duration_hours_i)`  (µg/m³)
"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from exposure_service import (
    DEFAULT_MAX_FALLBACK_HOURS,
    integrate_gps_and_pm25,
    parse_utc_to_ist,
)

DEFAULT_MAX_GPS_GAP_MINUTES = 15.0

__all__ = [
    "DEFAULT_MAX_GPS_GAP_MINUTES",
    "get_ist_day_utc_bounds",
    "calculate_time_weighted_exposure",
    "compute_exposure_from_db",
    "compute_daily_exposure_from_db",
]

IST_ZONE = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def get_ist_day_utc_bounds(target_date_ist: date) -> tuple[str, str]:
    """Return inclusive UTC ISO bounds for one Asia/Kolkata calendar day."""
    if isinstance(target_date_ist, datetime) or not isinstance(target_date_ist, date):
        raise TypeError("target_date_ist must be a date")
    start_ist = datetime.combine(target_date_ist, time.min, tzinfo=IST_ZONE)
    next_start_ist = datetime.combine(
        target_date_ist + timedelta(days=1), time.min, tzinfo=IST_ZONE
    )
    start_utc = start_ist.astimezone(UTC).isoformat(timespec="seconds")
    # The existing SQL range is inclusive. Use the final UTC microsecond before
    # next IST midnight so a record at next-day midnight cannot be included.
    end_utc = (next_start_ist.astimezone(UTC) - timedelta(microseconds=1)).isoformat(
        timespec="microseconds"
    )
    return start_utc, end_utc


def _extract_record_datetime(record: dict[str, Any]) -> datetime | None:
    """Parse a matched record's timestamp into a timezone-aware IST datetime."""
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


def _extract_pm25(record: dict[str, Any]) -> float | None:
    """Extract a finite non-negative PM2.5 reading from a matched record, or None."""
    reading = record.get("reading")
    if not isinstance(reading, dict):
        return None

    raw_pm25 = reading.get("pm25")
    if raw_pm25 is None:
        return None

    try:
        val = float(raw_pm25)
    except (TypeError, ValueError):
        return None

    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _is_fallback_record(record: dict[str, Any]) -> bool:
    """Return True if the matched record relied on any fallback reading."""
    match_meta = record.get("match_meta") or {}
    if "fallback_used" in match_meta:
        return bool(match_meta["fallback_used"])
    return record.get("status") == "matched_fallback"


def calculate_time_weighted_exposure(
    matched_data: dict[str, Any] | list[dict[str, Any]],
    max_gps_gap_minutes: float = DEFAULT_MAX_GPS_GAP_MINUTES,
    include_fallback_readings: bool = False,
) -> dict[str, Any]:
    """
    Calculate time-weighted PM2.5 and exposure proxy from matched GPS-PM2.5 records.

    Args:
        matched_data: Either the summary dict returned by `integrate_gps_and_pm25()`
            or a list of matched record dicts in the same schema.
        max_gps_gap_minutes: Maximum allowed elapsed time (minutes) between
            consecutive GPS points. Longer gaps are excluded.
        include_fallback_readings: When False (default), intervals whose starting
            record used a fallback reading (`fallback_used=True`) are excluded.
    """
    if max_gps_gap_minutes <= 0 or not math.isfinite(max_gps_gap_minutes):
        raise ValueError("max_gps_gap_minutes must be a positive finite number")

    if isinstance(matched_data, dict):
        records = list(matched_data.get("records") or [])
    else:
        records = list(matched_data)

    total_records = len(records)
    exact_match_record_count = 0
    fallback_match_record_count = 0
    missing_reading_record_count = 0
    invalid_timestamp_count = 0

    dated_records: list[tuple[datetime, int, dict[str, Any]]] = []
    for idx, rec in enumerate(records):
        pm25_val = _extract_pm25(rec)
        if pm25_val is not None:
            if _is_fallback_record(rec):
                fallback_match_record_count += 1
            else:
                exact_match_record_count += 1
        elif rec.get("status") != "invalid_timestamp":
            missing_reading_record_count += 1

        dt = _extract_record_datetime(rec)
        if dt is None:
            invalid_timestamp_count += 1
            continue

        dated_records.append((dt, idx, rec))

    # Chronological order by parsed timestamp, deterministic tie-breaker on gps_id / index
    dated_records.sort(
        key=lambda item: (
            item[0],
            item[2].get("gps_id") if item[2].get("gps_id") is not None else item[1],
            item[1],
        )
    )

    intervals: list[dict[str, Any]] = []
    valid_interval_count = 0
    excluded_interval_count = 0
    duplicate_timestamp_count = 0
    gap_excluded_interval_count = 0
    missing_reading_interval_count = 0
    excluded_fallback_interval_count = 0
    exact_match_interval_count = 0
    fallback_match_interval_count = 0

    total_valid_duration_seconds = 0.0
    exposure_proxy_total = 0.0

    for i in range(len(dated_records) - 1):
        start_dt, _, start_rec = dated_records[i]
        end_dt, _, end_rec = dated_records[i + 1]

        elapsed_seconds = (end_dt - start_dt).total_seconds()
        elapsed_minutes = elapsed_seconds / 60.0
        elapsed_hours = elapsed_seconds / 3600.0

        pm25_val = _extract_pm25(start_rec)
        fallback_used = _is_fallback_record(start_rec)
        match_type = (start_rec.get("match_meta") or {}).get("match_type", "none")
        station_info = start_rec.get("station") or {}

        exclusion_reason: str | None = None
        if elapsed_seconds <= 0.0:
            exclusion_reason = "duplicate_timestamp"
            duplicate_timestamp_count += 1
        elif elapsed_minutes > max_gps_gap_minutes:
            exclusion_reason = "gap_exceeds_max"
            gap_excluded_interval_count += 1
        elif pm25_val is None:
            exclusion_reason = "missing_reading"
            missing_reading_interval_count += 1
        elif fallback_used and not include_fallback_readings:
            exclusion_reason = "fallback_excluded"
            excluded_fallback_interval_count += 1

        included = exclusion_reason is None
        interval_exposure = round(pm25_val * elapsed_hours, 6) if included and pm25_val is not None else None

        if included and pm25_val is not None:
            valid_interval_count += 1
            total_valid_duration_seconds += elapsed_seconds
            exposure_proxy_total += pm25_val * elapsed_hours
            if fallback_used:
                fallback_match_interval_count += 1
            else:
                exact_match_interval_count += 1
        else:
            excluded_interval_count += 1

        start_gps = start_rec.get("gps") or {}
        end_gps = end_rec.get("gps") or {}
        intervals.append(
            {
                "start_gps_id": start_rec.get("gps_id"),
                "end_gps_id": end_rec.get("gps_id"),
                "start_time_utc": start_gps.get("timestamp_utc"),
                "end_time_utc": end_gps.get("timestamp_utc"),
                "start_time_ist": start_gps.get("timestamp_ist"),
                "end_time_ist": end_gps.get("timestamp_ist"),
                "duration_minutes": round(elapsed_minutes, 4),
                "duration_hours": round(elapsed_hours, 6),
                "pm25": pm25_val,
                "exposure_proxy": interval_exposure,
                "station_id": station_info.get("station_id"),
                "match_type": match_type,
                "fallback_used": fallback_used,
                "included": included,
                "exclusion_reason": exclusion_reason,
            }
        )

    total_valid_duration_hours = total_valid_duration_seconds / 3600.0
    total_valid_duration_minutes = total_valid_duration_seconds / 60.0

    if valid_interval_count > 0 and total_valid_duration_hours > 0.0:
        time_weighted_pm25 = round(exposure_proxy_total / total_valid_duration_hours, 4)
        exposure_proxy = round(exposure_proxy_total, 4)
        status = "ok"
    else:
        time_weighted_pm25 = None
        exposure_proxy = None
        status = "insufficient_records" if total_records < 2 else "no_valid_intervals"

    missing_data_count = invalid_timestamp_count + missing_reading_interval_count

    return {
        "status": status,
        "time_weighted_pm25": time_weighted_pm25,
        "exposure_proxy": exposure_proxy,
        "unit_pm25": "µg/m³",
        "unit_exposure": "µg·h/m³",
        "total_valid_duration_hours": round(total_valid_duration_hours, 6),
        "total_valid_duration_minutes": round(total_valid_duration_minutes, 4),
        "valid_interval_count": valid_interval_count,
        "total_interval_count": len(intervals),
        "total_records": total_records,
        "exact_match_record_count": exact_match_record_count,
        "fallback_match_record_count": fallback_match_record_count,
        "exact_match_interval_count": exact_match_interval_count,
        "fallback_match_interval_count": fallback_match_interval_count,
        "missing_data_count": missing_data_count,
        "missing_reading_record_count": missing_reading_record_count,
        "missing_reading_interval_count": missing_reading_interval_count,
        "invalid_timestamp_count": invalid_timestamp_count,
        "excluded_interval_count": excluded_interval_count,
        "duplicate_timestamp_count": duplicate_timestamp_count,
        "gap_excluded_interval_count": gap_excluded_interval_count,
        "excluded_fallback_interval_count": excluded_fallback_interval_count,
        "config": {
            "max_gps_gap_minutes": max_gps_gap_minutes,
            "include_fallback_readings": include_fallback_readings,
        },
        "intervals": intervals,
    }


def compute_exposure_from_db(
    conn=None,
    start_time_utc: str | None = None,
    end_time_utc: str | None = None,
    max_fallback_hours: int = DEFAULT_MAX_FALLBACK_HOURS,
    allow_nearby_station_fallback: bool = True,
    max_gps_gap_minutes: float = DEFAULT_MAX_GPS_GAP_MINUTES,
    include_fallback_readings: bool = False,
) -> dict[str, Any]:
    """
    Retrieve GPS records and hourly PM2.5 matches from `shwasa.db` via
    `exposure_service.integrate_gps_and_pm25` and calculate time-weighted exposure.
    """
    integration_result = integrate_gps_and_pm25(
        conn=conn,
        start_time_utc=start_time_utc,
        end_time_utc=end_time_utc,
        max_fallback_hours=max_fallback_hours,
        allow_nearby_station_fallback=allow_nearby_station_fallback,
    )
    exposure_result = calculate_time_weighted_exposure(
        matched_data=integration_result,
        max_gps_gap_minutes=max_gps_gap_minutes,
        include_fallback_readings=include_fallback_readings,
    )
    exposure_result["integration_status"] = integration_result["status"]
    return exposure_result


def compute_daily_exposure_from_db(
    target_date_ist: date,
    conn=None,
    max_fallback_hours: int = DEFAULT_MAX_FALLBACK_HOURS,
    allow_nearby_station_fallback: bool = True,
    max_gps_gap_minutes: float = DEFAULT_MAX_GPS_GAP_MINUTES,
    include_fallback_readings: bool = False,
) -> dict[str, Any]:
    """Calculate existing exposure metrics using GPS rows from one IST day only."""
    start_utc, end_utc = get_ist_day_utc_bounds(target_date_ist)
    result = compute_exposure_from_db(
        conn=conn,
        start_time_utc=start_utc,
        end_time_utc=end_utc,
        max_fallback_hours=max_fallback_hours,
        allow_nearby_station_fallback=allow_nearby_station_fallback,
        max_gps_gap_minutes=max_gps_gap_minutes,
        include_fallback_readings=include_fallback_readings,
    )

    valid_hours = float(result.get("total_valid_duration_hours") or 0.0)
    excluded_count = int(result.get("excluded_interval_count") or 0)
    record_count = int(result.get("total_records") or 0)
    if record_count == 0:
        coverage_status = "unavailable"
        coverage_note = "No GPS records were available for this IST day."
    elif result.get("status") != "ok":
        coverage_status = "insufficient"
        coverage_note = (
            "GPS records exist, but no valid exposure interval could be calculated. "
            "Missing readings and untracked periods are not counted as zero exposure."
        )
    elif valid_hours >= 24.0 and excluded_count == 0:
        coverage_status = "full_day"
        coverage_note = "Valid exposure intervals cover the full 24-hour IST day."
    else:
        coverage_status = "partial"
        coverage_note = (
            f"Valid exposure intervals cover {valid_hours:.2f} of 24 hours. "
            "Unobserved or excluded periods are not assumed to have zero exposure."
        )

    exclusion_details = []
    for key, label in (
        ("missing_reading_interval_count", "missing PM2.5 readings"),
        ("gap_excluded_interval_count", "long GPS gaps"),
        ("excluded_fallback_interval_count", "fallback matches excluded by the calculation"),
        ("invalid_timestamp_count", "invalid GPS timestamps"),
    ):
        count = int(result.get(key) or 0)
        if count:
            exclusion_details.append(f"{count} {label}")
    if exclusion_details:
        coverage_note += " Excluded data: " + "; ".join(exclusion_details) + "."

    result.update(
        {
            "date_ist": target_date_ist.isoformat(),
            "coverage_status": coverage_status,
            "coverage_note": coverage_note,
            "is_partial": coverage_status != "full_day",
        }
    )
    return result


if __name__ == "__main__":
    import json

    print(json.dumps(compute_exposure_from_db(), indent=2))
