"""
Unit tests for `exposure_calculator.py` covering:
- Normal uneven intervals using actual timestamp differences (not fixed 5m/1h blocks)
- Out-of-order input sorted chronologically before interval computation
- Missing readings and invalid timestamps
- Duplicate timestamps (zero-duration intervals excluded cleanly)
- Long GPS gaps exceeding `max_gps_gap_minutes` excluded from exposure
- Fallback readings excluded by default and included when configured
- End-to-end DB calculation via `compute_exposure_from_db` on in-memory SQLite
"""

import sqlite3
import unittest

from exposure_calculator import (
    calculate_time_weighted_exposure,
    compute_exposure_from_db,
)


def make_matched_record(
    gps_id: int,
    timestamp_utc: str | None,
    pm25: float | None,
    fallback_used: bool = False,
    match_type: str | None = None,
    status: str | None = None,
    station_id: str = "RVCE",
) -> dict:
    if status is None:
        if pm25 is None:
            status = "no_recent_reading"
        elif fallback_used:
            status = "matched_fallback"
        else:
            status = "matched"

    if match_type is None:
        if pm25 is None:
            match_type = "none"
        elif fallback_used:
            match_type = "nearest_station_recent_hour"
        else:
            match_type = "exact_hour"

    reading = (
        {
            "pm25": pm25,
            "reading_timestamp_ist": "2026-12-08 21:00:00",
            "reading_age_hours": 1.0 if fallback_used else 0.0,
        }
        if pm25 is not None
        else None
    )

    return {
        "gps_id": gps_id,
        "status": status,
        "gps": {
            "latitude": 12.9235,
            "longitude": 77.4918,
            "timestamp_utc": timestamp_utc,
            "timestamp_ist": None,
            "ist_hour": None,
        },
        "station": {"station_id": station_id, "station_name": station_id, "distance_km": 1.2},
        "reading": reading,
        "match_meta": {
            "match_type": match_type,
            "fallback_used": fallback_used,
            "fallback_reason": "test fallback" if fallback_used else None,
        },
        "error": None,
    }


