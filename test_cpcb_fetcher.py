"""Isolated tests for CPCB fetching and environmental-reading persistence."""

import sqlite3
import unittest
from unittest.mock import patch

import cpcb_fetcher


class TrackedConnection:
    def __init__(self, connection, fail_commit=False):
        self.connection = connection
        self.closed = False
        self.rollback_count = 0
        self.commit_count = 0
        self.fail_commit = fail_commit
        self.saved_rows = None

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def close(self):
        try:
            self.saved_rows = self.connection.execute(
                "SELECT timestamp, station_id, pm25, temperature, humidity, wind_speed, wind_direction "
                "FROM environmental_readings"
            ).fetchall()
        except sqlite3.Error:
            self.saved_rows = None
        self.closed = True
        self.connection.close()

    def rollback(self):
        self.rollback_count += 1
        self.connection.rollback()

    def commit(self):
        self.commit_count += 1
        if self.fail_commit:
            raise sqlite3.OperationalError("simulated commit failure")
        self.connection.commit()


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def make_station_connection():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE stations (
            station_id TEXT, station_name TEXT, latitude REAL, longitude REAL,
            cpcb_site_code TEXT
        )
        """
    )
    conn.execute("INSERT INTO stations VALUES ('TEST', 'Test Station', 12.0, 77.0, 'test_site')")
    conn.commit()
    return TrackedConnection(conn)


def make_readings_connection(insert_trigger=False):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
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
    if insert_trigger:
        conn.execute(
            """
            CREATE TRIGGER fail_reading_insert BEFORE INSERT ON environmental_readings
            BEGIN SELECT RAISE(ABORT, 'simulated insert failure'); END
            """
        )
    conn.commit()
    return TrackedConnection(conn)


class TestCpcbPersistence(unittest.TestCase):
    def setUp(self):
        self.station_conn = make_station_connection()
        self.persist_conn = None
        self.connections = [self.station_conn]
        self.connection_call_count = 0

    def tearDown(self):
        for conn in self.connections:
            if not conn.closed:
                conn.close()

    def run_fetcher(self, insert_trigger=False, fail_commit=False):
        self.persist_conn = make_readings_connection(insert_trigger=insert_trigger)
        self.persist_conn.fail_commit = fail_commit

        def tracked_factory():
            self.connection_call_count += 1
            if self.connection_call_count == 1:
                return self.station_conn
            conn = self.persist_conn
            if conn not in self.connections:
                self.connections.append(conn)
            return conn

        def mocked_get(url, **kwargs):
            # The station-list read connection must already be closed, and the
            # persistence connection must not be opened until all API calls end.
            self.assertTrue(self.station_conn.closed)
            self.assertEqual(len(self.connections), 1)
            if "air-quality" in url:
                return FakeResponse({"current": {"time": "2026-12-08T21:15", "pm2_5": 12.5}})
            return FakeResponse({"current": {
                "temperature_2m": 21.0,
                "relative_humidity_2m": 60,
                "wind_speed_10m": 1.5,
                "wind_direction_10m": 180,
            }})

        with patch.object(cpcb_fetcher, "initialize_database"), \
             patch.object(cpcb_fetcher, "get_connection", side_effect=tracked_factory), \
             patch.object(cpcb_fetcher.requests, "get", side_effect=mocked_get) as request_mock:
            result = cpcb_fetcher.fetch_and_store_all_stations()
        return result, request_mock.call_count

    def test_network_calls_finish_before_persistence_connection_and_readings_are_saved(self):
        result, request_count = self.run_fetcher()

        self.assertEqual(request_count, 2)
        self.assertEqual(len(self.connections), 2)
        self.assertTrue(self.station_conn.closed)
        self.assertTrue(self.persist_conn.closed)
        self.assertEqual(self.persist_conn.commit_count, 1)
        self.assertEqual(self.persist_conn.rollback_count, 0)
        self.assertEqual(result[0]["timestamp"], "2026-12-08 21:00:00")
        self.assertEqual(result[0]["pm25"], 12.5)
        self.assertTrue(result[0]["inserted"])
        self.assertEqual(len(self.persist_conn.saved_rows), 1)
        self.assertEqual(tuple(self.persist_conn.saved_rows[0]), (
            "2026-12-08 21:00:00", "TEST", 12.5, 21.0, 60.0, 1.5, 180.0
        ))

    def test_failed_insert_rolls_back_and_closes_connection(self):
        result, _ = self.run_fetcher(insert_trigger=True)

        self.assertTrue(self.persist_conn.closed)
        self.assertEqual(self.persist_conn.rollback_count, 1)
        self.assertEqual(self.persist_conn.saved_rows, [])
        self.assertFalse(result[0]["inserted"])
        self.assertTrue(result[0]["station_name"].startswith("ERROR:"))

    def test_failed_commit_rolls_back_and_closes_connection(self):
        result, _ = self.run_fetcher(fail_commit=True)

        self.assertTrue(self.persist_conn.closed)
        self.assertEqual(self.persist_conn.commit_count, 1)
        self.assertEqual(self.persist_conn.rollback_count, 1)
        self.assertEqual(self.persist_conn.saved_rows, [])
        self.assertFalse(result[0]["inserted"])
        self.assertTrue(result[0]["station_name"].startswith("ERROR:"))


if __name__ == "__main__":
    unittest.main()
