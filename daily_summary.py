"""Daily activity and exposure summaries from saved Shwasa records."""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from activity_service import get_saved_activity_blocks
from database import get_connection
from exposure_calculator import compute_daily_exposure_from_db

IST = ZoneInfo("Asia/Kolkata")
GAP_CATEGORY = "Untracked gap"


def _parse_block_time(value: Any) -> datetime:
    if not value:
        raise ValueError("Activity block time is missing.")
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def _duration_text(minutes: float) -> str:
    hours, remainder = divmod(max(0, round(minutes)), 60)
    if hours:
        return f"{hours} h {remainder} min" if remainder else f"{hours} h"
    return f"{remainder} min"


def build_daily_summary(
    target_date_ist: date | None = None,
    conn=None,
    activity_info: dict[str, Any] | None = None,
    exposure_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate saved activity blocks and the existing day-bounded exposure result.

    Overlapping blocks are resolved in stable chronological order. An earlier
    block retains the overlap; any later block contributes only its uncovered tail.
    """
    if target_date_ist is None:
        target_date_ist = datetime.now(IST).date()
    if isinstance(target_date_ist, datetime) or not isinstance(target_date_ist, date):
        raise TypeError("target_date_ist must be a calendar date")

    owns_conn = conn is None and (activity_info is None or exposure_info is None)
    if owns_conn:
        conn = get_connection()
    try:
        if activity_info is None:
            activity_info = get_saved_activity_blocks(
                conn=conn, target_date_ist=target_date_ist
            )
        if exposure_info is None:
            exposure_info = compute_daily_exposure_from_db(
                target_date_ist=target_date_ist, conn=conn
            )
    finally:
        if owns_conn:
            conn.close()

    day_start = datetime.combine(target_date_ist, time.min, tzinfo=IST)
    next_day_start = day_start + timedelta(days=1)
    timeline = (activity_info or {}).get("timeline") or []
    parsed_blocks: list[tuple[datetime, datetime, int, dict[str, Any]]] = []
    invalid_blocks = 0
    clipped_activity = False
    for index, block in enumerate(timeline):
        try:
            raw_start = _parse_block_time(block.get("start_time_ist"))
            raw_end = _parse_block_time(block.get("end_time_ist"))
            start = max(raw_start, day_start)
            end = min(raw_end, next_day_start)
        except (TypeError, ValueError, OverflowError):
            invalid_blocks += 1
            continue
        if end < start:
            invalid_blocks += 1
            continue
        clipped_activity = clipped_activity or raw_start != start or raw_end != end
        try:
            block_id = int(block.get("id", index))
        except (TypeError, ValueError):
            block_id = index
        parsed_blocks.append((start, end, block_id, block))

    parsed_blocks.sort(key=lambda item: (item[0], item[2], item[1]))
    category_seconds: dict[str, float] = {}
    covered_seconds = 0.0
    tracked_seconds = 0.0
    gap_seconds = 0.0
    cursor = day_start
    contributing_tracked: list[dict[str, Any]] = []
    coverage_points: list[datetime] = []

    for start, end, _, block in parsed_blocks:
        coverage_points.extend((start, end))
        effective_start = max(start, cursor)
        if end <= effective_start:
            continue
        seconds = (end - effective_start).total_seconds()
        category = str(block.get("category") or "Uncategorized")
        is_gap = block.get("entry_type") == "gps_gap" or category == GAP_CATEGORY
        category_seconds[category] = category_seconds.get(category, 0.0) + seconds
        covered_seconds += seconds
        if is_gap:
            gap_seconds += seconds
        else:
            tracked_seconds += seconds
            contributing_tracked.append(block)
        cursor = end

    total_coverage_hours = covered_seconds / 3600.0
    day_duration_minutes = (next_day_start - day_start).total_seconds() / 60.0
    coverage_start = min(coverage_points) if coverage_points else None
    coverage_end = max(coverage_points) if coverage_points else None
    covers_full_day = (
        coverage_start is not None
        and coverage_start <= day_start
        and coverage_end is not None
        and coverage_end >= next_day_start
        and covered_seconds >= 24 * 3600
    )
    has_any_data = bool(timeline) or int((exposure_info or {}).get("total_records") or 0) > 0
    if not has_any_data:
        coverage_status = "unavailable"
        coverage_note = "No saved activity or GPS records are available for this IST day."
    elif covers_full_day:
        coverage_status = "full_day"
        coverage_note = "Saved activity intervals span the full IST day."
    elif coverage_start is not None and coverage_end is not None:
        coverage_status = "partial"
        coverage_note = (
            f"Saved activity spans {coverage_start.strftime('%H:%M')} to "
            f"{coverage_end.strftime('%H:%M')} IST ({total_coverage_hours:.2f} hours); "
            "time outside this span is unobserved, not a confirmed GPS gap."
        )
    else:
        coverage_status = "partial"
        coverage_note = "GPS records exist, but they do not form a timed activity interval."

    category_minutes = {
        category: round(seconds / 60.0, 1)
        for category, seconds in sorted(
            category_seconds.items(), key=lambda item: (-item[1], item[0])
        )
    }
    has_overlaps = False
    latest_end = None
    for start, end, _, _ in parsed_blocks:
        if end > start and latest_end is not None and start < latest_end:
            has_overlaps = True
        if latest_end is None or end > latest_end:
            latest_end = end

    exposure_by_category: dict[str, float] = {}
    exposure_duration_by_category: dict[str, float] = {}
    exposure_chart_reason = None
    timed_tracked_blocks = [
        block for start, end, _, block in parsed_blocks
        if end > start
        and block.get("entry_type") != "gps_gap"
        and block.get("category") != GAP_CATEGORY
    ]
    if not timed_tracked_blocks:
        exposure_chart_reason = "No timed tracked activity blocks are available."
    elif has_overlaps:
        exposure_chart_reason = (
            "Category contributions are unavailable because saved blocks overlap."
        )
    elif clipped_activity:
        exposure_chart_reason = (
            "Category contributions are unavailable because a block crosses the IST day boundary."
        )
    else:
        for block in timed_tracked_blocks:
            try:
                proxy_value = float(block.get("exposure_proxy"))
            except (TypeError, ValueError):
                proxy_value = float("nan")
            try:
                duration_hours = float(block.get("duration_minutes")) / 60.0
            except (TypeError, ValueError):
                duration_hours = float("nan")
            if (
                not block.get("exposure_complete")
                or block.get("match_status") != "exact"
                or not math.isfinite(proxy_value)
                or proxy_value < 0
                or not math.isfinite(duration_hours)
                or duration_hours <= 0
            ):
                exposure_chart_reason = (
                    "Category contributions are unavailable because one or more tracked blocks "
                    "has incomplete PM2.5 matching or an invalid duration."
                )
                exposure_by_category = {}
                break
            category = str(block.get("category") or "Uncategorized")
            exposure_by_category[category] = exposure_by_category.get(category, 0.0) + proxy_value
            exposure_duration_by_category[category] = (
                exposure_duration_by_category.get(category, 0.0) + duration_hours
            )
        else:
            exposure_by_category = {
                category: round(value, 4)
                for category, value in exposure_by_category.items()
            }
            if not exposure_by_category:
                exposure_chart_reason = "No complete category exposure estimates are available."

    category_weighted_pm25 = None
    if exposure_by_category and all(
        exposure_duration_by_category.get(category, 0.0) > 0
        for category in exposure_by_category
    ):
        category_weighted_pm25 = {
            category: round(proxy / exposure_duration_by_category[category], 4)
            for category, proxy in exposure_by_category.items()
        }

    missing_pm_count = sum(1 for block in contributing_tracked if block.get("pm25") is None)
    incomplete_count = sum(
        1 for block in contributing_tracked if not block.get("exposure_complete", False)
    )
    exposure = exposure_info or {}
    exposure_proxy = (
        exposure.get("exposure_proxy")
        if exposure.get("status") == "ok"
        else None
    )
    exposure_coverage_status = exposure.get("coverage_status", "unavailable")
    exposure_note = exposure.get("coverage_note")

    observations: list[str] = []
    if tracked_seconds:
        observations.append(
            f"Recorded activity totals {_duration_text(tracked_seconds / 60.0)}."
        )
    if gap_seconds:
        observations.append(
            f"Recorded GPS gaps total {_duration_text(gap_seconds / 60.0)}."
        )
    if missing_pm_count:
        observations.append(
            f"{missing_pm_count} tracked block(s) have no PM2.5 reading; they are not counted as zero exposure."
        )
    if incomplete_count:
        observations.append(
            f"{incomplete_count} tracked block(s) have incomplete exposure matching."
        )
    if category_minutes:
        top_minutes = max(category_minutes.values())
        top_categories = [name for name, minutes in category_minutes.items() if minutes == top_minutes]
        if top_minutes > 0:
            observations.append(
                "Most recorded time: " + ", ".join(top_categories)
                + f" ({_duration_text(top_minutes)})."
            )
    observations.append(coverage_note)
    if exposure_note and exposure_coverage_status != "full_day":
        observations.append(exposure_note)
    if invalid_blocks:
        observations.append(f"{invalid_blocks} saved block(s) had invalid times and were excluded.")
    if not has_any_data:
        observations = [coverage_note]

    summary_status = (
        "no_data" if not has_any_data
        else "complete" if covers_full_day and exposure_coverage_status == "full_day"
        else "partial"
    )
    return {
        "status": summary_status,
        "date_ist": target_date_ist.isoformat(),
        "activity_time_by_category_minutes": category_minutes,
        "activity_exposure_proxy_by_category": exposure_by_category or None,
        "activity_time_weighted_pm25_by_category": category_weighted_pm25,
        "activity_exposure_chart_reason": exposure_chart_reason,
        "total_tracked_duration_minutes": round(tracked_seconds / 60.0, 1),
        "untracked_duration_minutes": round(gap_seconds / 60.0, 1),
        "covered_duration_minutes": round(covered_seconds / 60.0, 1),
        "day_duration_minutes": day_duration_minutes,
        "tracked_coverage_percent": round(
            min(100.0, tracked_seconds / (day_duration_minutes * 60.0) * 100.0), 2
        ) if day_duration_minutes else 0.0,
        "coverage_status": coverage_status,
        "coverage_note": coverage_note,
        "missing_pm25_block_count": missing_pm_count,
        "incomplete_block_count": incomplete_count,
        "invalid_block_count": invalid_blocks,
        "exposure": {
            "status": exposure.get("status", "unavailable"),
            "estimated_proxy": exposure_proxy,
            "time_weighted_pm25": exposure.get("time_weighted_pm25"),
            "unit": exposure.get("unit_exposure", "µg·h/m³"),
            "coverage_status": exposure_coverage_status,
            "coverage_note": exposure_note,
            "valid_duration_hours": exposure.get("total_valid_duration_hours", 0.0),
            "valid_interval_count": exposure.get("valid_interval_count", 0),
            "excluded_interval_count": exposure.get("excluded_interval_count", 0),
        },
        "observations": observations,
    }