class TestExposureCalculator(unittest.TestCase):
    def test_normal_uneven_intervals_and_chronological_sorting(self):
        # Intentionally pass records out of chronological order:
        # 10:00 (20 µg/m³) -> 10:06 (6 min = 0.1 h) => 2.0 µg·h/m³
        # 10:06 (30 µg/m³) -> 10:18 (12 min = 0.2 h) => 6.0 µg·h/m³
        # Total duration = 0.3 h (18 min), exposure_proxy = 8.0, time_weighted = 26.6667
        records = [
            make_matched_record(3, "2026-12-08T10:18:00+00:00", 40.0),
            make_matched_record(1, "2026-12-08T10:00:00+00:00", 20.0),
            make_matched_record(2, "2026-12-08T10:06:00+00:00", 30.0),
        ]

        res = calculate_time_weighted_exposure(records)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["valid_interval_count"], 2)
        self.assertAlmostEqual(res["total_valid_duration_minutes"], 18.0, places=4)
        self.assertAlmostEqual(res["total_valid_duration_hours"], 0.3, places=6)
        self.assertAlmostEqual(res["exposure_proxy"], 8.0, places=4)
        self.assertAlmostEqual(res["time_weighted_pm25"], 26.6667, places=4)
        self.assertEqual(res["exact_match_record_count"], 3)
        self.assertEqual(res["fallback_match_record_count"], 0)
        self.assertEqual(res["exact_match_interval_count"], 2)
        self.assertEqual(res["fallback_match_interval_count"], 0)
        self.assertEqual(res["excluded_interval_count"], 0)
        self.assertEqual(res["missing_data_count"], 0)

    def test_missing_readings_and_invalid_timestamps(self):
        records = [
            make_matched_record(1, "2026-12-08T10:00:00+00:00", 24.0),  # 10:00->10:06 (6m) valid
            make_matched_record(2, "2026-12-08T10:06:00+00:00", None),  # 10:06->10:12 (6m) missing reading
            make_matched_record(3, "bad-timestamp", 50.0, status="invalid_timestamp"),  # invalid ts
            make_matched_record(4, "2026-12-08T10:12:00+00:00", 36.0),
        ]

        res = calculate_time_weighted_exposure(records)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["valid_interval_count"], 1)
        self.assertAlmostEqual(res["total_valid_duration_hours"], 0.1, places=6)
        self.assertAlmostEqual(res["exposure_proxy"], 2.4, places=4)
        self.assertAlmostEqual(res["time_weighted_pm25"], 24.0, places=4)
        self.assertEqual(res["invalid_timestamp_count"], 1)
        self.assertEqual(res["missing_reading_interval_count"], 1)
        self.assertEqual(res["excluded_interval_count"], 1)
        self.assertEqual(res["missing_data_count"], 2)

    def test_duplicate_timestamps_excluded(self):
        records = [
            make_matched_record(1, "2026-12-08T10:00:00+00:00", 20.0),
            make_matched_record(2, "2026-12-08T10:00:00+00:00", 20.0),  # duplicate -> 0s interval
            make_matched_record(3, "2026-12-08T10:15:00+00:00", 30.0),  # 15m = 0.25h -> 5.0
        ]

        res = calculate_time_weighted_exposure(records, max_gps_gap_minutes=20.0)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["valid_interval_count"], 1)
        self.assertEqual(res["duplicate_timestamp_count"], 1)
        self.assertEqual(res["excluded_interval_count"], 1)
        self.assertAlmostEqual(res["total_valid_duration_minutes"], 15.0, places=4)
        self.assertAlmostEqual(res["exposure_proxy"], 5.0, places=4)
        self.assertAlmostEqual(res["time_weighted_pm25"], 20.0, places=4)

    def test_large_gps_gap_excluded(self):
        # 10:00 -> 10:05 (5 min, included), 10:05 -> 10:40 (35 min > 15 min max gap, excluded),
        # 10:40 -> 10:50 (10 min, included)
        records = [
            make_matched_record(1, "2026-12-08T10:00:00+00:00", 12.0),  # 5m * 12 = 1.0
            make_matched_record(2, "2026-12-08T10:05:00+00:00", 99.0),  # 35m gap -> excluded!
            make_matched_record(3, "2026-12-08T10:40:00+00:00", 24.0),  # 10m * 24 = 4.0
            make_matched_record(4, "2026-12-08T10:50:00+00:00", 30.0),
        ]

        res = calculate_time_weighted_exposure(records, max_gps_gap_minutes=15.0)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["valid_interval_count"], 2)
        self.assertEqual(res["gap_excluded_interval_count"], 1)
        self.assertEqual(res["excluded_interval_count"], 1)
        # Valid duration = 5m + 10m = 15m = 0.25h; exposure = (12*5 + 24*10)/60 = 5.0; avg = 20.0
        self.assertAlmostEqual(res["total_valid_duration_minutes"], 15.0, places=4)
        self.assertAlmostEqual(res["exposure_proxy"], 5.0, places=4)
        self.assertAlmostEqual(res["time_weighted_pm25"], 20.0, places=4)

    def test_fallback_readings_excluded_by_default_and_configurable(self):
        records = [
            make_matched_record(1, "2026-12-08T10:00:00+00:00", 20.0, fallback_used=False),
            make_matched_record(
                2,
                "2026-12-08T10:06:00+00:00",
                50.0,
                fallback_used=True,
                match_type="nearest_station_recent_hour",
            ),
            make_matched_record(3, "2026-12-08T10:12:00+00:00", 30.0, fallback_used=False),
        ]

        # Default: fallback excluded
        res_default = calculate_time_weighted_exposure(records)
        self.assertEqual(res_default["status"], "ok")
        self.assertEqual(res_default["valid_interval_count"], 1)
        self.assertEqual(res_default["exact_match_record_count"], 2)
        self.assertEqual(res_default["fallback_match_record_count"], 1)
        self.assertEqual(res_default["exact_match_interval_count"], 1)
        self.assertEqual(res_default["fallback_match_interval_count"], 0)
        self.assertEqual(res_default["excluded_fallback_interval_count"], 1)
        self.assertAlmostEqual(res_default["total_valid_duration_minutes"], 6.0, places=4)
        self.assertAlmostEqual(res_default["exposure_proxy"], 2.0, places=4)
        self.assertAlmostEqual(res_default["time_weighted_pm25"], 20.0, places=4)

        # Explicit opt-in: fallback included
        res_included = calculate_time_weighted_exposure(records, include_fallback_readings=True)
        self.assertEqual(res_included["status"], "ok")
        self.assertEqual(res_included["valid_interval_count"], 2)
        self.assertEqual(res_included["exact_match_interval_count"], 1)
        self.assertEqual(res_included["fallback_match_interval_count"], 1)
        self.assertEqual(res_included["excluded_fallback_interval_count"], 0)
        self.assertAlmostEqual(res_included["total_valid_duration_minutes"], 12.0, places=4)
        self.assertAlmostEqual(res_included["exposure_proxy"], 7.0, places=4)
        self.assertAlmostEqual(res_included["time_weighted_pm25"], 35.0, places=4)

    def test_compute_exposure_from_db_end_to_end(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            CREATE TABLE location_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE environmental_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                station_id TEXT NOT NULL,
                pm25 REAL,
                temperature REAL,
                humidity REAL,
                wind_speed REAL,
                wind_direction REAL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE stations (
                station_id TEXT PRIMARY KEY,
                station_name TEXT NOT NULL,
                latitude REAL,
                longitude REAL,
                provider TEXT,
                cpcb_site_code TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO stations VALUES ('RVCE', 'RVCE', 12.9214, 77.5025, 'CPCB', 'site_5678')"
        )
        conn.executemany(
            "INSERT INTO environmental_readings (timestamp, station_id, pm25) VALUES (?, ?, ?)",
            [
                ("2026-12-08 20:00:00", "RVCE", 24.0),
                ("2026-12-08 21:00:00", "RVCE", 36.0),
            ],
        )
        # 20:54 IST (20:00 hour) -> 21:00 IST (6m at 24.0) -> 21:06 IST (6m at 36.0)
        conn.executemany(
            "INSERT INTO location_records (timestamp, latitude, longitude) VALUES (?, ?, ?)",
            [
                ("2026-12-08T15:24:00+00:00", 12.9235, 77.4918),
                ("2026-12-08T15:30:00+00:00", 12.9235, 77.4918),
                ("2026-12-08T15:36:00+00:00", 12.9235, 77.4918),
            ],
        )
        conn.commit()

        try:
            res = compute_exposure_from_db(conn=conn)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["integration_status"], "ok")
            self.assertEqual(res["valid_interval_count"], 2)
            self.assertAlmostEqual(res["total_valid_duration_minutes"], 12.0, places=4)
            self.assertAlmostEqual(res["exposure_proxy"], 6.0, places=4)
            self.assertAlmostEqual(res["time_weighted_pm25"], 30.0, places=4)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
