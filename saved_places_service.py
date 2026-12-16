"""Local-only Saved Places storage and conservative circular geofencing."""

from __future__ import annotations

import math
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from database import get_connection
from location_services import haversine_km

PLACE_CATEGORIES = ("Home", "College", "Workplace", "Other")
OTHER_SAVED_LOCATION = "Other Saved Location"
UNCLASSIFIED = "Unclassified"
CLASSIFICATION_SETTING_KEY = "saved_places_classification_enabled"
MIN_GEOFENCE_RADIUS_M = 10.0
MAX_GEOFENCE_RADIUS_M = 10_000.0
MAX_RELIABLE_ACCURACY_M = 100.0
MAX_CURRENT_FIX_AGE_SECONDS = 15 * 60
MAX_FUTURE_CLOCK_SKEW_SECONDS = 60
MIN_DUPLICATE_PLACE_DISTANCE_M = 25.0


class DuplicateSavedPlaceError(ValueError):
    """Raised when a new place would duplicate a nearby saved place."""

    def __init__(self, existing_place: dict[str, Any]):
        self.existing_place = existing_place
        super().__init__(f"A nearby saved place already exists: {existing_place['name']}.")


class CurrentGpsFixError(ValueError):
    """Raised when the latest GPS fix is not reliable or recent enough to save."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def ensure_saved_places_schema(cursor) -> None:
    """Create optional local place and app-setting tables during DB initialization."""
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS saved_places (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL CHECK(category IN ('Home', 'College', 'Workplace', 'Other')),
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            radius_m REAL NOT NULL CHECK(radius_m >= 10 AND radius_m <= 10000),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_saved_places_category ON saved_places(category)"
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cursor.execute(
        """
        INSERT OR IGNORE INTO app_settings (key, value, updated_at)
        VALUES (?, '0', ?)
        """,
        (CLASSIFICATION_SETTING_KEY, _now_iso()),
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connection(conn=None):
    return (get_connection(), True) if conn is None else (conn, False)


@contextmanager
def _write_transaction(conn) -> Iterator[None]:
    """Use a short transaction, nesting safely when a caller owns a transaction."""
    nested = conn.in_transaction
    savepoint = "saved_places_write"
    if nested:
        conn.execute(f"SAVEPOINT {savepoint}")
    else:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        if nested:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            conn.commit()
    except BaseException:
        if nested:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            conn.rollback()
        raise


def _validate_place(name, category, latitude, longitude, radius_m) -> tuple[str, str, float, float, float]:
    clean_name = str(name or "").strip()
    if not clean_name or len(clean_name) > 80:
        raise ValueError("Place name must contain 1 to 80 characters.")
    if category not in PLACE_CATEGORIES:
        raise ValueError(f"Category must be one of: {', '.join(PLACE_CATEGORIES)}.")
    try:
        lat = float(latitude)
        lon = float(longitude)
        radius = float(radius_m)
    except (TypeError, ValueError) as exc:
        raise ValueError("Coordinates and geofence radius must be numbers.") from exc
    if not math.isfinite(lat) or not -90 <= lat <= 90:
        raise ValueError("Latitude must be between -90 and 90 degrees.")
    if not math.isfinite(lon) or not -180 <= lon <= 180:
        raise ValueError("Longitude must be between -180 and 180 degrees.")
    if not math.isfinite(radius) or not MIN_GEOFENCE_RADIUS_M <= radius <= MAX_GEOFENCE_RADIUS_M:
        raise ValueError(
            f"Geofence radius must be between {MIN_GEOFENCE_RADIUS_M:g} and "
            f"{MAX_GEOFENCE_RADIUS_M:g} metres."
        )
    return clean_name, category, lat, lon, radius


def _place_dict(row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "category": row["category"],
        "latitude": float(row["latitude"]),
        "longitude": float(row["longitude"]),
        "radius_m": float(row["radius_m"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def create_saved_place(
    name, category, latitude, longitude, radius_m=150.0, conn=None, *,
    duplicate_tolerance_m: float = MIN_DUPLICATE_PLACE_DISTANCE_M,
) -> dict[str, Any]:
    values = _validate_place(name, category, latitude, longitude, radius_m)
    db, owns_conn = _connection(conn)
    now = _now_iso()
    try:
        with _write_transaction(db):
            existing_rows = db.execute("SELECT * FROM saved_places ORDER BY id").fetchall()
            for existing_row in existing_rows:
                existing = _place_dict(existing_row)
                distance_m = haversine_km(
                    values[2], values[3], existing["latitude"], existing["longitude"]
                ) * 1000.0
                if distance_m <= duplicate_tolerance_m:
                    raise DuplicateSavedPlaceError(existing)
            cursor = db.execute(
                """
                INSERT INTO saved_places
                    (name, category, latitude, longitude, radius_m, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (*values, now, now),
            )
            row = db.execute("SELECT * FROM saved_places WHERE id = ?", (cursor.lastrowid,)).fetchone()
            return _place_dict(row)
    finally:
        if owns_conn:
            db.close()


