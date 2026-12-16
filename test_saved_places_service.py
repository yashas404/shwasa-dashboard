"""Saved Places, accuracy migration and geofence tests on isolated databases."""

import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import database
from saved_places_service import (
    CurrentGpsFixError,
    DuplicateSavedPlaceError,
    OTHER_SAVED_LOCATION,
    PLACE_CATEGORIES,
    UNCLASSIFIED,
    create_saved_place,
    create_saved_place_from_gps_fix,
    delete_all_saved_location_data,
    delete_saved_place,
    ensure_saved_places_schema,
    get_classification_enabled,
    get_saved_place,
    get_saved_places,
    match_gps_to_saved_places,
    set_classification_enabled,
    update_saved_place,
    validate_current_gps_fix,
)


def make_saved_places_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE location_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
            latitude REAL NOT NULL, longitude REAL NOT NULL, accuracy_m REAL
        )"""
    )
    conn.execute("CREATE TABLE activity_blocks (id INTEGER PRIMARY KEY, start_time TEXT)")
    ensure_saved_places_schema(conn.cursor())
    conn.commit()
    return conn


class TestSavedPlacesCrud(unittest.TestCase):
    def setUp(self):
        self.conn = make_saved_places_db()

    def tearDown(self):
        self.conn.close()

    def test_create_retrieve_edit_and_delete_saved_place(self):
        self.assertEqual(PLACE_CATEGORIES, ("Home", "College", "Workplace", "Other"))
        place = create_saved_place("My home", "Home", 12.0, 77.0, 125, conn=self.conn)
        self.assertEqual(place["name"], "My home")
        self.assertEqual(place["radius_m"], 125.0)
        self.assertEqual(get_saved_place(place["id"], conn=self.conn), place)
        self.assertEqual([p["id"] for p in get_saved_places(conn=self.conn)], [place["id"]])

        edited = update_saved_place(
            place["id"], "Campus", "College", 13.0, 78.0, 300, conn=self.conn
        )
        self.assertEqual(edited["name"], "Campus")
        self.assertEqual(edited["category"], "College")
        self.assertEqual(edited["latitude"], 13.0)
        self.assertEqual(edited["radius_m"], 300.0)
        self.assertTrue(delete_saved_place(place["id"], conn=self.conn))
        self.assertFalse(delete_saved_place(place["id"], conn=self.conn))
        self.assertEqual(get_saved_places(conn=self.conn), [])

    def test_place_validation_rejects_invalid_categories_coordinates_and_radius(self):
        for args in (
            ("", "Home", 12, 77, 100),
            ("Place", "Unknown", 12, 77, 100),
            ("Place", "Home", 91, 77, 100),
            ("Place", "Home", 12, 181, 100),
            ("Place", "Home", 12, 77, 1),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                create_saved_place(*args, conn=self.conn)
        self.assertEqual(get_saved_places(conn=self.conn), [])

    def test_classification_preference_defaults_off_and_can_be_toggled(self):
        self.assertFalse(get_classification_enabled(conn=self.conn))
        set_classification_enabled(True, conn=self.conn)
        self.assertTrue(get_classification_enabled(conn=self.conn))
        set_classification_enabled(False, conn=self.conn)
        self.assertFalse(get_classification_enabled(conn=self.conn))

    def test_current_gps_save_uses_fix_coordinates_and_requires_confirmation(self):
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        fix = {
            "latitude": 12.345,
            "longitude": 77.654,
            "accuracy_m": 8.0,
            "timestamp": now.isoformat(),
        }
        with self.assertRaises(CurrentGpsFixError):
            create_saved_place_from_gps_fix(
                "Campus", "College", 150, fix, confirmed=False, now=now, conn=self.conn
            )
        place = create_saved_place_from_gps_fix(
            "Campus", "College", 150, fix, confirmed=True, now=now, conn=self.conn
        )
        self.assertEqual(place["latitude"], 12.345)
        self.assertEqual(place["longitude"], 77.654)
        self.assertEqual(place["radius_m"], 150.0)

    def test_duplicate_saved_places_are_rejected_instead_of_inserted(self):
        first = create_saved_place("Home", "Home", 12.0, 77.0, 150, conn=self.conn)
        with self.assertRaises(DuplicateSavedPlaceError) as raised:
            create_saved_place("My other home", "Home", 12.00001, 77.0, 150, conn=self.conn)
        self.assertEqual(raised.exception.existing_place["id"], first["id"])
        self.assertEqual(len(get_saved_places(conn=self.conn)), 1)

    def test_current_gps_validation_rejects_missing_stale_and_inaccurate_fixes(self):
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        good = {
            "latitude": 12.0, "longitude": 77.0, "accuracy_m": 15,
            "timestamp": now.isoformat(),
        }
        self.assertTrue(validate_current_gps_fix(good, now=now)["ok"])
        self.assertIn("No recent", validate_current_gps_fix(None, now=now)["reason"])
        stale = {**good, "timestamp": (now - timedelta(minutes=16)).isoformat()}
        self.assertIn("15 minutes", validate_current_gps_fix(stale, now=now)["reason"])
        inaccurate = {**good, "accuracy_m": 101}
        self.assertIn("accuracy is too low", validate_current_gps_fix(inaccurate, now=now)["reason"])

    def test_failed_location_cleanup_rolls_back_all_deletions_and_keeps_setting(self):
        place = create_saved_place("Home", "Home", 12, 77, conn=self.conn)
        self.conn.execute(
            "INSERT INTO location_records (timestamp, latitude, longitude, accuracy_m) "
            "VALUES ('2026-01-01T00:00:00Z', 12, 77, NULL)"
        )
        self.conn.execute("INSERT INTO activity_blocks VALUES (1, '2026-01-01 00:00:00')")
        set_classification_enabled(True, conn=self.conn)
        self.conn.execute(
            """CREATE TRIGGER reject_activity_delete BEFORE DELETE ON activity_blocks
               BEGIN SELECT RAISE(ABORT, 'synthetic delete failure'); END"""
        )
        self.conn.commit()

        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic delete failure"):
            delete_all_saved_location_data(conn=self.conn)

        self.assertEqual(len(get_saved_places(conn=self.conn)), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM location_records").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM activity_blocks").fetchone()[0], 1)
        self.assertTrue(get_classification_enabled(conn=self.conn))


class TestSavedPlacesGeofencing(unittest.TestCase):
    def setUp(self):
        self.place = {
            "id": 1, "name": "Home", "category": "Home",
            "latitude": 12.0, "longitude": 77.0, "radius_m": 100.0,
        }

    def match(self, longitude=77.0, accuracy=8.0, places=None, enabled=True):
        return match_gps_to_saved_places(
            12.0, longitude, accuracy,
            [self.place] if places is None else places,
            enabled=enabled,
        )

    def test_accurate_fix_inside_user_defined_geofence_matches(self):
        result = self.match()
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["category"], "Home")
        self.assertEqual(result["place_id"], 1)

    def test_low_accuracy_fix_is_unclassified(self):
        result = self.match(accuracy=150.0)
        self.assertEqual(result["category"], UNCLASSIFIED)
        self.assertEqual(result["reason"], "accuracy_too_low")

    def test_missing_historical_accuracy_is_uncertain(self):
        result = self.match(accuracy=None)
        self.assertEqual(result["category"], UNCLASSIFIED)
        self.assertEqual(result["reason"], "accuracy_missing")

    def test_boundary_uncertainty_is_not_forced_into_or_out_of_place(self):
        # ~100 m east of the centre; the reported error circle crosses the boundary.
        result = self.match(longitude=77.0010, accuracy=10.0)
        self.assertEqual(result["category"], UNCLASSIFIED)
        self.assertEqual(result["reason"], "ambiguous_geofence")

    def test_overlapping_saved_geofences_are_ambiguous(self):
        second = {**self.place, "id": 2, "name": "College", "category": "College",
                  "longitude": 77.0005}
        result = self.match(longitude=77.00025, accuracy=5.0, places=[self.place, second])
        self.assertEqual(result["category"], UNCLASSIFIED)
        self.assertEqual(result["reason"], "ambiguous_geofence")

    def test_disabled_classification_returns_disabled_without_a_match(self):
        result = self.match(enabled=False)
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(result["category"], UNCLASSIFIED)
        self.assertEqual(result["place_id"], None)

    def test_other_category_maps_to_other_saved_location(self):
        other = {**self.place, "category": "Other", "name": "Library"}
        result = self.match(places=[other])
        self.assertEqual(result["category"], OTHER_SAVED_LOCATION)


class TestSavedPlacesMigrationAndConcurrency(unittest.TestCase):
    def test_saved_place_persists_after_connection_and_dashboard_restart(self):
        descriptor, filename = tempfile.mkstemp(
            prefix=".saved-places-restart-", suffix=".db", dir=Path(__file__).parent
        )
        os.close(descriptor)
        path = Path(filename)
        db_patch = patch.object(database, "DB_PATH", path)
        db_patch.start()
        try:
            database.initialize_database()
            first_connection = database.get_connection()
            place = create_saved_place(
                "Home", "Home", 12.0, 77.0, 150, conn=first_connection
            )
            first_connection.close()

            reopened_connection = database.get_connection()
            try:
                restored = get_saved_place(place["id"], conn=reopened_connection)
                self.assertEqual(restored["name"], "Home")
                self.assertEqual(restored["latitude"], 12.0)
                self.assertEqual(restored["radius_m"], 150.0)
            finally:
                reopened_connection.close()
        finally:
            db_patch.stop()
            path.unlink(missing_ok=True)

    def test_initialization_adds_nullable_accuracy_without_changing_legacy_gps_rows(self):
        descriptor, filename = tempfile.mkstemp(
            prefix=".saved-places-migration-", suffix=".db", dir=Path(__file__).parent
        )
        os.close(descriptor)
        path = Path(filename)
        try:
            legacy = sqlite3.connect(path)
            legacy.execute(
                """CREATE TABLE location_records (
                    id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL,
                    latitude REAL NOT NULL, longitude REAL NOT NULL
                )"""
            )
            legacy.execute(
                "INSERT INTO location_records VALUES (7, '2026-01-01T00:00:00Z', 12.5, 77.5)"
            )
            legacy.commit()
            legacy.close()

            with patch.object(database, "DB_PATH", path):
                database.initialize_database()
                conn = database.get_connection()
                try:
                    row = conn.execute("SELECT * FROM location_records WHERE id = 7").fetchone()
                    self.assertEqual(row["latitude"], 12.5)
                    self.assertEqual(row["longitude"], 77.5)
                    self.assertIsNone(row["accuracy_m"])
                    self.assertFalse(get_classification_enabled(conn=conn))
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM saved_places").fetchone()[0], 0)
                finally:
                    conn.close()
        finally:
            path.unlink(missing_ok=True)

    def test_gps_insert_stores_validated_accuracy(self):
        conn = make_saved_places_db()
        try:
            self.assertTrue(database.insert_location_record_if_new(
                conn, "2026-01-01T00:00:00Z", 12, 77, accuracy_m=6.5
            ))
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT accuracy_m FROM location_records").fetchone()[0], 6.5
            )
            with self.assertRaises(ValueError):
                database.insert_location_record_if_new(
                    conn, "2026-01-01T00:05:00Z", 12, 77, accuracy_m=float("nan")
                )
        finally:
            conn.close()

    def test_independent_connections_can_create_places_without_losing_rows(self):
        descriptor, filename = tempfile.mkstemp(
            prefix=".saved-places-concurrency-", suffix=".db", dir=Path(__file__).parent
        )
        os.close(descriptor)
        path = Path(filename)
        db_patch = patch.object(database, "DB_PATH", path)
        db_patch.start()
        try:
            database.initialize_database()
            barrier = threading.Barrier(2)
            errors = []

            def add(name, longitude):
                conn = database.get_connection(timeout=1.0)
                try:
                    barrier.wait(timeout=2)
                    create_saved_place(name, "Other", 12, longitude, 100, conn=conn)
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    conn.close()

            threads = [
                threading.Thread(target=add, args=("Place A", 77.0)),
                threading.Thread(target=add, args=("Place B", 77.1)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)
            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            conn = database.get_connection()
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM saved_places").fetchone()[0], 2)
            finally:
                conn.close()
        finally:
            db_patch.stop()
            path.unlink(missing_ok=True)

    def test_persistent_writer_lock_is_reported_without_partial_place_creation(self):
        descriptor, filename = tempfile.mkstemp(
            prefix=".saved-places-lock-", suffix=".db", dir=Path(__file__).parent
        )
        os.close(descriptor)
        path = Path(filename)
        db_patch = patch.object(database, "DB_PATH", path)
        db_patch.start()
        try:
            database.initialize_database()
            locker = database.get_connection()
            locker.execute("BEGIN IMMEDIATE")
            contender = database.get_connection(timeout=0.01)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    create_saved_place(
                        "Temporary", "Other", 12, 77, 100, conn=contender
                    )
            finally:
                contender.close()
                locker.rollback()
                locker.close()
            check = database.get_connection()
            try:
                self.assertEqual(check.execute("SELECT COUNT(*) FROM saved_places").fetchone()[0], 0)
            finally:
                check.close()
        finally:
            db_patch.stop()
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
