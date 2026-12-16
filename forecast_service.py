"""Database-backed inputs for the saved next-hour PM2.5 model."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from database import get_connection

TIMESTAMP_FMT = "%Y-%m-%d %H:%M:%S"
IST = timezone(timedelta(hours=5, minutes=30))
logger = logging.getLogger(__name__)


def _parse_timestamp(value: Any) -> datetime:
    if not value or not str(value).strip():
        raise ValueError("A reading timestamp is required.")
    parsed = datetime.fromisoformat(str(value).strip())
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(IST).replace(tzinfo=None)
    if parsed.minute or parsed.second or parsed.microsecond:
        raise ValueError("Reading timestamp must be aligned to a whole hour.")
    return parsed


def predict_next_hour(inputs: dict[str, Any]) -> dict[str, Any]:
    """Load inference dependencies only when a real prediction is requested."""
    from forecaster import predict_next_hour as predict

    return predict(inputs)


def collect_forecast_inputs(station_info: dict[str, Any], conn=None) -> dict[str, Any]:
    """Collect one station's current reading and contiguous hourly PM2.5 lags."""
    if not isinstance(station_info, dict):
        raise ValueError("A selected monitoring station is unavailable.")

    station_id = station_info.get("station_id")
    site_code = station_info.get("cpcb_site_code")
    raw_timestamp = station_info.get("reading_timestamp")
    if not station_id or not isinstance(site_code, str) or not site_code.strip():
        raise ValueError("The selected monitoring station is missing its identifier.")
    ts = _parse_timestamp(raw_timestamp)
    timestamp = ts.strftime(TIMESTAMP_FMT)

    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()
    try:
        current = conn.execute(
            """SELECT pm25, temperature, humidity, wind_speed, wind_direction
               FROM environmental_readings
               WHERE station_id = ? AND timestamp = ?
               ORDER BY id DESC LIMIT 1""",
            (station_id, timestamp),
        ).fetchone()
        if current is None or current["pm25"] is None:
            raise ValueError("No PM2.5 reading is available for the selected station and hour.")

        inputs: dict[str, Any] = {
            "cpcb_site_code": site_code,
            "timestamp": timestamp,
            "pm25": current["pm25"],
            "temperature": current["temperature"],
            "humidity": current["humidity"],
            "wind_speed": current["wind_speed"],
            "wind_direction": current["wind_direction"],
        }

        # Training lags are shifts within contiguous hourly station segments.
        contiguous = True
        for lag in range(1, 4):
            lag_value = None
            if contiguous:
                lag_ts = (ts - timedelta(hours=lag)).strftime(TIMESTAMP_FMT)
                row = conn.execute(
                    """SELECT pm25 FROM environmental_readings
                       WHERE station_id = ? AND timestamp = ?
                       ORDER BY id DESC LIMIT 1""",
                    (station_id, lag_ts),
                ).fetchone()
                if row is None:
                    contiguous = False
                else:
                    lag_value = row["pm25"]
            inputs[f"pm25_lag_{lag}h"] = lag_value
        return inputs
    finally:
        if owns_conn:
            conn.close()


def get_next_hour_forecast(station_info: dict[str, Any] | None) -> dict[str, Any]:
    """Return a prediction or a clear unavailable result without leaking location data."""
    try:
        inputs = collect_forecast_inputs(station_info)
    except Exception as exc:
        logger.warning("Forecast input collection failed (%s).", type(exc).__name__)
        return {
            "predicted_pm25": None,
            "forecast_timestamp": None,
            "model_version": None,
            "status": "unavailable",
            "reason": str(exc) or "Forecast input data is unavailable.",
        }
    try:
        return predict_next_hour(inputs)
    except Exception as exc:
        logger.warning("Next-hour prediction failed (%s).", type(exc).__name__)
        return {
            "predicted_pm25": None,
            "forecast_timestamp": None,
            "model_version": None,
            "status": "unavailable",
            "reason": str(exc) or "The forecast model could not be loaded.",
        }