def validate_current_gps_fix(
    fix: dict[str, Any] | None,
    *,
    now: datetime | None = None,
    max_age_seconds: int = MAX_CURRENT_FIX_AGE_SECONDS,
    max_accuracy_m: float = MAX_RELIABLE_ACCURACY_M,
) -> dict[str, Any]:
    """Validate coordinates, accuracy, and timestamp before a current-fix save."""
    invalid = {"ok": False, "reason": "No recent GPS fix is available."}
    if not isinstance(fix, dict):
        return invalid
    try:
        latitude = float(fix["latitude"])
        longitude = float(fix["longitude"])
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "reason": "The latest GPS fix has invalid coordinates."}
    if (
        not math.isfinite(latitude) or not -90 <= latitude <= 90
        or not math.isfinite(longitude) or not -180 <= longitude <= 180
    ):
        return {"ok": False, "reason": "The latest GPS fix has invalid coordinates."}

    try:
        accuracy = float(fix["accuracy_m"])
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "reason": "GPS accuracy is unavailable; wait for a new fix."}
    if not math.isfinite(accuracy) or accuracy <= 0:
        return {"ok": False, "reason": "GPS accuracy is invalid; wait for a new fix."}
    if accuracy > max_accuracy_m:
        return {
            "ok": False,
            "reason": f"GPS accuracy is too low (±{accuracy:.0f} m). A fix of ±{max_accuracy_m:.0f} m or better is required.",
        }

    raw_timestamp = fix.get("timestamp")
    try:
        timestamp = datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return {"ok": False, "reason": "The GPS fix timestamp is unavailable or invalid."}
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    timestamp = timestamp.astimezone(timezone.utc)
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    age_seconds = (now_utc.astimezone(timezone.utc) - timestamp).total_seconds()
    if age_seconds < -MAX_FUTURE_CLOCK_SKEW_SECONDS:
        return {"ok": False, "reason": "The GPS fix timestamp is in the future; wait for a new fix."}
    if age_seconds > max_age_seconds:
        return {"ok": False, "reason": "The latest GPS fix is more than 15 minutes old. Start tracking or wait for a new fix."}

    return {
        "ok": True,
        "reason": None,
        "latitude": latitude,
        "longitude": longitude,
        "accuracy_m": accuracy,
        "timestamp": timestamp,
        "age_seconds": max(0.0, age_seconds),
    }


def create_saved_place_from_gps_fix(
    name,
    category,
    radius_m,
    fix: dict[str, Any] | None,
    *,
    confirmed: bool,
    now: datetime | None = None,
    conn=None,
) -> dict[str, Any]:
    """Save validated current GPS coordinates without asking for manual coordinates."""
    if confirmed is not True:
        raise CurrentGpsFixError("Explicit confirmation is required before saving this location.")
    validated = validate_current_gps_fix(fix, now=now)
    if not validated["ok"]:
        raise CurrentGpsFixError(validated["reason"])
    tolerance_m = max(MIN_DUPLICATE_PLACE_DISTANCE_M, validated["accuracy_m"])
    return create_saved_place(
        name,
        category,
        validated["latitude"],
        validated["longitude"],
        radius_m,
        conn,
        duplicate_tolerance_m=tolerance_m,
    )


def get_saved_places(conn=None) -> list[dict[str, Any]]:
    db, owns_conn = _connection(conn)
    try:
        rows = db.execute(
            "SELECT * FROM saved_places ORDER BY category, name COLLATE NOCASE, id"
        ).fetchall()
        return [_place_dict(row) for row in rows]
    finally:
        if owns_conn:
            db.close()


def get_saved_place(place_id: int, conn=None) -> dict[str, Any] | None:
    db, owns_conn = _connection(conn)
    try:
        row = db.execute("SELECT * FROM saved_places WHERE id = ?", (int(place_id),)).fetchone()
        return _place_dict(row) if row else None
    finally:
        if owns_conn:
            db.close()


def update_saved_place(
    place_id: int, name, category, latitude, longitude, radius_m=150.0, conn=None
) -> dict[str, Any]:
    values = _validate_place(name, category, latitude, longitude, radius_m)
    db, owns_conn = _connection(conn)
    try:
        with _write_transaction(db):
            cursor = db.execute(
                """
                UPDATE saved_places
                SET name = ?, category = ?, latitude = ?, longitude = ?, radius_m = ?, updated_at = ?
                WHERE id = ?
                """,
                (*values, _now_iso(), int(place_id)),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"Saved place #{place_id} was not found.")
            row = db.execute("SELECT * FROM saved_places WHERE id = ?", (int(place_id),)).fetchone()
            return _place_dict(row)
    finally:
        if owns_conn:
            db.close()


