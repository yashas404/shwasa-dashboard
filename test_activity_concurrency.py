"""File-backed SQLite concurrency tests. Every test uses a disposable database."""

import sqlite3
import os
import tempfile
import threading
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import activity_service
import cpcb_fetcher
import database


TEST_DATE = date(2026, 12, 8)


class TemporaryDatabase:
    def __enter__(self):
        descriptor, path = tempfile.mkstemp(
            prefix=".shwasa-concurrency-", suffix=".db", dir=Path(__file__).parent
        )
        os.close(descriptor)
        self.path = Path(path)
        self.db_patch = patch.object(database, "DB_PATH", self.path)
        self.db_patch.start()
        database.initialize_database()
        self._seed()
        return self

    def _seed(self):
        conn = database.get_connection()
        try:
            conn.execute(
                "INSERT INTO stations VALUES (?, ?, ?, ?, ?, ?)",
                ("TEST", "Synthetic", 12.92, 77.50, "test", "synthetic"),
            )
            conn.execute(
                "INSERT INTO environmental_readings (timestamp, station_id, pm25) VALUES (?, ?, ?)",
                ("2026-12-08 20:00:00", "TEST", 30.0),
            )
            conn.executemany(
                "INSERT INTO location_records (timestamp, latitude, longitude) VALUES (?, ?, ?)",
                [
                    ("2026-12-08T14:30:00+00:00", 12.92, 77.50),
                    ("2026-12-08T14:35:00+00:00", 12.92, 77.50),
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def __exit__(self, exc_type, exc_value, traceback):
        self.db_patch.stop()
        self.path.unlink(missing_ok=True)


class TestActivitySqliteConcurrency(unittest.TestCase):
    def run_concurrent(self, operations):
        barrier = threading.Barrier(len(operations))
        errors = []
        results = {}

        def run(name, operation):
            conn = database.get_connection(timeout=1.0)
            try:
                barrier.wait(timeout=2.0)
                results[name] = operation(conn)
            except BaseException as exc:
                errors.append((name, exc))
            finally:
                conn.close()

        threads = [threading.Thread(target=run, args=item) for item in operations]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)
        self.assertFalse(any(thread.is_alive() for thread in threads), "worker hung")
        self.assertEqual(errors, [])
        return results

    def test_concurrent_gps_environment_activity_sync_and_manual_correction(self):
        with TemporaryDatabase():
            conn = database.get_connection()
            try:
                initial = activity_service.sync_today_activity_blocks_to_db(
                    conn=conn, target_date_ist=TEST_DATE
                )
                self.assertEqual(initial["inserted_count"], 1)
                block_id = conn.execute(
                    "SELECT id FROM activity_blocks WHERE is_manual = 0"
                ).fetchone()[0]
            finally:
                conn.close()

            def add_gps(conn):
                conn.executemany(
                    "INSERT INTO location_records (timestamp, latitude, longitude) VALUES (?, ?, ?)",
                    [
                        ("2026-12-08T14:40:00+00:00", 12.92, 77.50),
                        ("2026-12-08T14:45:00+00:00", 12.92, 77.50),
                    ],
                )
                conn.commit()
                return True

            def add_environment(conn):
                inserted = cpcb_fetcher.store_environmental_reading(
                    conn,
                    "TEST",
                    {"timestamp": "2026-12-08 21:00:00", "pm25": 32.0},
                    {"temperature": 20.0, "humidity": 50.0,
                     "wind_speed": 1.0, "wind_direction": 180.0},
                )
                conn.commit()
                return inserted

            def sync(conn):
                return activity_service.sync_today_activity_blocks_to_db(
                    conn=conn, target_date_ist=TEST_DATE
                )

            def correct(conn):
                return activity_service.update_activity_block(
                    block_id, "Stationary", "20:00", "20:05", conn=conn
                )

            results = self.run_concurrent([
                ("gps", add_gps),
                ("environment", add_environment),
                ("sync", sync),
                ("correction", correct),
            ])
            self.assertTrue(results["environment"])
            self.assertTrue(results["correction"]["ok"], results["correction"])

            check = database.get_connection()
            try:
                manual = check.execute(
                    "SELECT * FROM activity_blocks WHERE id = ?", (block_id,)
                ).fetchone()
                self.assertEqual(check.execute("SELECT COUNT(*) FROM location_records").fetchone()[0], 4)
                self.assertEqual(check.execute(
                    "SELECT COUNT(*) FROM environmental_readings WHERE timestamp = '2026-12-08 21:00:00'"
                ).fetchone()[0], 1)
                self.assertEqual(manual["category"], "Stationary")
                self.assertEqual(manual["start_time"], "2026-12-08 20:00:00")
                self.assertEqual(manual["end_time"], "2026-12-08 20:05:00")
                self.assertTrue(manual["is_manual"])
                duplicates = check.execute(
                    "SELECT COUNT(*) FROM activity_blocks WHERE start_time = ? AND end_time = ?",
                    (manual["start_time"], manual["end_time"]),
                ).fetchone()[0]
                self.assertEqual(duplicates, 1)
            finally:
                check.close()

    def test_short_transient_lock_is_retried_without_losing_correction(self):
        with TemporaryDatabase():
            setup = database.get_connection()
            initial = activity_service.sync_today_activity_blocks_to_db(
                conn=setup, target_date_ist=TEST_DATE
            )
            block_id = setup.execute(
                "SELECT id FROM activity_blocks WHERE is_manual = 0"
            ).fetchone()[0]
            setup.close()

            writer_locked = threading.Event()
            def hold_writer_briefly():
                writer = database.get_connection(timeout=0.2)
                writer.execute("BEGIN IMMEDIATE")
                writer_locked.set()
                time.sleep(0.06)
                writer.commit()
                writer.close()

            release = threading.Thread(target=hold_writer_briefly)
            release.start()
            self.assertTrue(writer_locked.wait(timeout=1.0))
            contender = database.get_connection(timeout=0.03)
            try:
                result = activity_service.update_activity_block(
                    block_id, "Moving", "20:00", "20:05", conn=contender
                )
            finally:
                contender.close()
            release.join(timeout=1.0)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["block"]["category"], "Moving")

    def test_concurrent_duplicate_gps_and_environment_inserts_are_idempotent(self):
        with TemporaryDatabase():
            def insert_gps(conn):
                inserted = database.insert_location_record_if_new(
                    conn, "2026-12-08T14:50:00+00:00", 12.92, 77.50
                )
                conn.commit()
                return inserted

            def insert_environment(conn):
                inserted = cpcb_fetcher.store_environmental_reading(
                    conn,
                    "TEST",
                    {"timestamp": "2026-12-08 22:00:00", "pm25": 25.0},
                    {"temperature": None, "humidity": None,
                     "wind_speed": None, "wind_direction": None},
                )
                conn.commit()
                return inserted

            results = self.run_concurrent([
                ("gps_first", insert_gps),
                ("gps_second", insert_gps),
                ("environment_first", insert_environment),
                ("environment_second", insert_environment),
            ])
            self.assertEqual(sum((results["gps_first"], results["gps_second"])), 1)
            self.assertEqual(sum((results["environment_first"], results["environment_second"])), 1)

            check = database.get_connection()
            try:
                gps_count = check.execute(
                    "SELECT COUNT(*) FROM location_records WHERE timestamp = ?",
                    ("2026-12-08T14:50:00+00:00",),
                ).fetchone()[0]
                env_count = check.execute(
                    "SELECT COUNT(*) FROM environmental_readings WHERE station_id = 'TEST' AND timestamp = '2026-12-08 22:00:00'"
                ).fetchone()[0]
                self.assertEqual(gps_count, 1)
                self.assertEqual(env_count, 1)
            finally:
                check.close()

    def test_expired_lock_is_reported_and_correction_remains_unchanged(self):
        with TemporaryDatabase():
            setup = database.get_connection()
            activity_service.sync_today_activity_blocks_to_db(
                conn=setup, target_date_ist=TEST_DATE
            )
            block_id = setup.execute(
                "SELECT id FROM activity_blocks WHERE is_manual = 0"
            ).fetchone()[0]
            setup.close()

            locker = database.get_connection()
            locker.execute("BEGIN IMMEDIATE")
            contender = database.get_connection(timeout=0.01)
            try:
                started = time.monotonic()
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    activity_service.update_activity_block(
                        block_id, "Stationary", "20:00", "20:05", conn=contender
                    )
                elapsed = time.monotonic() - started
            finally:
                contender.close()
                locker.rollback()
                locker.close()
            self.assertLess(elapsed, 1.5)
            check = database.get_connection()
            try:
                row = check.execute(
                    "SELECT category, is_manual FROM activity_blocks WHERE id = ?",
                    (block_id,),
                ).fetchone()
                self.assertEqual(row["category"], "Location tracked")
                self.assertFalse(row["is_manual"])
            finally:
                check.close()


if __name__ == "__main__":
    unittest.main()
