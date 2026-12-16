
import sqlite3
import os
from pathlib import Path

# Keep the database in the same folder as this file
DB_PATH = Path(os.environ.get("SHWASA_DB_PATH", str(Path(__file__).parent / "shwasa.db")))
DEFAULT_SQLITE_TIMEOUT_SECONDS = 15.0


def get_connection(timeout: float = DEFAULT_SQLITE_TIMEOUT_SECONDS):
    conn = sqlite3.connect(DB_PATH, timeout=timeout)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_location_records_schema(cursor):
    """Create or non-destructively migrate GPS history columns during initialization."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS location_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            accuracy_m REAL
        )
    """)
    columns = {row[1] for row in cursor.execute("PRAGMA table_info(location_records)").fetchall()}
    if "accuracy_m" not in columns:
        cursor.execute("ALTER TABLE location_records ADD COLUMN accuracy_m REAL")


def insert_location_record_if_new(
    conn, timestamp: str, latitude: float, longitude: float, accuracy_m: float | None = None
) -> bool:
    """Insert a GPS sample once, serializing the check/insert across connections."""
    if accuracy_m is not None:
        accuracy_m = float(accuracy_m)
        if not 0 < accuracy_m < float("inf"):
            raise ValueError("GPS accuracy must be finite and greater than zero.")
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    exists = conn.execute(
        "SELECT 1 FROM location_records WHERE timestamp = ? LIMIT 1",
        (timestamp,),
    ).fetchone()
    if exists:
        if accuracy_m is not None:
            conn.execute(
                "UPDATE location_records SET accuracy_m = ? "
                "WHERE timestamp = ? AND accuracy_m IS NULL",
                (accuracy_m, timestamp),
            )
        return False
    conn.execute(
        "INSERT INTO location_records (timestamp, latitude, longitude, accuracy_m) VALUES (?, ?, ?, ?)",
        (timestamp, latitude, longitude, accuracy_m),
    )
    return True


def ensure_activity_blocks_schema(cursor):
    """Create `activity_blocks` if missing and non-destructively add extended columns."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS activity_blocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    """)

    existing_cols = {
        row[1] for row in cursor.execute("PRAGMA table_info(activity_blocks)").fetchall()
    }
    extra_activity_cols = {
        "block_type": "TEXT",
        "station_id": "TEXT",
        "station_name": "TEXT",
        "match_status": "TEXT",
        "match_type": "TEXT",
        "is_manual": "INTEGER NOT NULL DEFAULT 0",
        "activity_date": "TEXT",
        "updated_at": "TEXT",
        "original_start_time": "TEXT",
        "original_end_time": "TEXT",
    }
    for col_name, col_def in extra_activity_cols.items():
        if col_name not in existing_cols:
            cursor.execute(
                f"ALTER TABLE activity_blocks ADD COLUMN {col_name} {col_def}"
            )

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_activity_blocks_date_start
        ON activity_blocks (activity_date, start_time)
    """)


def initialize_database():
    conn = get_connection()
    try:
        cursor = conn.cursor()

        # 1. Location records
        ensure_location_records_schema(cursor)

        # 2. Environmental readings
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS environmental_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            station_id TEXT NOT NULL,
            pm25 REAL,
            temperature REAL,
            humidity REAL,
            wind_speed REAL,
            wind_direction REAL
        )
        """)

        # 3. Activity blocks
        ensure_activity_blocks_schema(cursor)

        # 3a. Optional local Saved Places and opt-in classification preference
        from saved_places_service import ensure_saved_places_schema
        ensure_saved_places_schema(cursor)

        # 4. Stations
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS stations (
            station_id TEXT PRIMARY KEY,
            station_name TEXT NOT NULL,
            latitude REAL,
            longitude REAL,
            provider TEXT,
            cpcb_site_code TEXT
        )
        """)

        # Bengaluru CPCB monitoring stations
        # Internal ID, station name, latitude, longitude,
        # provider, CPCB site code

        stations = [
            ("BAPU", "Bapuji Nagar", 12.955670, 77.540249,
             "CPCB", "site_1553"),

            ("BTML", "BTM Layout", 12.915177, 77.610282,
             "CPCB", "site_162"),

            ("HEBB", "Hebbal", 13.038218, 77.591900,
             "CPCB", "site_1554"),

            ("HOMB", "Hombegowda Nagar", 12.930037, 77.601284,
             "CPCB", "site_1555"),

            ("JAYA", "Jayanagar 5th Block", 12.919461, 77.583321,
             "CPCB", "site_1556"),

            ("PEEN", "Peenya", 13.032942, 77.527325,
             "CPCB", "site_163"),

            ("RVCE", "RVCE", 12.921400, 77.502500,
             "CPCB", "site_5678"),

            ("SHIV", "Shivapura", 13.024634, 77.508012,
             "CPCB", "site_5686"),

            ("SILK", "Silk Board", 12.917700, 77.623800,
             "CPCB", "site_1558"),
        ]

        # Insert or update existing station records
        cursor.executemany("""
        INSERT INTO stations (
            station_id,
            station_name,
            latitude,
            longitude,
            provider,
            cpcb_site_code
        )
        VALUES (?, ?, ?, ?, ?, ?)

        ON CONFLICT(station_id) DO UPDATE SET
            station_name = excluded.station_name,
            latitude = excluded.latitude,
            longitude = excluded.longitude,
            provider = excluded.provider,
            cpcb_site_code = excluded.cpcb_site_code
        """, stations)

        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            # Preserve the original initialization failure if rollback also fails.
            pass
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    initialize_database()

    print("SHWASA database initialized successfully.")
    print("9 Bengaluru monitoring stations configured.")