def delete_saved_place(place_id: int, conn=None) -> bool:
    db, owns_conn = _connection(conn)
    try:
        with _write_transaction(db):
            cursor = db.execute("DELETE FROM saved_places WHERE id = ?", (int(place_id),))
            return cursor.rowcount > 0
    finally:
        if owns_conn:
            db.close()


def get_classification_enabled(conn=None) -> bool:
    db, owns_conn = _connection(conn)
    try:
        row = db.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            (CLASSIFICATION_SETTING_KEY,),
        ).fetchone()
        return bool(row and str(row["value"]) == "1")
    finally:
        if owns_conn:
            db.close()


def set_classification_enabled(enabled: bool, conn=None) -> None:
    db, owns_conn = _connection(conn)
    try:
        with _write_transaction(db):
            db.execute(
                """
                INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (CLASSIFICATION_SETTING_KEY, "1" if enabled else "0", _now_iso()),
            )
    finally:
        if owns_conn:
            db.close()


def get_latest_gps_fix(conn=None) -> dict[str, Any] | None:
    db, owns_conn = _connection(conn)
    try:
        row = db.execute(
            """
            SELECT id, timestamp, latitude, longitude, accuracy_m
            FROM location_records
            ORDER BY id DESC LIMIT 1
            """
        ).fetchone()
        if not row:
            return None
        return {
            "id": int(row["id"]),
            "timestamp": row["timestamp"],
            "latitude": float(row["latitude"]),
            "longitude": float(row["longitude"]),
            "accuracy_m": float(row["accuracy_m"]) if row["accuracy_m"] is not None else None,
        }
    finally:
        if owns_conn:
            db.close()


def match_gps_to_saved_places(
    latitude,
    longitude,
    accuracy_m,
    places: list[dict[str, Any]],
    *,
    enabled: bool = False,
    max_accuracy_m: float = MAX_RELIABLE_ACCURACY_M,
) -> dict[str, Any]:
    """Return a user-place match only when the full accuracy circle is unambiguous."""
    result = {"status": "unclassified", "category": UNCLASSIFIED, "place_id": None,
              "place_name": None, "distance_m": None, "reason": "insufficient_evidence"}
    if not enabled:
        result.update(status="disabled", reason="classification_disabled")
        return result
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError):
        result["reason"] = "invalid_coordinates"
        return result
    if not math.isfinite(lat) or not -90 <= lat <= 90 or not math.isfinite(lon) or not -180 <= lon <= 180:
        result["reason"] = "invalid_coordinates"
        return result
    try:
        accuracy = float(accuracy_m)
    except (TypeError, ValueError):
        result["reason"] = "accuracy_missing"
        return result
    if not math.isfinite(accuracy) or accuracy <= 0:
        result["reason"] = "accuracy_missing"
        return result
    if accuracy > max_accuracy_m:
        result["reason"] = "accuracy_too_low"
        return result

    matches = []
    boundary_uncertain = False
    for place in places:
        distance_m = haversine_km(
            lat, lon, float(place["latitude"]), float(place["longitude"])
        ) * 1000.0
        radius = float(place["radius_m"])
        if distance_m + accuracy <= radius:
            matches.append((place, distance_m))
        elif distance_m - accuracy <= radius < distance_m + accuracy:
            boundary_uncertain = True

    if boundary_uncertain or len(matches) > 1:
        result["reason"] = "ambiguous_geofence"
        return result
    if not matches:
        result["reason"] = "outside_saved_places"
        return result

    place, distance_m = matches[0]
    result.update(
        status="matched",
        category=OTHER_SAVED_LOCATION if place["category"] == "Other" else place["category"],
        place_id=int(place["id"]),
        place_name=place["name"],
        distance_m=round(distance_m, 1),
        reason=None,
    )
    return result


def delete_all_saved_location_data(conn=None) -> dict[str, int]:
    """Delete saved places, GPS history, and derived activity rows; keep air readings."""
    db, owns_conn = _connection(conn)
    try:
        with _write_transaction(db):
            places = db.execute("SELECT COUNT(*) FROM saved_places").fetchone()[0]
            fixes = db.execute("SELECT COUNT(*) FROM location_records").fetchone()[0]
            blocks = db.execute("SELECT COUNT(*) FROM activity_blocks").fetchone()[0]
            db.execute("DELETE FROM saved_places")
            db.execute("DELETE FROM location_records")
            db.execute("DELETE FROM activity_blocks")
            db.execute(
                "UPDATE app_settings SET value = '0', updated_at = ? WHERE key = ?",
                (_now_iso(), CLASSIFICATION_SETTING_KEY),
            )
            return {"saved_places": places, "gps_fixes": fixes, "activity_blocks": blocks}
    finally:
        if owns_conn:
            db.close()
