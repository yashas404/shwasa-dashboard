"""
Unit tests for `exposure_service.py` covering:
- UTC -> IST timestamp conversion (including midnight date rollover and 'Z' suffix)
- Nearest-station selection via Haversine distance
- Exact hourly PM2.5 matching preference
- Bounded fallback behavior and rejection of stale readings
- Handling of missing stations, missing/NULL readings, and invalid coordinates
"""

import sqlite3
import unittest

from exposure_service import (
    floor_ist_hour,
    integrate_gps_and_pm25,
    match_gps_record_to_pm25,
    parse_utc_to_ist,
)


def create_test_db() -> sqlite3.Connection:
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
    return conn


def seed_stations(conn: sqlite3.Connection) -> None:
    stations = [
        ("RVCE", "RVCE", 12.921400, 77.502500, "CPCB", "site_5678"),
        ("BAPU", "Bapuji Nagar", 12.955670, 77.540249, "CPCB", "site_1553"),
        ("SILK", "Silk Board", 12.917700, 77.623800, "CPCB", "site_1558"),
    ]
    conn.executemany(
        """
        INSERT INTO stations (station_id, station_name, latitude, longitude, provider, cpcb_site_code)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        stations,
    )
    conn.commit()


class TestTimestampConversion(unittest.TestCase):
    def test_utc_to_ist_same_day(self):
        dt_ist = parse_utc_to_ist("2026-12-08T16:14:43.644000+00:00")
        self.assertEqual(dt_ist.strftime("%Y-%m-%d %H:%M:%S"), "2026-12-08 21:44:43")
        self.assertEqual(
            floor_ist_hour(dt_ist).strftime("%Y-%m-%d %H:%M:%S"),
            "2026-12-08 21:00:00",
        )

    def test_utc_to_ist_midnight_rollover_and_z_suffix(self):
        # 18:45 UTC + 05:30 = 00:15 IST next day
        dt_ist = parse_utc_to_ist("2026-12-08T18:45:00Z")
        self.assertEqual(dt_ist.strftime("%Y-%m-%d %H:%M:%S"), "2026-12-09 00:15:00")
        self.assertEqual(
            floor_ist_hour(dt_ist).strftime("%Y-%m-%d %H:%M:%S"),
            "2026-12-09 00:00:00",
        )

    def test_naive_timestamp_treated_as_utc(self):
        dt_ist = parse_utc_to_ist("2026-12-08T15:19:51")
        self.assertEqual(
            floor_ist_hour(dt_ist).strftime("%Y-%m-%d %H:%M:%S"),
            "2026-12-08 20:00:00",
        )


class TestNearestStationAndPm25Matching(unittest.TestCase):
    def setUp(self):
        self.conn = create_test_db()
        seed_stations(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_exact_hourly_match_at_nearest_station(self):
        self.conn.executemany(
            """
            INSERT INTO environmental_readings (timestamp, station_id, pm25, temperature, humidity, wind_speed, wind_direction)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("2026-12-08 20:00:00", "RVCE", 31.2, 19.0, 70.0, 1.2, 120.0),
                ("2026-12-08 21:00:00", "RVCE", 27.7, 17.9, 74.0, 1.0, 110.0),
                ("2026-12-08 21:00:00", "SILK", 42.5, 18.5, 68.0, 1.4, 90.0),
            ],
        )
        # Coordinate near RVCE (~1.18 km)
        gps = {
            "id": 1,
            "timestamp": "2026-12-08T16:14:43.644000+00:00",
            "latitude": 12.92358,
            "longitude": 77.49182,
        }

        result = match_gps_record_to_pm25(gps, conn=self.conn)
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["gps"]["ist_hour"], "2026-12-08 21:00:00")
        self.assertEqual(result["station"]["station_id"], "RVCE")
        self.assertAlmostEqual(result["station"]["distance_km"], 1.183, places=2)
        self.assertEqual(result["reading"]["pm25"], 27.7)
        self.assertEqual(result["reading"]["reading_age_hours"], 0.0)
        self.assertEqual(result["match_meta"]["match_type"], "exact_hour")
        self.assertFalse(result["match_meta"]["fallback_used"])

    def test_nearest_station_bounded_recent_hour_fallback(self):
        # Exact 21:00 missing, 19:00 (2h old, within default 3h window) exists
        self.conn.execute(
            """
            INSERT INTO environmental_readings (timestamp, station_id, pm25)
            VALUES ('2026-12-08 19:00:00', 'RVCE', 29.4)
            """
        )
        gps = {
            "id": 2,
            "timestamp": "2026-12-08T16:05:00+00:00",  # 21:35 IST -> 21:00 hour
            "latitude": 12.92358,
            "longitude": 77.49182,
        }

        result = match_gps_record_to_pm25(gps, conn=self.conn, max_fallback_hours=3)
        self.assertEqual(result["status"], "matched_fallback")
        self.assertEqual(result["station"]["station_id"], "RVCE")
        self.assertEqual(result["reading"]["pm25"], 29.4)
        self.assertEqual(result["reading"]["reading_age_hours"], 2.0)
        self.assertEqual(result["match_meta"]["match_type"], "nearest_station_recent_hour")
        self.assertTrue(result["match_meta"]["fallback_used"])

    def test_nearby_station_exact_hour_fallback_when_closest_is_null(self):
        self.conn.executemany(
            """
            INSERT INTO environmental_readings (timestamp, station_id, pm25)
            VALUES (?, ?, ?)
            """,
            [
                ("2026-12-08 21:00:00", "RVCE", None),
                ("2026-12-08 21:00:00", "BAPU", 35.6),
                ("2026-12-08 21:00:00", "SILK", 40.0),
            ],
        )
        gps = {
            "id": 3,
            "timestamp": "2026-12-08T16:05:00+00:00",
            "latitude": 12.92358,
            "longitude": 77.49182,
        }

        result = match_gps_record_to_pm25(gps, conn=self.conn)
        self.assertEqual(result["status"], "matched_fallback")
        self.assertEqual(result["station"]["station_id"], "BAPU")
        self.assertEqual(result["reading"]["pm25"], 35.6)
        self.assertEqual(result["match_meta"]["match_type"], "nearby_station_exact_hour")
        self.assertEqual(result["match_meta"]["closest_station_id"], "RVCE")
        self.assertTrue(result["match_meta"]["fallback_used"])

    def test_stale_readings_are_never_silently_used(self):
        # 5 hours old (> default 3h) and 22 hours old readings should be rejected
        self.conn.executemany(
            """
            INSERT INTO environmental_readings (timestamp, station_id, pm25)
            VALUES (?, ?, ?)
            """,
            [
                ("2026-12-07 23:00:00", "RVCE", 55.0),
                ("2026-12-08 16:00:00", "RVCE", 33.0),
                ("2026-12-08 16:00:00", "BAPU", 34.0),
            ],
        )
        gps = {
            "id": 4,
            "timestamp": "2026-12-08T16:05:00+00:00",  # 21:00 IST
            "latitude": 12.92358,
            "longitude": 77.49182,
        }

        result = match_gps_record_to_pm25(gps, conn=self.conn, max_fallback_hours=3)
        self.assertEqual(result["status"], "no_recent_reading")
        self.assertIsNone(result["reading"])
        self.assertEqual(result["match_meta"]["match_type"], "none")
        self.assertEqual(result["match_meta"]["closest_station_id"], "RVCE")

    def test_invalid_coordinates_and_timestamp_and_missing_stations(self):
        bad_coord = {
            "id": 5,
            "timestamp": "2026-12-08T16:05:00+00:00",
            "latitude": 120.0,
            "longitude": 77.5,
        }
        res_bad_coord = match_gps_record_to_pm25(bad_coord, conn=self.conn)
        self.assertEqual(res_bad_coord["status"], "invalid_coordinates")
        self.assertIsNone(res_bad_coord["reading"])

        nan_coord = {
            "id": 6,
            "timestamp": "2026-12-08T16:05:00+00:00",
            "latitude": float("nan"),
            "longitude": 77.5,
        }
        self.assertEqual(
            match_gps_record_to_pm25(nan_coord, conn=self.conn)["status"],
            "invalid_coordinates",
        )

        bad_ts = {
            "id": 7,
            "timestamp": "not-a-timestamp",
            "latitude": 12.92,
            "longitude": 77.50,
        }
        self.assertEqual(
            match_gps_record_to_pm25(bad_ts, conn=self.conn)["status"],
            "invalid_timestamp",
        )

        # Empty stations table
        empty_conn = create_test_db()
        try:
            valid_gps = {
                "id": 8,
                "timestamp": "2026-12-08T16:05:00+00:00",
                "latitude": 12.92,
                "longitude": 77.50,
            }
            self.assertEqual(
                match_gps_record_to_pm25(valid_gps, conn=empty_conn)["status"],
                "no_stations",
            )
        finally:
            empty_conn.close()

    def test_integrate_gps_and_pm25_batch(self):
        self.conn.executemany(
            """
            INSERT INTO location_records (timestamp, latitude, longitude)
            VALUES (?, ?, ?)
            """,
            [
                ("2026-12-08T15:19:51+00:00", 12.92358, 77.49187),  # 20:00 IST -> RVCE exact
                ("2026-12-08T16:14:43+00:00", 12.91780, 77.62370),  # 21:00 IST -> SILK exact
                ("2026-12-08T16:15:00+00:00", 999.0, 77.50),        # invalid coord
            ],
        )
        self.conn.executemany(
            """
            INSERT INTO environmental_readings (timestamp, station_id, pm25)
            VALUES (?, ?, ?)
            """,
            [
                ("2026-12-08 20:00:00", "RVCE", 30.0),
                ("2026-12-08 21:00:00", "SILK", 41.2),
            ],
        )
        self.conn.commit()

        summary = integrate_gps_and_pm25(conn=self.conn)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["total_records"], 3)
        self.assertEqual(summary["matched_exact_count"], 2)
        self.assertEqual(summary["matched_fallback_count"], 0)
        self.assertEqual(summary["invalid_count"], 1)
        self.assertEqual(summary["unmatched_count"], 0)
        self.assertEqual(summary["records"][0]["station"]["station_id"], "RVCE")
        self.assertEqual(summary["records"][1]["station"]["station_id"], "SILK")
        self.assertEqual(summary["records"][2]["status"], "invalid_coordinates")


if __name__ == "__main__":
    unittest.main()
