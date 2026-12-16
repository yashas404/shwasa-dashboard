"""Educational PM2.5 guidance based on recent stored station readings.

The result is an estimated PM2.5 concentration category. It is not an overall
CPCB AQI, which requires multiple pollutant sub-indices.
"""

from __future__ import annotations

import math
import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from database import get_connection

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
MIN_VALID_HOURLY_READINGS = 16
MAX_READING_AGE = timedelta(hours=3)

CPCB_AQI_SOURCE = "https://airquality.cpcb.gov.in/ccr_docs/About_AQI.pdf"
CPCB_LIVE_ADVISORY_SOURCE = "https://airquality.cpcb.gov.in/AQI_India/"
HEALTH_ADVISORY_SOURCE = (
    "https://ncdc.mohfw.gov.in/uploads/pdf/Enclosure%201.%20DO%20letter%20from%20"
    "Secretary%2C%20DoHFW%20to%20CS_AP%20Advisory_2025.pdf"
)
OPEN_METEO_SOURCE = "https://open-meteo.com/en/docs/air-quality-api"

EDUCATIONAL_DISCLAIMER = (
    "Educational information only; not medical advice or a diagnosis. "
    "Individual sensitivity varies. Follow official local air-quality advisories."
)

# CPCB's published bands are integer concentration ranges. These contiguous
# decimal intervals retain the upper endpoint of each band and avoid gaps:
# concentrations above 30 and through 60 are Satisfactory; classification uses
# the raw average rather than rounding it to an integer first.
# The published IES/CPCB table overlaps at 250 (Very Poor ends at 250; Severe
# begins at 250+). Preserve SHWASA's established convention: exactly 250 is
# Very Poor, and only values strictly above 250 are Severe.
CATEGORIES = (
    {
        "name": "Good", "upper": 30.0, "range": "0–30 µg/m³",
        "color": "#16803C",
        "guidance": "Routine activities may continue. No category guarantees zero risk; check local advisories.",
    },
    {
        "name": "Satisfactory", "upper": 60.0, "range": ">30–60 µg/m³",
        "color": "#65A30D",
        "guidance": "Sensitive people may consider reducing prolonged or strenuous outdoor exertion.",
    },
    {
        "name": "Moderately polluted", "upper": 90.0, "range": ">60–90 µg/m³",
        "color": "#D6A600",
        "guidance": "Consider reducing prolonged or strenuous outdoor exertion; sensitive people should take extra care.",
    },
    {
        "name": "Poor", "upper": 120.0, "range": ">90–120 µg/m³",
        "color": "#EA7B16",
        "guidance": "Avoid strenuous outdoor exertion where practical. Sensitive groups should limit outdoor activity and check local advice.",
    },
    {
        "name": "Very Poor", "upper": 250.0, "range": ">120–250 µg/m³",
        "color": "#C2413B",
        "guidance": "Limit outdoor physical activity. Sensitive groups should consider staying indoors and keeping activity low.",
    },
    {
        "name": "Severe", "upper": math.inf, "range": ">250 µg/m³",
        "color": "#7E2438",
        "guidance": "Avoid outdoor physical activity where practical. Sensitive groups should remain indoors and keep activity low; follow official advisories.",
    },
)


def classify_pm25_24h_average(value: Any) -> dict[str, Any] | None:
    """Classify an unrounded, finite 24-hour PM2.5 average using CPCB bands."""
    try:
        concentration = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(concentration) or concentration < 0:
        return None
    for category in CATEGORIES:
        if concentration <= category["upper"]:
            return dict(category)
    return None


def _parse_reading_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def _unavailable(reason: str, count: int = 0, period_start=None, period_end=None):
    return {
        "status": "unavailable",
        "reason": reason,
        "average_pm25": None,
        "category": None,
        "valid_hour_count": count,
        "required_hour_count": MIN_VALID_HOURLY_READINGS,
        "period_start_ist": period_start.isoformat() if period_start else None,
        "period_end_ist": period_end.isoformat() if period_end else None,
        "latest_reading_ist": None,
        "station_name": None,
        "provider": "Open-Meteo modelled air-quality data (CAMS)",
        "sources": _sources(),
        "disclaimer": EDUCATIONAL_DISCLAIMER,
    }


