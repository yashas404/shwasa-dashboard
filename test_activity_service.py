"""
Unit tests for `activity_service.py` covering:
- Chronological timeline generation & merging contiguous tracked periods
- Exact vs fallback match labeling
- Neutral activity labels ("Location tracked" / "Untracked gap") without guessing Indoor/Outdoor/Walking/Driving
- Missing PM2.5 readings & invalid timestamps
- GPS tracking gaps (> max_gps_gap_minutes) rendered explicitly with pm25=None
- Single GPS record & empty/other-date filtering ("no_activity_data")
- Duplicate timestamps handled cleanly without spurious isolated fixes
- End-to-end DB read via `get_today_activity_timeline_from_db` on in-memory SQLite
"""

import sqlite3
import unittest
from datetime import date

from activity_service import (
    GAP_ACTIVITY_LABEL,
    NEUTRAL_ACTIVITY_LABEL,
    build_today_activity_timeline,
    get_today_activity_timeline_from_db,
    get_saved_activity_blocks,
    sync_today_activity_blocks_to_db,
    sync_and_get_today_activity_blocks,
    update_activity_block,
)


TEST_DATE = date(2026, 12, 8)


def create_activity_db() -> sqlite3.Connection:
    """Create a fully isolated in-memory database for activity persistence tests."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE location_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL
        );
        CREATE TABLE environmental_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            station_id TEXT NOT NULL,
            pm25 REAL,
            temperature REAL,
            humidity REAL,
            wind_speed REAL,
            wind_direction REAL
        );
        CREATE TABLE stations (
            station_id TEXT PRIMARY KEY,
            station_name TEXT NOT NULL,
            latitude REAL,
            longitude REAL,
            provider TEXT,
            cpcb_site_code TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO stations VALUES (?, ?, ?, ?, ?, ?)",
        ("RVCE", "RVCE", 12.9214, 77.5025, "CPCB", "site_5678"),
    )
    conn.execute(
        "INSERT INTO environmental_readings (timestamp, station_id, pm25) VALUES (?, ?, ?)",
        ("2026-12-08 21:00:00", "RVCE", 30.0),
    )
    from database import ensure_activity_blocks_schema
    ensure_activity_blocks_schema(conn.cursor())
    conn.executemany(
        "INSERT INTO location_records (timestamp, latitude, longitude) VALUES (?, ?, ?)",
        [
            ("2026-12-08T15:30:00+00:00", 12.9235, 77.4918),
            ("2026-12-08T15:35:00+00:00", 12.9235, 77.4918),
        ],
    )
    conn.commit()
    return conn


def add_saved_block(conn, start: str, end: str, category: str = "Location tracked") -> int:
    """Insert a test block; schema creation is performed by the service under test."""
    from database import ensure_activity_blocks_schema

    ensure_activity_blocks_schema(conn.cursor())
    cursor = conn.execute(
        """
        INSERT INTO activity_blocks (
            start_time, end_time, category, block_type, is_manual, activity_date
        ) VALUES (?, ?, ?, 'tracked_period', 0, ?)
        """,
        (start, end, category, "2026-12-08"),
    )
    conn.commit()
    return cursor.lastrowid


def make_matched_record(
    gps_id: int,
    timestamp_utc: str | None,
    pm25: float | None,
    station_id: str = "RVCE",
    station_name: str = "RVCE",
    fallback_used: bool = False,
    match_type: str | None = None,
    status: str | None = None,
    reading_ts: str = "2026-12-08 21:00:00",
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
            "reading_timestamp_ist": reading_ts,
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
        "station": {
            "station_id": station_id,
            "station_name": station_name,
            "distance_km": 1.18,
        },
        "reading": reading,
        "match_meta": {
            "match_type": match_type,
            "fallback_used": fallback_used,
            "fallback_reason": "test fallback" if fallback_used else None,
        },
        "error": None,
    }


class TestActivityTimeline(unittest.TestCase):
    def test_chronological_merging_and_exact_vs_fallback_labels(self):
        # 20:00 -> 20:05 -> 20:10 IST (UTC: 14:30, 14:35, 14:40) exact at RVCE => merged 10 min
        # 20:10 -> 20:15 IST (UTC: 14:45) fallback at RVCE => separate period 5 min
        records = [
            make_matched_record(4, "2026-12-08T14:45:00+00:00", 30.0, fallback_used=False),
            make_matched_record(1, "2026-12-08T14:30:00+00:00", 25.0, fallback_used=False),
            make_matched_record(
                3,
                "2026-12-08T14:40:00+00:00",
                28.0,
                fallback_used=True,
                reading_ts="2026-12-08 19:00:00",
            ),
            make_matched_record(2, "2026-12-08T14:35:00+00:00", 25.0, fallback_used=False),
        ]

        res = build_today_activity_timeline(records, target_date_ist=date(2026, 12, 8))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["tracked_period_count"], 2)
        self.assertEqual(res["gap_count"], 0)
        self.assertEqual(res["exact_match_period_count"], 1)
        self.assertEqual(res["fallback_match_period_count"], 1)

        first, second = res["timeline"]
        self.assertEqual(first["entry_type"], "tracked_period")
        self.assertEqual(first["start_time_short"], "20:00")
        self.assertEqual(first["end_time_short"], "20:10")
        self.assertAlmostEqual(first["duration_minutes"], 10.0, places=1)
        self.assertEqual(first["pm25"], 25.0)
        self.assertEqual(first["match_status"], "exact")
        self.assertEqual(first["match_label"], "Exact Match")
        self.assertEqual(first["activity_label"], NEUTRAL_ACTIVITY_LABEL)

        self.assertEqual(second["entry_type"], "tracked_period")
        self.assertEqual(second["start_time_short"], "20:10")
        self.assertEqual(second["end_time_short"], "20:15")
        self.assertAlmostEqual(second["duration_minutes"], 5.0, places=1)
        self.assertEqual(second["pm25"], 28.0)
        # Note: 14:40->14:45 uses 14:40's reading (28.0, fallback)
        # Verify exact value!
        self.assertEqual(second["match_status"], "fallback")
        self.assertEqual(second["match_label"], "Fallback Match")
        self.assertEqual(second["activity_label"], NEUTRAL_ACTIVITY_LABEL)

    def test_gps_gap_rendered_explicitly_without_assumed_exposure(self):
        # 20:49 IST (isolated fix) -> 31 min gap -> 21:20..21:25 IST (tracked period)
        records = [
            make_matched_record(1, "2026-12-08T15:19:00+00:00", 25.7, reading_ts="2026-12-08 20:00:00"),
            make_matched_record(2, "2026-12-08T15:50:00+00:00", 27.7, reading_ts="2026-12-08 21:00:00"),
            make_matched_record(3, "2026-12-08T15:55:00+00:00", 27.7, reading_ts="2026-12-08 21:00:00"),
        ]

        res = build_today_activity_timeline(
            records, target_date_ist=date(2026, 12, 8), max_gps_gap_minutes=15.0
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["tracked_period_count"], 2)
        self.assertEqual(res["gap_count"], 1)
        self.assertEqual(len(res["timeline"]), 3)

        fix_entry, gap_entry, period_entry = res["timeline"]
        self.assertEqual(fix_entry["entry_type"], "tracked_point")
        self.assertEqual(fix_entry["pm25"], 25.7)

        self.assertEqual(gap_entry["entry_type"], "gps_gap")
        self.assertEqual(gap_entry["activity_label"], GAP_ACTIVITY_LABEL)
        self.assertEqual(gap_entry["start_time_short"], "20:49")
        self.assertEqual(gap_entry["end_time_short"], "21:20")
        self.assertAlmostEqual(gap_entry["duration_minutes"], 31.0, places=1)
        self.assertIsNone(gap_entry["pm25"])
        self.assertEqual(gap_entry["match_label"], "No Exposure Assumed")

        self.assertEqual(period_entry["entry_type"], "tracked_period")
        self.assertEqual(period_entry["start_time_short"], "21:20")
        self.assertEqual(period_entry["end_time_short"], "21:25")
        self.assertEqual(period_entry["pm25"], 27.7)

    def test_missing_pm25_readings_and_invalid_timestamp(self):
        records = [
            make_matched_record(1, "2026-12-08T14:30:00+00:00", None),
            make_matched_record(2, "2026-12-08T14:35:00+00:00", 26.0),
            make_matched_record(3, "bad-ts", 26.0, status="invalid_timestamp"),
        ]

        res = build_today_activity_timeline(records, target_date_ist=date(2026, 12, 8))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["invalid_timestamp_count"], 1)
        self.assertEqual(res["missing_reading_period_count"], 1)
        entry = res["timeline"][0]
        self.assertEqual(entry["entry_type"], "tracked_period")
        self.assertIsNone(entry["pm25"])
        self.assertEqual(entry["match_status"], "missing_reading")
        self.assertEqual(entry["match_label"], "Missing PM2.5")

    def test_duplicate_timestamp_does_not_create_spurious_single_fix(self):
        records = [
            make_matched_record(1, "2026-12-08T14:30:00+00:00", 22.0),
            make_matched_record(2, "2026-12-08T14:30:00+00:00", 22.0),
            make_matched_record(3, "2026-12-08T14:35:00+00:00", 22.0),
        ]

        res = build_today_activity_timeline(records, target_date_ist=date(2026, 12, 8))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(res["timeline"]), 1)
        self.assertEqual(res["timeline"][0]["entry_type"], "tracked_period")
        self.assertAlmostEqual(res["timeline"][0]["duration_minutes"], 5.0, places=1)

    def test_no_activity_data_for_target_date(self):
        # Record belongs to previous IST day
        records = [
            make_matched_record(1, "2026-12-07T14:30:00+00:00", 22.0),
        ]
        res = build_today_activity_timeline(records, target_date_ist=date(2026, 12, 8))
        self.assertEqual(res["status"], "no_activity_data")
        self.assertEqual(res["timeline"], [])
        self.assertEqual(res["tracked_period_count"], 0)
        self.assertEqual(res["gap_count"], 0)

    def test_get_today_activity_timeline_from_db_end_to_end(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE location_records (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, latitude REAL NOT NULL, longitude REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE environmental_readings (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, station_id TEXT NOT NULL, pm25 REAL, temperature REAL, humidity REAL, wind_speed REAL, wind_direction REAL)"
        )
        conn.execute(
            "CREATE TABLE stations (station_id TEXT PRIMARY KEY, station_name TEXT NOT NULL, latitude REAL, longitude REAL, provider TEXT, cpcb_site_code TEXT)"
        )
        conn.execute(
            "INSERT INTO stations VALUES ('RVCE', 'RVCE', 12.9214, 77.5025, 'CPCB', 'site_5678')"
        )
        conn.execute(
            "INSERT INTO environmental_readings (timestamp, station_id, pm25) VALUES ('2026-12-08 21:00:00', 'RVCE', 27.7)"
        )
        conn.executemany(
            "INSERT INTO location_records (timestamp, latitude, longitude) VALUES (?, ?, ?)",
            [
                ("2026-12-08T15:30:00+00:00", 12.9235, 77.4918),
                ("2026-12-08T15:35:00+00:00", 12.9235, 77.4918),
            ],
        )
        conn.commit()

        try:
            res = get_today_activity_timeline_from_db(
                conn=conn, target_date_ist=date(2026, 12, 8)
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["tracked_period_count"], 1)
            self.assertEqual(res["timeline"][0]["pm25"], 27.7)
            self.assertEqual(res["timeline"][0]["activity_label"], "Location tracked")
        finally:
            conn.close()


class TestActivityBlockPersistenceAndCorrections(unittest.TestCase):
    def setUp(self):
        self.conn = create_activity_db()

    def tearDown(self):
        self.conn.close()

    def sync(self):
        return sync_today_activity_blocks_to_db(
            conn=self.conn, target_date_ist=TEST_DATE
        )

    def test_sync_and_get_returns_persisted_blocks_after_first_sync(self):
        result = sync_and_get_today_activity_blocks(
            conn=self.conn, target_date_ist=TEST_DATE
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sync_info"]["inserted_count"], 1)
        self.assertEqual(len(result["timeline"]), 1)
        self.assertIsNotNone(result["timeline"][0]["id"])

    def test_sync_and_get_does_not_write_or_replace_unchanged_blocks(self):
        first = sync_and_get_today_activity_blocks(
            conn=self.conn, target_date_ist=TEST_DATE
        )
        block_id = first["timeline"][0]["id"]
        second = sync_and_get_today_activity_blocks(
            conn=self.conn, target_date_ist=TEST_DATE
        )
        self.assertEqual(second["sync_info"]["inserted_count"], 0)
        self.assertEqual(second["timeline"][0]["id"], block_id)

    def test_sync_and_get_rolls_back_failed_persistence(self):
        self.conn.execute(
            """CREATE TRIGGER reject_activity_insert BEFORE INSERT ON activity_blocks
               BEGIN SELECT RAISE(ABORT, 'synthetic persistence failure'); END"""
        )
        self.conn.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic persistence failure"):
            sync_and_get_today_activity_blocks(conn=self.conn, target_date_ist=TEST_DATE)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM activity_blocks").fetchone()[0], 0
        )
        self.assertFalse(self.conn.in_transaction)

    def test_owned_connection_is_closed_after_sync_and_get_failure(self):
        import activity_service

        class TrackedConnection:
            def __init__(self, connection):
                self.connection = connection
                self.closed = False

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def close(self):
                self.closed = True
                self.connection.close()

        tracked = TrackedConnection(create_activity_db())
        tracked.execute(
            """CREATE TRIGGER reject_activity_insert BEFORE INSERT ON activity_blocks
               BEGIN SELECT RAISE(ABORT, 'synthetic persistence failure'); END"""
        )
        tracked.commit()
        with unittest.mock.patch.object(activity_service, "get_connection", return_value=tracked):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic persistence failure"):
                activity_service.sync_and_get_today_activity_blocks(target_date_ist=TEST_DATE)
        self.assertTrue(tracked.closed)

    def test_original_range_migration_adds_nullable_columns_without_changing_rows(self):
        from database import ensure_activity_blocks_schema

        legacy_conn = sqlite3.connect(":memory:")
        legacy_conn.row_factory = sqlite3.Row
        try:
            legacy_conn.execute(
                """
                CREATE TABLE activity_blocks (
                    id INTEGER PRIMARY KEY,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    latitude REAL,
                    longitude REAL,
                    category TEXT,
                    pm25 REAL,
                    exposure_proxy REAL,
                    duration_minutes REAL,
                    exposure_complete INTEGER
                )
                """
            )
            legacy_conn.execute(
                """
                INSERT INTO activity_blocks (
                    id, start_time, end_time, category, duration_minutes
                ) VALUES (41, '2026-12-08 21:00:00', '2026-12-08 21:05:00', 'Location tracked', 5.0)
                """
            )

            ensure_activity_blocks_schema(legacy_conn.cursor())
            row = legacy_conn.execute(
                "SELECT * FROM activity_blocks WHERE id = 41"
            ).fetchone()

            self.assertEqual(row["start_time"], "2026-12-08 21:00:00")
            self.assertEqual(row["end_time"], "2026-12-08 21:05:00")
            self.assertEqual(row["category"], "Location tracked")
            self.assertEqual(row["duration_minutes"], 5.0)
            self.assertIsNone(row["original_start_time"])
            self.assertIsNone(row["original_end_time"])
        finally:
            legacy_conn.close()

    def add_unrelated_gps_period(self):
        sample = self.conn.execute(
            "SELECT latitude, longitude FROM location_records ORDER BY id LIMIT 1"
        ).fetchone()
        self.conn.executemany(
            "INSERT INTO location_records (timestamp, latitude, longitude) VALUES (?, ?, ?)",
            [
                ("2026-12-08T13:30:00+00:00", sample["latitude"], sample["longitude"]),
                ("2026-12-08T13:35:00+00:00", sample["latitude"], sample["longitude"]),
            ],
        )
        self.conn.commit()

    def test_initial_sync_persists_generated_activity_blocks(self):
        result = self.sync()
        rows = self.conn.execute(
            "SELECT * FROM activity_blocks WHERE activity_date = ? ORDER BY start_time",
            (TEST_DATE.isoformat(),),
        ).fetchall()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["inserted_count"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["block_type"], "tracked_period")
        self.assertEqual(rows[0]["category"], NEUTRAL_ACTIVITY_LABEL)
        self.assertEqual(rows[0]["pm25"], 30.0)
        self.assertEqual(rows[0]["duration_minutes"], 5.0)
        self.assertFalse(bool(rows[0]["is_manual"]))

    def test_repeated_sync_does_not_duplicate_unchanged_blocks(self):
        first = self.sync()
        statements = []
        self.conn.set_trace_callback(statements.append)
        second = self.sync()
        self.conn.set_trace_callback(None)

        count = self.conn.execute("SELECT COUNT(*) FROM activity_blocks").fetchone()[0]
        self.assertEqual(first["inserted_count"], 1)
        self.assertEqual(second["inserted_count"], 0)
        self.assertEqual(second["deleted_count"], 0)
        self.assertEqual(count, 1)
        self.assertFalse(any("BEGIN IMMEDIATE" in statement.upper() for statement in statements))
        self.assertFalse(any(
            statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
            for statement in statements
        ))

    def test_changed_sync_preserves_ids_for_unchanged_generated_blocks(self):
        self.add_unrelated_gps_period()
        self.sync()
        stable = self.conn.execute(
            "SELECT id FROM activity_blocks WHERE start_time = '2026-12-08 19:00:00'"
        ).fetchone()[0]
        self.conn.executemany(
            "INSERT INTO location_records (timestamp, latitude, longitude) VALUES (?, ?, ?)",
            [
                ("2026-12-08T15:40:00+00:00", 12.9235, 77.4918),
                ("2026-12-08T15:45:00+00:00", 12.9235, 77.4918),
            ],
        )
        self.conn.commit()

        result = self.sync()
        still_saved = self.conn.execute(
            "SELECT id FROM activity_blocks WHERE start_time = '2026-12-08 19:00:00'"
        ).fetchone()[0]
        self.assertEqual(still_saved, stable)
        self.assertEqual(result["inserted_count"], 1)
        self.assertEqual(result["deleted_count"], 1)

    def test_saved_blocks_are_retrieved_in_time_order(self):
        self.sync()
        earlier_id = add_saved_block(
            self.conn, "2026-12-08 19:00:00", "2026-12-08 19:05:00"
        )

        result = get_saved_activity_blocks(conn=self.conn, target_date_ist=TEST_DATE)

        self.assertEqual(result["status"], "ok")
        self.assertEqual([b["id"] for b in result["timeline"]], [earlier_id, 1])
        self.assertEqual(result["tracked_period_count"], 2)
        self.assertEqual(result["timeline"][0]["start_time_short"], "19:00")

    def test_manual_block_is_preserved_by_later_sync(self):
        self.sync()
        block_id = self.conn.execute(
            "SELECT id FROM activity_blocks WHERE is_manual = 0"
        ).fetchone()[0]
        correction = update_activity_block(
            block_id, "Stationary", "21:01", "21:04", conn=self.conn
        )
        self.assertTrue(correction["ok"], correction)

        sync_result = self.sync()
        saved = self.conn.execute(
            "SELECT * FROM activity_blocks WHERE id = ?", (block_id,)
        ).fetchone()

        self.assertEqual(sync_result["preserved_manual_count"], 1)
        self.assertIsNotNone(saved)
        self.assertEqual(saved["category"], "Stationary")
        self.assertEqual(saved["start_time"], "2026-12-08 21:01:00")
        self.assertEqual(saved["end_time"], "2026-12-08 21:04:00")
        self.assertTrue(bool(saved["is_manual"]))

    def test_first_manual_edit_preserves_original_range_when_time_is_unchanged(self):
        self.sync()
        row = self.conn.execute(
            "SELECT id, start_time, end_time FROM activity_blocks WHERE is_manual = 0"
        ).fetchone()
        block_id = row["id"]

        result = update_activity_block(
            block_id, "Stationary", "21:00", "21:05", conn=self.conn
        )
        self.assertTrue(result["ok"], result)
        self.sync()

        rows = self.conn.execute("SELECT * FROM activity_blocks").fetchall()
        saved = self.conn.execute(
            "SELECT * FROM activity_blocks WHERE id = ?", (block_id,)
        ).fetchone()
        self.assertEqual(len(rows), 1)
        self.assertEqual(saved["original_start_time"], row["start_time"])
        self.assertEqual(saved["original_end_time"], row["end_time"])
        self.assertEqual(saved["category"], "Stationary")
        self.assertEqual(saved["start_time"], row["start_time"])
        self.assertEqual(saved["end_time"], row["end_time"])

    def test_disjoint_time_edits_survive_sync_without_duplicates_or_losing_other_auto_blocks(self):
        self.add_unrelated_gps_period()
        self.sync()
        original = self.conn.execute(
            """
            SELECT id, start_time, end_time
            FROM activity_blocks
            WHERE is_manual = 0 AND start_time = '2026-12-08 21:00:00'
            """
        ).fetchone()
        block_id = original["id"]
        original_start, original_end = original["start_time"], original["end_time"]

        first_edit = update_activity_block(
            block_id, "Stationary", "22:00", "22:05", conn=self.conn
        )
        self.assertTrue(first_edit["ok"], first_edit)
        first_sync = self.sync()

        manual = self.conn.execute(
            "SELECT * FROM activity_blocks WHERE id = ?", (block_id,)
        ).fetchone()
        self.assertEqual(manual["id"], block_id)
        self.assertEqual(manual["category"], "Stationary")
        self.assertEqual(manual["start_time"], "2026-12-08 22:00:00")
        self.assertEqual(manual["end_time"], "2026-12-08 22:05:00")
        self.assertEqual(manual["original_start_time"], original_start)
        self.assertEqual(manual["original_end_time"], original_end)

        rows = self.conn.execute(
            "SELECT * FROM activity_blocks WHERE activity_date = ? ORDER BY start_time, id",
            (TEST_DATE.isoformat(),),
        ).fetchall()
        self.assertFalse(any(
            row["id"] != block_id
            and row["start_time"] == original_start
            and row["end_time"] == original_end
            for row in rows
        ))
        self.assertTrue(any(
            not row["is_manual"]
            and row["start_time"] == "2026-12-08 19:00:00"
            and row["end_time"] == "2026-12-08 19:05:00"
            for row in rows
        ))

        count_after_first_sync = len(rows)
        second_sync = self.sync()
        self.assertEqual(second_sync["inserted_count"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM activity_blocks").fetchone()[0],
            count_after_first_sync,
        )
        self.assertEqual(first_sync["preserved_manual_count"], 1)

        second_edit = update_activity_block(
            block_id, "Moving", "22:10", "22:15", conn=self.conn
        )
        self.assertTrue(second_edit["ok"], second_edit)
        self.assertEqual(second_edit["block"]["id"], block_id)
        self.sync()

        manual_after_second_edit = self.conn.execute(
            "SELECT * FROM activity_blocks WHERE id = ?", (block_id,)
        ).fetchone()
        self.assertEqual(manual_after_second_edit["category"], "Moving")
        self.assertEqual(manual_after_second_edit["start_time"], "2026-12-08 22:10:00")
        self.assertEqual(manual_after_second_edit["end_time"], "2026-12-08 22:15:00")
        self.assertEqual(manual_after_second_edit["original_start_time"], original_start)
        self.assertEqual(manual_after_second_edit["original_end_time"], original_end)
        self.sync()
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM activity_blocks").fetchone()[0],
            count_after_first_sync,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM activity_blocks WHERE start_time = ? AND end_time = ?",
                (original_start, original_end),
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM activity_blocks WHERE start_time = '2026-12-08 19:00:00' "
                "AND end_time = '2026-12-08 19:05:00' AND is_manual = 0"
            ).fetchone()[0],
            1,
        )

    def test_valid_category_and_time_correction_recalculates_metrics(self):
        self.sync()
        block_id = self.conn.execute(
            "SELECT id FROM activity_blocks WHERE is_manual = 0"
        ).fetchone()[0]

        result = update_activity_block(
            block_id, "Stationary", "21:00", "21:30", conn=self.conn
        )

        self.assertTrue(result["ok"], result)
        block = result["block"]
        self.assertEqual(block["category"], "Stationary")
        self.assertEqual(block["start_time_short"], "21:00")
        self.assertEqual(block["end_time_short"], "21:30")
        self.assertEqual(block["duration_minutes"], 30.0)
        self.assertEqual(block["pm25"], 30.0)
        self.assertEqual(block["exposure_proxy"], 15.0)
        self.assertTrue(block["is_manual"])

    def test_invalid_category_and_time_ranges_are_rejected_without_changes(self):
        self.sync()
        block_id = self.conn.execute(
            "SELECT id FROM activity_blocks WHERE is_manual = 0"
        ).fetchone()[0]
        original = tuple(self.conn.execute(
            "SELECT category, start_time, end_time, is_manual FROM activity_blocks WHERE id = ?",
            (block_id,),
        ).fetchone())

        invalid_category = update_activity_block(
            block_id, "Driving", "21:00", "21:05", conn=self.conn
        )
        backwards = update_activity_block(
            block_id, "Stationary", "21:10", "21:05", conn=self.conn
        )
        malformed = update_activity_block(
            block_id, "Stationary", "not-a-time", "21:05", conn=self.conn
        )
        current = tuple(self.conn.execute(
            "SELECT category, start_time, end_time, is_manual FROM activity_blocks WHERE id = ?",
            (block_id,),
        ).fetchone())

        self.assertFalse(invalid_category["ok"])
        self.assertFalse(backwards["ok"])
        self.assertFalse(malformed["ok"])
        self.assertEqual(current, original)

    def test_overlapping_correction_is_rejected(self):
        self.sync()
        block_id = self.conn.execute(
            "SELECT id FROM activity_blocks WHERE is_manual = 0"
        ).fetchone()[0]
        other_id = add_saved_block(
            self.conn, "2026-12-08 21:10:00", "2026-12-08 21:20:00"
        )

        result = update_activity_block(
            block_id, "Stationary", "21:05", "21:15", conn=self.conn
        )

        self.assertFalse(result["ok"])
        self.assertIn(str(other_id), result["error"])
        unchanged = self.conn.execute(
            "SELECT start_time, end_time, is_manual FROM activity_blocks WHERE id = ?",
            (block_id,),
        ).fetchone()
        self.assertEqual(unchanged["start_time"], "2026-12-08 21:00:00")
        self.assertEqual(unchanged["end_time"], "2026-12-08 21:05:00")
        self.assertFalse(bool(unchanged["is_manual"]))

    def test_sync_preserves_manual_correction_and_clips_generated_overlap(self):
        self.sync()
        block_id = self.conn.execute(
            "SELECT id FROM activity_blocks WHERE is_manual = 0"
        ).fetchone()[0]
        corrected = update_activity_block(
            block_id, "Stationary", "21:01", "21:04", conn=self.conn
        )
        self.assertTrue(corrected["ok"], corrected)

        self.sync()
        blocks = self.conn.execute(
            "SELECT * FROM activity_blocks WHERE activity_date = ? ORDER BY start_time",
            (TEST_DATE.isoformat(),),
        ).fetchall()

        manual = [b for b in blocks if b["is_manual"]]
        self.assertEqual(len(manual), 1)
        self.assertEqual(manual[0]["id"], block_id)
        self.assertEqual(manual[0]["category"], "Stationary")
        for left, right in zip(blocks, blocks[1:]):
            self.assertLessEqual(left["end_time"], right["start_time"])


if __name__ == "__main__":
    unittest.main()
