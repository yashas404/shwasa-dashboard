"""Daily IST exposure and saved-activity summary tests using in-memory SQLite."""

import ast
import sqlite3
import unittest
from datetime import date, datetime
from pathlib import Path

import plotly.graph_objects as go

from activity_service import update_activity_block
from daily_summary import build_daily_summary
from database import ensure_activity_blocks_schema
from exposure_calculator import compute_daily_exposure_from_db, get_ist_day_utc_bounds


TEST_DAY = date(2026, 6, 2)


def create_summary_db():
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
        INSERT INTO stations VALUES ('TEST', 'Synthetic Test Station', 0.0, 0.0, 'TEST', 'test_site');
        """
    )
    ensure_activity_blocks_schema(conn.cursor())
    conn.commit()
    return conn


def add_gps(conn, timestamp):
    conn.execute(
        "INSERT INTO location_records (timestamp, latitude, longitude) VALUES (?, ?, ?)",
        (timestamp, 0.001, 0.001),
    )


def add_reading(conn, timestamp, pm25):
    conn.execute(
        "INSERT INTO environmental_readings (timestamp, station_id, pm25) VALUES (?, 'TEST', ?)",
        (timestamp, pm25),
    )


def add_block(
    conn, start, end, category="Location tracked", *,
    pm25=20.0, proxy=None, complete=True,
):
    duration_minutes = (
        datetime.fromisoformat(end) - datetime.fromisoformat(start)
    ).total_seconds() / 60.0
    cursor = conn.execute(
        """INSERT INTO activity_blocks (
             start_time, end_time, category, pm25, exposure_proxy,
             duration_minutes, exposure_complete, block_type, match_status,
             match_type, is_manual, activity_date
           ) VALUES (?, ?, ?, ?, ?, ?, ?, 'tracked_period', 'exact', 'exact_hour', 0, ?)""",
        (start, end, category, pm25, proxy, duration_minutes, int(complete), TEST_DAY.isoformat()),
    )
    conn.commit()
    return cursor.lastrowid


class DailyExposureBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.conn = create_summary_db()

    def tearDown(self):
        self.conn.close()

    def test_ist_day_bounds_straddle_utc_midnight_correctly(self):
        start, end = get_ist_day_utc_bounds(TEST_DAY)
        self.assertEqual(start, "2026-06-01T18:30:00+00:00")
        self.assertEqual(end, "2026-06-02T18:29:59.999999+00:00")

    def test_daily_exposure_includes_only_selected_ist_day_near_midnight(self):
        # Local midnight on June 2 is 18:30 UTC on June 1.
        add_gps(self.conn, "2026-06-01T18:29:59+00:00")  # previous IST day
        add_gps(self.conn, "2026-06-01T18:30:00+00:00")  # selected day, 00:00 IST
        add_gps(self.conn, "2026-06-01T18:35:00+00:00")  # selected day, 00:05 IST
        add_gps(self.conn, "2026-06-02T18:29:59+00:00")  # selected day, 23:59:59 IST
        add_gps(self.conn, "2026-06-02T18:30:00+00:00")  # next IST day
        add_reading(self.conn, "2026-06-02 00:00:00", 12.0)
        add_reading(self.conn, "2026-06-02 23:00:00", 90.0)
        add_reading(self.conn, "2026-06-03 00:00:00", 150.0)
        self.conn.commit()

        result = compute_daily_exposure_from_db(TEST_DAY, conn=self.conn)
        self.assertEqual(result["total_records"], 3)
        self.assertEqual(result["valid_interval_count"], 1)
        self.assertAlmostEqual(result["exposure_proxy"], 1.0, places=4)
        self.assertEqual(result["coverage_status"], "partial")
        self.assertTrue(result["is_partial"])

    def test_missing_pm25_is_unavailable_not_zero(self):
        add_gps(self.conn, "2026-06-02T08:00:00+00:00")
        add_gps(self.conn, "2026-06-02T08:05:00+00:00")
        self.conn.commit()

        result = compute_daily_exposure_from_db(TEST_DAY, conn=self.conn)
        self.assertEqual(result["status"], "no_valid_intervals")
        self.assertIsNone(result["exposure_proxy"])
        self.assertEqual(result["missing_reading_interval_count"], 1)
        self.assertEqual(result["coverage_status"], "insufficient")

    def test_long_gps_gap_is_excluded_and_reported_as_partial(self):
        add_gps(self.conn, "2026-06-02T08:00:00+00:00")
        add_gps(self.conn, "2026-06-02T08:30:00+00:00")
        add_reading(self.conn, "2026-06-02 13:00:00", 25.0)
        self.conn.commit()

        result = compute_daily_exposure_from_db(TEST_DAY, conn=self.conn)
        self.assertEqual(result["gap_excluded_interval_count"], 1)
        self.assertEqual(result["valid_interval_count"], 0)
        self.assertIsNone(result["exposure_proxy"])
        self.assertIn("not counted as zero", result["coverage_note"])


class DailyActivitySummaryTests(unittest.TestCase):
    def setUp(self):
        self.conn = create_summary_db()

    def tearDown(self):
        self.conn.close()

    def test_aggregates_duration_by_multiple_recorded_categories(self):
        add_block(self.conn, "2026-06-02 08:00:00", "2026-06-02 09:00:00", "Stationary")
        add_block(self.conn, "2026-06-02 09:00:00", "2026-06-02 10:00:00", "Moving")
        add_block(self.conn, "2026-06-02 10:00:00", "2026-06-02 10:30:00", "Unknown")

        result = build_daily_summary(TEST_DAY, conn=self.conn)
        self.assertEqual(result["activity_time_by_category_minutes"], {
            "Stationary": 60.0, "Moving": 60.0, "Unknown": 30.0,
        })
        self.assertEqual(result["total_tracked_duration_minutes"], 150.0)

    def test_overlapping_activity_blocks_are_counted_once(self):
        add_block(self.conn, "2026-06-02 08:00:00", "2026-06-02 09:00:00", "Stationary")
        add_block(self.conn, "2026-06-02 08:30:00", "2026-06-02 09:30:00", "Moving")

        result = build_daily_summary(TEST_DAY, conn=self.conn)
        self.assertEqual(result["activity_time_by_category_minutes"], {
            "Stationary": 60.0, "Moving": 30.0,
        })
        self.assertEqual(result["total_tracked_duration_minutes"], 90.0)
        self.assertEqual(result["covered_duration_minutes"], 90.0)
        self.assertIsNone(result["activity_exposure_proxy_by_category"])

    def test_category_exposure_uses_only_complete_saved_block_proxies(self):
        add_block(
            self.conn, "2026-06-02 08:00:00", "2026-06-02 09:00:00",
            "Stationary", proxy=2.5, complete=True,
        )
        add_block(
            self.conn, "2026-06-02 09:00:00", "2026-06-02 10:00:00",
            "Moving", proxy=1.25, complete=True,
        )
        result = build_daily_summary(TEST_DAY, conn=self.conn)
        self.assertEqual(result["activity_exposure_proxy_by_category"], {
            "Stationary": 2.5, "Moving": 1.25,
        })
        self.assertEqual(result["activity_time_weighted_pm25_by_category"], {
            "Stationary": 2.5, "Moving": 1.25,
        })

    def test_category_exposure_chart_is_unavailable_for_incomplete_block(self):
        add_block(
            self.conn, "2026-06-02 08:00:00", "2026-06-02 09:00:00",
            "Stationary", proxy=2.5, complete=False,
        )
        result = build_daily_summary(TEST_DAY, conn=self.conn)
        self.assertIsNone(result["activity_exposure_proxy_by_category"])
        self.assertIn("incomplete PM2.5 matching", result["activity_exposure_chart_reason"])

    def test_zero_stored_block_duration_makes_activity_contribution_unavailable(self):
        block_id = add_block(
            self.conn, "2026-06-02 08:00:00", "2026-06-02 09:00:00",
            "Stationary", proxy=2.5, complete=True,
        )
        self.conn.execute(
            "UPDATE activity_blocks SET duration_minutes = 0 WHERE id = ?", (block_id,)
        )
        self.conn.commit()

        result = build_daily_summary(TEST_DAY, conn=self.conn)
        self.assertIsNone(result["activity_exposure_proxy_by_category"])
        self.assertIsNone(result["activity_time_weighted_pm25_by_category"])
        self.assertIn("invalid duration", result["activity_exposure_chart_reason"])

    def test_full_day_coverage_is_only_reported_for_full_day_intervals(self):
        activity = {
            "timeline": [{
                "id": 1,
                "start_time_ist": "2026-06-02 00:00:00",
                "end_time_ist": "2026-06-03 00:00:00",
                "category": "Location tracked",
                "entry_type": "tracked_period",
                "pm25": 20.0,
                "exposure_complete": True,
            }]
        }
        exposure = {
            "status": "ok", "coverage_status": "full_day",
            "coverage_note": "Valid full-day fixture.", "exposure_proxy": 480.0,
            "time_weighted_pm25": 20.0, "unit_exposure": "µg·h/m³",
            "total_valid_duration_hours": 24.0, "valid_interval_count": 2,
            "excluded_interval_count": 0, "total_records": 2,
        }
        result = build_daily_summary(
            TEST_DAY, activity_info=activity, exposure_info=exposure
        )
        self.assertEqual(result["coverage_status"], "full_day")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["total_tracked_duration_minutes"], 1440.0)

    def test_empty_day_has_clear_unavailable_summary(self):
        result = build_daily_summary(TEST_DAY, conn=self.conn)
        self.assertEqual(result["status"], "no_data")
        self.assertEqual(result["activity_time_by_category_minutes"], {})
        self.assertIsNone(result["exposure"]["estimated_proxy"])
        self.assertIn("No saved activity", result["coverage_note"])

    def test_summary_refreshes_category_and_duration_after_saved_correction(self):
        block_id = add_block(
            self.conn, "2026-06-02 08:00:00", "2026-06-02 09:00:00", "Stationary"
        )
        before = build_daily_summary(TEST_DAY, conn=self.conn)
        self.assertEqual(before["activity_time_by_category_minutes"], {"Stationary": 60.0})

        correction = update_activity_block(
            block_id, "Moving", "08:10", "09:10", conn=self.conn
        )
        self.assertTrue(correction["ok"], correction)
        after = build_daily_summary(TEST_DAY, conn=self.conn)
        self.assertEqual(after["activity_time_by_category_minutes"], {"Moving": 60.0})
        self.assertEqual(after["total_tracked_duration_minutes"], 60.0)

    def test_missing_pm_block_is_reported_in_summary(self):
        add_block(
            self.conn, "2026-06-02 08:00:00", "2026-06-02 08:05:00",
            "Stationary", pm25=None, complete=False,
        )
        result = build_daily_summary(TEST_DAY, conn=self.conn)
        self.assertEqual(result["missing_pm25_block_count"], 1)
        self.assertEqual(result["incomplete_block_count"], 1)
        self.assertTrue(any("not counted as zero" in text for text in result["observations"]))

    def test_dashboard_renders_fixture_values_and_unavailable_state(self):
        class FakeContext:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

        class FakeStreamlit:
            def __init__(self):
                self.messages = []
                self.figures = []

            def columns(self, count):
                return [FakeContext() for _ in range(count)]

            def container(self, **kwargs):
                return FakeContext()

            def markdown(self, value):
                self.messages.append(("markdown", value))

            def caption(self, value):
                self.messages.append(("caption", value))

            def info(self, value):
                self.messages.append(("info", value))

            def write(self, value):
                self.messages.append(("write", value))

            def metric(self, label, value):
                self.messages.append(("metric", label, value))

            def plotly_chart(self, figure, **kwargs):
                self.figures.append(figure)

        source = Path(__file__).with_name("app.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        wanted = {"_format_duration_display", "render_daily_summary_section"}
        nodes = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in wanted
        ]
        self.assertEqual({node.name for node in nodes}, wanted)
        fake_st = FakeStreamlit()
        namespace = {
            "st": fake_st,
            "go": go,
            "GAP_CATEGORY": "Untracked gap",
            "render_html": lambda _: None,
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "app.py", "exec"), namespace)
        render = namespace["render_daily_summary_section"]

        fixture = {
            "status": "partial", "date_ist": TEST_DAY.isoformat(),
            "coverage_status": "partial", "coverage_note": "Partial coverage.",
            "activity_time_by_category_minutes": {"Stationary": 60.0},
            "tracked_coverage_percent": 4.17,
            "total_tracked_duration_minutes": 60.0,
            "untracked_duration_minutes": 0.0,
            "activity_exposure_proxy_by_category": {"Stationary": 3.5},
            "observations": ["Coverage is partial."],
            "exposure": {
                "estimated_proxy": 3.5, "unit": "µg·h/m³",
                "coverage_status": "partial", "coverage_note": "Partial coverage.",
            },
        }
        render(fixture)
        self.assertIn(("metric", "Total tracked duration", "1.00 h (60 min)"), fake_st.messages)
        self.assertIn(("metric", "Estimated PM2.5 exposure proxy", "3.5000 µg·h/m³"), fake_st.messages)
        self.assertIn(("metric", "Data coverage", "Partial"), fake_st.messages)
        self.assertTrue(any(entry[0] == "info" and "Partial coverage" in entry[1] for entry in fake_st.messages))
        self.assertEqual(len(fake_st.figures), 1)
        self.assertEqual(list(fake_st.figures[0].data[0].labels), ["Stationary"])
        self.assertEqual(list(fake_st.figures[0].data[0].values), [60.0])
        self.assertIn("%{value:.1f} min", fake_st.figures[0].data[0].texttemplate)

        fake_st.messages.clear()
        fake_st.figures.clear()
        unavailable = {
            **fixture,
            "exposure": {
                "estimated_proxy": None, "coverage_status": "insufficient",
                "coverage_note": "No valid estimate.",
            },
            "activity_exposure_proxy_by_category": None,
            "activity_exposure_chart_reason": "Incomplete saved PM2.5 matches.",
        }
        render(unavailable)
        self.assertIn(("metric", "Estimated PM2.5 exposure proxy", "Unavailable"), fake_st.messages)
        self.assertEqual(len(fake_st.figures), 1)

        fake_st.messages.clear()
        fake_st.figures.clear()
        render({"status": "no_data", "date_ist": TEST_DAY.isoformat(), "coverage_note": "No saved activity."})
        self.assertTrue(any(entry[0] == "info" and "No saved activity" in entry[1] for entry in fake_st.messages))
        self.assertIn(("metric", "Total tracked duration", "Unavailable"), fake_st.messages)
        self.assertIn(("metric", "Estimated PM2.5 exposure proxy", "Unavailable"), fake_st.messages)
        self.assertEqual(fake_st.figures, [])


if __name__ == "__main__":
    unittest.main()
