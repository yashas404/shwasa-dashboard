"""SQLite connection and initialization tests using isolated databases only."""

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import database


class TemporaryDatabasePath:
    """Create a disposable database file directly under the writable workspace."""
    def __enter__(self):
        file_descriptor, self.path = tempfile.mkstemp(
            prefix=".sqlite-test-", suffix=".db", dir=Path(__file__).parent
        )
        os.close(file_descriptor)
        return Path(self.path)

    def __exit__(self, exc_type, exc_value, traceback):
        Path(self.path).unlink(missing_ok=True)


class FailingStationsCursor:
    def __init__(self, cursor):
        self.cursor = cursor

    def execute(self, *args, **kwargs):
        return self.cursor.execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        raise sqlite3.OperationalError("simulated station seed failure")


class InitializationFailureConnection:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.rollback_count = 0
        self.closed = False

    def cursor(self):
        return FailingStationsCursor(self.connection.cursor())

    def rollback(self):
        self.rollback_count += 1
        self.connection.rollback()

    def close(self):
        self.closed = True
        self.connection.close()


class TestDatabaseConnectionHandling(unittest.TestCase):
    def test_configured_timeout_is_applied_to_sqlite_connection(self):
        with TemporaryDatabasePath() as db_path:
            with patch.object(database, "DB_PATH", db_path):
                default_conn = database.get_connection()
                try:
                    actual_default_ms = default_conn.execute(
                        "PRAGMA busy_timeout"
                    ).fetchone()[0]
                    self.assertEqual(
                        actual_default_ms,
                        int(database.DEFAULT_SQLITE_TIMEOUT_SECONDS * 1000),
                    )
                    self.assertIsInstance(default_conn.execute(
                        "SELECT 1"
                    ).fetchone(), sqlite3.Row)
                finally:
                    default_conn.close()

                custom_conn = database.get_connection(timeout=1.25)
                try:
                    self.assertEqual(
                        custom_conn.execute("PRAGMA busy_timeout").fetchone()[0],
                        1250,
                    )
                finally:
                    custom_conn.close()

    def test_waiting_writer_proceeds_after_first_writer_commits(self):
        with TemporaryDatabasePath() as db_path:
            with patch.object(database, "DB_PATH", db_path):
                first = database.get_connection(timeout=2.0)
                first.execute("CREATE TABLE writes (value TEXT)")
                first.commit()
                first.execute("INSERT INTO writes VALUES ('first')")

                write_started = threading.Event()
                outcome = {}

                def second_writer():
                    conn = database.get_connection(timeout=2.0)
                    try:
                        write_started.set()
                        conn.execute("INSERT INTO writes VALUES ('second')")
                        conn.commit()
                        outcome["ok"] = True
                    except Exception as exc:  # surfaced as an assertion below
                        outcome["error"] = exc
                    finally:
                        conn.close()

                worker = threading.Thread(target=second_writer)
                worker.start()
                self.assertTrue(write_started.wait(timeout=1.0))
                time.sleep(0.1)
                first.commit()
                worker.join(timeout=3.0)
                first.close()

                self.assertFalse(worker.is_alive())
                self.assertTrue(outcome.get("ok"), outcome.get("error"))
                check = database.get_connection(timeout=1.0)
                try:
                    values = [r[0] for r in check.execute(
                        "SELECT value FROM writes ORDER BY rowid"
                    ).fetchall()]
                finally:
                    check.close()
                self.assertEqual(values, ["first", "second"])

    def test_initialize_database_rolls_back_and_closes_on_failure(self):
        conn = InitializationFailureConnection()
        with patch.object(database, "get_connection", return_value=conn):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "simulated station seed failure"
            ):
                database.initialize_database()

        self.assertEqual(conn.rollback_count, 1)
        self.assertTrue(conn.closed)


if __name__ == "__main__":
    unittest.main()
