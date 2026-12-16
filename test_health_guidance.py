"""Health-guidance tests using synthetic readings and in-memory SQLite."""

import ast
import sqlite3
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import plotly.graph_objects as go

from health_guidance import (
    CATEGORIES,
    CPCB_AQI_SOURCE,
    CPCB_LIVE_ADVISORY_SOURCE,
    EDUCATIONAL_DISCLAIMER,
    HEALTH_ADVISORY_SOURCE,
    OPEN_METEO_SOURCE,
    classify_pm25_24h_average,
    get_health_guidance,
)

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 6, 2, 12, 0, tzinfo=IST)


def create_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE environmental_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            station_id TEXT NOT NULL,
            pm25 REAL
        )"""
    )
    return conn


def add_reading(conn, timestamp, value, station="STATION"):
    conn.execute(
        "INSERT INTO environmental_readings (timestamp, station_id, pm25) VALUES (?, ?, ?)",
        (timestamp, station, value),
    )


def add_hourly(conn, count=16, value=40.0, station="STATION", start_hours_ago=None):
    if start_hours_ago is None:
        start_hours_ago = count - 1
    for offset in range(count):
        timestamp = NOW - timedelta(hours=start_hours_ago - offset)
        add_reading(conn, timestamp.strftime("%Y-%m-%d %H:%M:%S"), value, station)


class ClassificationTests(unittest.TestCase):
    def test_all_six_bands_and_exact_breakpoints(self):
        expected = [
            (0, "Good"), (30, "Good"), (30.0001, "Satisfactory"),
            (31, "Satisfactory"), (60, "Satisfactory"),
            (60.0001, "Moderately polluted"), (90, "Moderately polluted"),
            (90.0001, "Poor"), (120, "Poor"), (120.0001, "Very Poor"),
            (250, "Very Poor"), (250.0001, "Severe"),
        ]
        for concentration, category in expected:
            with self.subTest(concentration=concentration):
                self.assertEqual(classify_pm25_24h_average(concentration)["name"], category)

    def test_invalid_concentrations_are_not_classified(self):
        for value in (-0.01, float("nan"), float("inf"), None, "bad"):
            with self.subTest(value=value):
                self.assertIsNone(classify_pm25_24h_average(value))


class RollingAverageTests(unittest.TestCase):
    def setUp(self):
        self.conn = create_db()
        self.station = {"station_id": "STATION", "station_name": "Synthetic station"}

    def tearDown(self):
        self.conn.close()

    def test_valid_rolling_average_uses_distinct_hourly_readings(self):
        add_hourly(self.conn, 20, value=25.0)
        result = get_health_guidance(self.station, conn=self.conn, now=NOW)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["valid_hour_count"], 20)
        self.assertEqual(result["average_pm25"], 25.0)
        self.assertEqual(result["category"]["name"], "Good")
        self.assertEqual(result["provider"], "Open-Meteo modelled air-quality data (CAMS)")

    def test_fewer_than_sixteen_valid_hours_is_unavailable(self):
        add_hourly(self.conn, 15)
        result = get_health_guidance(self.station, conn=self.conn, now=NOW)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["valid_hour_count"], 15)
        self.assertIsNone(result["category"])

    def test_duplicate_readings_in_same_hour_count_once_and_latest_wins(self):
        add_hourly(self.conn, 16, value=10)
        duplicate_time = (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        add_reading(self.conn, duplicate_time, 100)
        add_reading(self.conn, NOW.strftime("%Y-%m-%d %H:%M:%S"), 30)
        result = get_health_guidance(self.station, conn=self.conn, now=NOW)
        self.assertEqual(result["valid_hour_count"], 16)
        self.assertAlmostEqual(result["average_pm25"], (14 * 10 + 100 + 30) / 16)

    def test_missing_negative_nonfinite_and_malformed_readings_are_excluded(self):
        add_hourly(self.conn, 15)
        timestamp = NOW.strftime("%Y-%m-%d %H:%M:%S")
        for value in (None, -2.0, float("nan"), float("inf")):
            add_reading(self.conn, timestamp, value)
        add_reading(self.conn, "not-a-timestamp", 20)
        result = get_health_guidance(self.station, conn=self.conn, now=NOW)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["valid_hour_count"], 15)

    def test_stale_readings_return_unavailable(self):
        add_hourly(self.conn, 16, start_hours_ago=19)
        result = get_health_guidance(self.station, conn=self.conn, now=NOW)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("stale", result["reason"])
        self.assertEqual(result["valid_hour_count"], 16)

    def test_future_readings_are_excluded(self):
        add_hourly(self.conn, 16)
        add_reading(self.conn, (NOW + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"), 999)
        result = get_health_guidance(self.station, conn=self.conn, now=NOW)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["valid_hour_count"], 16)
        self.assertEqual(result["average_pm25"], 40)

    def test_readings_are_isolated_to_selected_station(self):
        add_hourly(self.conn, 16, value=20, station="STATION")
        add_hourly(self.conn, 16, value=500, station="OTHER")
        result = get_health_guidance(self.station, conn=self.conn, now=NOW)
        self.assertEqual(result["average_pm25"], 20)
        self.assertEqual(result["category"]["name"], "Good")

    def test_stale_newest_good_hour_is_not_hidden_by_old_rows(self):
        add_hourly(self.conn, 16, start_hours_ago=19)
        add_reading(self.conn, (NOW - timedelta(hours=4)).strftime("%Y-%m-%d %H:%M:%S"), 20)
        result = get_health_guidance(self.station, conn=self.conn, now=NOW)
        self.assertEqual(result["status"], "unavailable")


class AttributionAndDashboardTests(unittest.TestCase):
    def test_guidance_has_source_attribution_and_educational_disclaimer(self):
        conn = create_db()
        try:
            add_hourly(conn, 16, value=125)
            result = get_health_guidance(
                {"station_id": "STATION"}, conn=conn, now=NOW
            )
        finally:
            conn.close()
        self.assertEqual(result["category"]["name"], "Very Poor")
        urls = {source["url"] for source in result["sources"]}
        self.assertEqual(urls, {
            CPCB_AQI_SOURCE, CPCB_LIVE_ADVISORY_SOURCE,
            HEALTH_ADVISORY_SOURCE, OPEN_METEO_SOURCE,
        })
        self.assertIn("not medical advice", EDUCATIONAL_DISCLAIMER)
        for item in CATEGORIES:
            self.assertTrue(item["guidance"])
            self.assertNotIn("medication", item["guidance"].lower())

    def test_dashboard_renders_available_and_unavailable_guidance(self):
        class Context:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class FakeStreamlit:
            def __init__(self):
                self.messages = []
                self.figures = []

            def container(self, **_kwargs): return Context()
            def columns(self, count): return [Context() for _ in range(count)]
            def markdown(self, value, **_kwargs): self.messages.append(("markdown", value))
            def caption(self, value): self.messages.append(("caption", value))
            def info(self, value): self.messages.append(("info", value))
            def metric(self, label, value): self.messages.append(("metric", label, value))
            def plotly_chart(self, figure, **_kwargs): self.figures.append(figure)
            def write(self, value): self.messages.append(("write", value))
            def expander(self, *_args, **_kwargs): return Context()
            def tabs(self, labels): return [Context() for _ in labels]
            def table(self, value): self.messages.append(("table", value))

        source = Path(__file__).with_name("app.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        node = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "render_health_guidance_section"
        )
        fake_st = FakeStreamlit()
        namespace = {
            "st": fake_st, "go": go, "HEALTH_CATEGORIES": CATEGORIES,
            "EXPOSURE_GUIDANCE_DISCLAIMER": "Educational guidance disclaimer.",
            "CPCB_LIVE_ADVISORY_SOURCE": CPCB_LIVE_ADVISORY_SOURCE,
            "CAMS_SOURCE": "https://cams.example/dataset",
            "WHO_SOURCE": "https://who.example/source",
            "NAAQS_SOURCE": "https://government.example/naaqs.pdf",
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), namespace)
        render = namespace["render_health_guidance_section"]
        available = {
            "status": "ok", "average_pm25": 45.1234,
            "category": {**CATEGORIES[1]}, "valid_hour_count": 20,
            "station_name": "Synthetic station",
            "period_start_ist": "2026-06-01T12:00:00+05:30",
            "period_end_ist": "2026-06-02T12:00:00+05:30",
            "latest_reading_ist": "2026-06-02T12:00:00+05:30",
            "sources": [{"label": "CPCB methodology", "url": CPCB_AQI_SOURCE}],
        }
        now = datetime(2026, 6, 2, 12, 0, tzinfo=IST)
        station = {
            "station_id": "SYNTHETIC", "station_name": "Synthetic station",
            "pm25": 42.5, "reading_timestamp": now.isoformat(),
        }
        summary = {
            "total_tracked_duration_minutes": 90,
            "activity_time_by_category_minutes": {"Walk": 60, "Travel": 30},
            "activity_exposure_proxy_by_category": {"Walk": 1.5, "Travel": 1.0},
            "activity_exposure_chart_reason": None,
            "exposure": {
                "estimated_proxy": 2.5, "time_weighted_pm25": 25.0,
                "valid_duration_hours": 0.1, "valid_interval_count": 2,
                "excluded_interval_count": 0, "coverage_status": "partial",
                "coverage_note": "Synthetic partial coverage.",
            },
        }
        recommendation = {
            "current_reading": {"pm25": 42.5, "timestamp_ist": now.isoformat(), "station_name": "Synthetic station"},
            "current_air_quality": [], "personal_exposure": [], "plan_ahead": [], "data_quality": [],
        }
        history_rows = [{
            "date_ist": f"2026-06-{day:02}", "exposure_proxy": 1.0,
            "weighted_mean_pm25": 20.0, "coverage_status": "partial", "valid_duration_hours": 0.1,
        } for day in range(1, 31)]
        trends = {
            "status": "ok",
            "rows": history_rows,
            "seven_day": {"rows": history_rows[-7:], "available": True, "valid_day_count": 7},
            "thirty_day": {"rows": history_rows, "available": True, "valid_day_count": 30},
            "minimum_point_rules": {"seven_day": 3, "thirty_day": 7},
            "recurring_activity_categories": [],
            "note": "Synthetic trend data.",
        }
        render(available, station, summary, {}, recommendation, trends)
        self.assertNotIn(("metric", "Rolling 24-hour PM2.5 mean", "45.12 µg/m³"), fake_st.messages)
        self.assertIn(("metric", "Latest hourly PM2.5 estimate", "42.50 µg/m³"), fake_st.messages)
        self.assertIn(("metric", "Today's cumulative exposure proxy", "2.5000 µg·h/m³"), fake_st.messages)
        self.assertEqual(len(fake_st.figures), 6)
        self.assertEqual(len(fake_st.figures[0].data), 6)
        self.assertEqual(list(fake_st.figures[1].data[0].x), ["Walk", "Travel"])
        self.assertEqual(list(fake_st.figures[1].data[0].y), [1.5, 1.0])
        self.assertIn("60.0%", list(fake_st.figures[1].data[0].text))
        rendered_text = " ".join(str(item) for item in fake_st.messages)
        self.assertIn("Intelligent Exposure-Aware Health Guidance", rendered_text)
        self.assertIn("WHO Global Air Quality Guidelines", rendered_text)
        self.assertIn("Original Indian NAAQS notification", rendered_text)
        self.assertIn("CAMS global forecast dataset", rendered_text)
        self.assertIn("Synthetic trend data", rendered_text)
        table = next(item[1] for item in fake_st.messages if item[0] == "table")
        self.assertEqual(table[0]["24-hour PM2.5"], "15 µg/m³")
        self.assertEqual(table[1]["Annual PM2.5"], "40 µg/m³")

        fake_st.messages.clear()
        fake_st.figures.clear()
        render({
            "status": "unavailable", "reason": "Only 5 readings.",
            "valid_hour_count": 5,
            "sources": [{"label": "Official CPCB", "url": CPCB_LIVE_ADVISORY_SOURCE}],
        })
        rendered_text = " ".join(str(item) for item in fake_st.messages)
        self.assertNotIn("Rolling 24-hour PM2.5 mean", rendered_text)
        self.assertNotIn("Estimated PM2.5-based category", rendered_text)
        self.assertNotIn("category unavailable", rendered_text)
        self.assertIn("Official local CPCB air-quality information", rendered_text)
        self.assertEqual(len(fake_st.figures), 1)
        self.assertEqual(len(fake_st.figures[0].data), 6)
        self.assertTrue(all("Current" not in str(trace.text) for trace in fake_st.figures[0].data))


if __name__ == "__main__":
    unittest.main()
