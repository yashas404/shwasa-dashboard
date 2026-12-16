"""
SHWASA - Live Environmental Data Fetcher (100% Open-Meteo)
1. Fetches live hourly PM2.5 (µg/m³) for all 9 Bengaluru station coordinates
   from Open-Meteo's Air Quality API (no API key or session token required).
2. Fetches matching local weather (temperature, humidity, wind speed, wind direction)
   from Open-Meteo's Weather API.
3. Standardizes timestamps to IST ('YYYY-MM-DD HH:00:00') and saves to shwasa.db
   without duplicates.
"""

from datetime import datetime, timedelta, timezone
import logging
import requests

try:
    from database import get_connection, initialize_database
except ModuleNotFoundError:
    # pyrefly: ignore[missing-import]
    from Database import get_connection, initialize_database

logger = logging.getLogger(__name__)

# Free Open-Meteo Endpoints (no API keys, no tokens)
OPEN_METEO_AQ_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
OPEN_METEO_WEATHER_URL = "https://api.open-meteo.com/v1/forecast"

# Indian Standard Time (UTC+05:30)
IST = timezone(timedelta(hours=5, minutes=30))


def _normalize_hour_ist(raw_time: str | None) -> str:
    """Convert Open-Meteo ISO timestamp (e.g. '2026-12-02T16:45') to 'YYYY-MM-DD HH:00:00' IST."""
    if not raw_time:
        return datetime.now(IST).strftime("%Y-%m-%d %H:00:00")
    try:
        dt = datetime.fromisoformat(raw_time)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        else:
            dt = dt.astimezone(IST)
        return dt.strftime("%Y-%m-%d %H:00:00")
    except ValueError:
        return datetime.now(IST).strftime("%Y-%m-%d %H:00:00")


def fetch_station_pm25_open_meteo(latitude: float, longitude: float) -> dict | None:
    """Fetch current PM2.5 (µg/m³) for a station's coordinates from Open-Meteo."""
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "current": "pm2_5",
        "timezone": "Asia/Kolkata",
    }
    resp = requests.get(OPEN_METEO_AQ_URL, params=params, timeout=15)
    resp.raise_for_status()
    curr = resp.json().get("current", {})

    pm25_val = curr.get("pm2_5")
    if pm25_val is None:
        return None

    return {
        "timestamp": _normalize_hour_ist(curr.get("time")),
        "pm25": float(pm25_val),
    }


def fetch_station_weather(latitude: float, longitude: float) -> dict:
    """Fetch current temperature (°C), humidity (%), wind speed (m/s), and wind direction (°)."""
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,wind_direction_10m",
        "wind_speed_unit": "ms",
        "timezone": "Asia/Kolkata",
    }
    try:
        resp = requests.get(OPEN_METEO_WEATHER_URL, params=params, timeout=15)
        resp.raise_for_status()
        curr = resp.json().get("current", {})
        return {
            "temperature": curr.get("temperature_2m"),
            "humidity": curr.get("relative_humidity_2m"),
            "wind_speed": curr.get("wind_speed_10m"),
            "wind_direction": curr.get("wind_direction_10m"),
        }
    except requests.RequestException:
        return {
            "temperature": None,
            "humidity": None,
            "wind_speed": None,
            "wind_direction": None,
        }


def store_environmental_reading(conn, station_id: str, reading: dict, weather: dict) -> bool:
    """Insert a complete reading (PM2.5 + weather) if not already saved for (station_id, timestamp)."""
    # Serialize the idempotency check with the insert. Two fetchers may finish
    # network work together and otherwise both observe that this row is absent.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id FROM environmental_readings
        WHERE station_id = ? AND timestamp = ?
        """,
        (station_id, reading["timestamp"]),
    )
    if cursor.fetchone() is not None:
        return False

    cursor.execute(
        """
        INSERT INTO environmental_readings (
            timestamp, station_id, pm25,
            temperature, humidity, wind_speed, wind_direction
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            reading["timestamp"],
            station_id,
            reading["pm25"],
            weather["temperature"],
            weather["humidity"],
            weather["wind_speed"],
            weather["wind_direction"],
        ),
    )
    return True


def fetch_and_store_all_stations() -> list[dict]:
    """Fetch live Open-Meteo PM2.5 + weather for all 9 Bengaluru stations and store in shwasa.db."""
    initialize_database()
    read_conn = get_connection()
    try:
        stations = read_conn.execute(
            """
            SELECT station_id, station_name, latitude, longitude, cpcb_site_code
            FROM stations
            ORDER BY station_id
            """
        ).fetchall()
    finally:
        read_conn.close()

    summary = []
    pending_readings = []
    for st in stations:
        internal_id = st["station_id"]
        site_code = st["cpcb_site_code"]
        lat = float(st["latitude"])
        lon = float(st["longitude"])

        try:
            reading = fetch_station_pm25_open_meteo(lat, lon)
            if reading is None:
                summary.append({
                    "station_id": internal_id,
                    "site_code": site_code,
                    "station_name": st["station_name"],
                    "timestamp": None,
                    "pm25": None,
                    "weather": None,
                    "inserted": False,
                })
                continue

            weather = fetch_station_weather(lat, lon)
            summary.append({
                "station_id": internal_id,
                "site_code": site_code,
                "station_name": st["station_name"],
                "timestamp": reading["timestamp"],
                "pm25": reading["pm25"],
                "weather": weather,
                "inserted": False,
            })
            pending_readings.append((internal_id, reading, weather, len(summary) - 1))

        except Exception as err:
            logger.warning(
                "Station data retrieval failed (station=%s, error_type=%s).",
                internal_id,
                type(err).__name__,
            )
            summary.append({
                "station_id": internal_id,
                "site_code": site_code,
                "station_name": f"ERROR: {err}",
                "timestamp": None,
                "pm25": None,
                "weather": None,
                "inserted": False,
            })

    if not pending_readings:
        return summary

    conn = get_connection()
    try:
        try:
            for station_id, reading, weather, summary_index in pending_readings:
                summary[summary_index]["inserted"] = store_environmental_reading(
                    conn, station_id, reading, weather
                )
            conn.commit()
        except Exception as err:
            logger.error(
                "Environmental reading persistence failed (error_type=%s).",
                type(err).__name__,
            )
            try:
                conn.rollback()
            except Exception:
                # Preserve the original persistence failure.
                pass
            for _, _, _, summary_index in pending_readings:
                summary[summary_index].update({
                    "station_name": f"ERROR: {err}",
                    "timestamp": None,
                    "pm25": None,
                    "weather": None,
                    "inserted": False,
                })
    finally:
        conn.close()

    return summary


if __name__ == "__main__":
    print("=" * 100)
    print("SHWASA - LIVE OPEN-METEO (PM2.5 + WEATHER) INGESTION")
    print("=" * 100)

    results = fetch_and_store_all_stations()
    for row in results:
        pm_str = f"{row['pm25']} ug/m3" if row["pm25"] is not None else "NULL"
        w = row["weather"] or {}
        w_str = (
            f"T:{w.get('temperature')}C RH:{w.get('humidity')}% "
            f"WS:{w.get('wind_speed')}m/s WD:{w.get('wind_direction')}deg"
            if w else "N/A"
        )
        status = "INSERTED" if row["inserted"] else "SKIPPED"
        print(
            f"{row['station_id']:<5} | {str(row['station_name']):<26} | "
            f"{str(row['timestamp']):<19} | PM2.5: {pm_str:<10} | {w_str:<36} | {status}"
        )