def _sources() -> list[dict[str, str]]:
    return [
        {"label": "CPCB AQI methodology and PM2.5 breakpoints", "url": CPCB_AQI_SOURCE},
        {"label": "MoHFW / NCDC health advisory", "url": HEALTH_ADVISORY_SOURCE},
        {"label": "Official local CPCB air-quality information", "url": CPCB_LIVE_ADVISORY_SOURCE},
        {"label": "Open-Meteo Air Quality API data source", "url": OPEN_METEO_SOURCE},
    ]


def get_health_guidance(
    station_info: dict[str, Any] | None,
    conn=None,
    now: datetime | None = None,
    max_reading_age: timedelta = MAX_READING_AGE,
) -> dict[str, Any]:
    """Return a recent same-station rolling 24-hour estimate or unavailable state.

    At most one valid reading is used for each IST clock hour. The unrounded
    arithmetic mean is classified; formatting/rounding belongs to the UI.
    """
    if now is None:
        now = datetime.now(IST)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)
    start = now - timedelta(hours=24)
    if not isinstance(station_info, dict) or not station_info.get("station_id"):
        return _unavailable("A selected monitoring station is unavailable.", period_start=start, period_end=now)

    station_id = station_info["station_id"]
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()
    try:
        # Stored API readings use local IST wall-clock timestamps. A station
        # predicate prevents values from another station entering this mean.
        rows = conn.execute(
            """SELECT id, timestamp, pm25 FROM environmental_readings
               WHERE station_id = ? ORDER BY timestamp ASC, id ASC""",
            (station_id,),
        ).fetchall()
    except Exception:
        logger.exception("Unable to retrieve stored PM2.5 readings for health guidance.")
        return _unavailable("Stored PM2.5 readings could not be retrieved.", period_start=start, period_end=now)
    finally:
        if owns_conn:
            conn.close()

    by_hour: dict[datetime, tuple[datetime, int, float]] = {}
    for row in rows:
        reading_time = _parse_reading_time(row["timestamp"])
        if reading_time is None or reading_time < start or reading_time > now:
            continue
        try:
            value = float(row["pm25"])
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(value) or value < 0:
            continue
        hour = reading_time.replace(minute=0, second=0, microsecond=0)
        row_id = int(row["id"])
        prior = by_hour.get(hour)
        if prior is None or (reading_time, row_id) > (prior[0], prior[1]):
            by_hour[hour] = (reading_time, row_id, value)

    count = len(by_hour)
    latest = max((entry[0] for entry in by_hour.values()), default=None)
    if count < MIN_VALID_HOURLY_READINGS:
        return _unavailable(
            f"Only {count} valid distinct hourly reading(s) are available; at least {MIN_VALID_HOURLY_READINGS} are required.",
            count, start, now,
        )
    if latest is None or now - latest > max_reading_age:
        result = _unavailable("The latest valid reading is stale; a current estimate is unavailable.", count, start, now)
        result["latest_reading_ist"] = latest.isoformat() if latest else None
        result["station_name"] = station_info.get("station_name")
        return result

    average = sum(entry[2] for entry in by_hour.values()) / count
    category = classify_pm25_24h_average(average)
    if category is None:
        return _unavailable("The PM2.5 average is invalid; a category is unavailable.", count, start, now)
    return {
        "status": "ok",
        "reason": None,
        "average_pm25": average,
        "category": category,
        "valid_hour_count": count,
        "required_hour_count": MIN_VALID_HOURLY_READINGS,
        "period_start_ist": start.isoformat(),
        "period_end_ist": now.isoformat(),
        "latest_reading_ist": latest.isoformat(),
        "station_name": station_info.get("station_name"),
        "provider": "Open-Meteo modelled air-quality data (CAMS)",
        "sources": _sources(),
        "disclaimer": EDUCATIONAL_DISCLAIMER,
    }
