"""Synthetic tests for explainable exposure recommendations and history."""

import sqlite3
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from recommendation_engine import (
    DISCLAIMER,
    FORECAST_STABLE_TOLERANCE_UG_M3,
    build_exposure_aware_recommendations,
    build_historical_exposure_trends,
)

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 6, 30, 12, 0, tzinfo=IST)


def make_inputs():
    station = {
        "station_id": "SYNTHETIC",
        "station_name": "Synthetic station",
        "pm25": 45.0,
        "reading_timestamp": (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
    }
    guidance = {
        "status": "ok", "average_pm25": 80.0, "valid_hour_count": 20,
        "category": {"name": "Moderately polluted", "guidance": "Sensitive groups should take care."},
    }
    summary = {
        "total_tracked_duration_minutes": 270,
        "coverage_note": "Saved coverage is partial.",
        "activity_time_by_category_minutes": {"Walk": 30, "Travel": 240},
        "activity_exposure_proxy_by_category": {"Walk": 2.0, "Travel": 4.0},
        "activity_time_weighted_pm25_by_category": {"Walk": 4.0, "Travel": 1.0},
        "activity_exposure_chart_reason": None,
        "exposure": {
            "status": "ok", "estimated_proxy": 6.0,
            "time_weighted_pm25": 1.3333, "valid_duration_hours": 4.5,
            "valid_interval_count": 4, "excluded_interval_count": 1,
            "coverage_status": "partial", "coverage_note": "Valid for 3 hours.",
        },
    }
    forecast = {
        "status": "ok", "predicted_pm25": 60.0,
        "forecast_timestamp": (NOW + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
        "model_version": "synthetic-model",
    }
    return station, guidance, summary, forecast


class RecommendationRulesTests(unittest.TestCase):
    def test_exposure_units_and_weighted_mean_use_valid_hours(self):
        station, guidance, summary, forecast = make_inputs()
        result = build_exposure_aware_recommendations(station, guidance, summary, forecast, now=NOW)
        exposure = result["personal_exposure"][0]
        self.assertIn("6.0000 µg·h/m³ over 4.50 valid hours", exposure["explanation"])
        self.assertIn("1.33 µg/m³", exposure["explanation"])
        self.assertIn("not measured inhaled dose", exposure["supporting_input"])

    def test_missing_or_zero_valid_duration_does_not_create_exposure_mean(self):
        station, guidance, summary, forecast = make_inputs()
        summary["exposure"].update({"status": "ok", "estimated_proxy": 0.0, "valid_duration_hours": 0.0})
        result = build_exposure_aware_recommendations(station, guidance, summary, forecast, now=NOW)
        self.assertIn("unavailable", result["personal_exposure"][0]["title"].lower())
        summary["exposure"].update({"status": "no_valid_intervals", "estimated_proxy": None})
        result = build_exposure_aware_recommendations(station, guidance, summary, forecast, now=NOW)
        self.assertIn("unavailable", result["personal_exposure"][0]["title"].lower())

    def test_largest_activity_contribution_and_relative_concentration_are_reported(self):
        station, guidance, summary, forecast = make_inputs()
        result = build_exposure_aware_recommendations(station, guidance, summary, forecast, now=NOW)
        text = " ".join(item["explanation"] for item in result["personal_exposure"])
        self.assertIn("Travel contributed 66.7%", text)
        self.assertIn("Walk had the highest eligible time-weighted PM2.5 estimate", text)
        self.assertIn("longer recorded duration", text)
        self.assertEqual(result["activity_contributions"][0]["percentage"], 33.33333333333333)

    def test_incomplete_overlapping_activity_contributions_are_not_ranked(self):
        station, guidance, summary, forecast = make_inputs()
        summary["activity_exposure_proxy_by_category"] = None
        summary["activity_exposure_chart_reason"] = "Saved blocks overlap."
        result = build_exposure_aware_recommendations(station, guidance, summary, forecast, now=NOW)
        self.assertTrue(any("unavailable" in item["title"].lower() for item in result["personal_exposure"]))
        self.assertNotIn("Largest recorded activity contribution", " ".join(item["title"] for item in result["personal_exposure"]))

    def test_current_precautions_remain_even_when_exposure_is_low_and_forecast_improves(self):
        station, guidance, summary, forecast = make_inputs()
        summary["exposure"].update({"estimated_proxy": 0.01, "time_weighted_pm25": 0.01})
        forecast["predicted_pm25"] = 20.0
        result = build_exposure_aware_recommendations(station, guidance, summary, forecast, now=NOW)
        self.assertEqual(len(result["current_air_quality"]), 1)
        self.assertEqual(result["forecast_trend"], "decreasing")
        self.assertIn("current air-quality precautions still apply", result["plan_ahead"][0]["explanation"])

    def test_forecast_increasing_decreasing_and_stable_rules(self):
        cases = ((60.01, "increasing"), (29.99, "decreasing"), (50.0, "approximately stable"))
        self.assertEqual(FORECAST_STABLE_TOLERANCE_UG_M3, 5.0)
        for predicted, expected in cases:
            with self.subTest(predicted=predicted):
                station, guidance, summary, forecast = make_inputs()
                forecast["predicted_pm25"] = predicted
                result = build_exposure_aware_recommendations(station, guidance, summary, forecast, now=NOW)
                self.assertEqual(result["forecast_trend"], expected)
                self.assertIn("model estimate", result["plan_ahead"][0]["explanation"])

    def test_missing_stale_future_and_station_mismatched_forecasts_are_unavailable(self):
        for change in (
            {"status": "unavailable", "predicted_pm25": None, "forecast_timestamp": None},
            {"status": "ok", "predicted_pm25": 50, "forecast_timestamp": (NOW - timedelta(hours=1)).isoformat()},
            {"status": "ok", "predicted_pm25": 50, "forecast_timestamp": (NOW + timedelta(hours=3)).isoformat()},
            {"status": "ok", "predicted_pm25": 50, "forecast_timestamp": (NOW + timedelta(hours=1)).isoformat(), "station_id": "OTHER"},
        ):
            with self.subTest(change=change):
                station, guidance, summary, _ = make_inputs()
                result = build_exposure_aware_recommendations(station, guidance, summary, change, now=NOW)
                self.assertIsNone(result["forecast_trend"])
                self.assertTrue(any("Forecast-based suggestion unavailable" == item["title"] for item in result["data_quality"]))

    def test_stale_latest_reading_is_not_used_for_forecast_comparison(self):
        station, guidance, summary, forecast = make_inputs()
        station["reading_timestamp"] = (NOW - timedelta(hours=4)).isoformat()
        result = build_exposure_aware_recommendations(station, guidance, summary, forecast, now=NOW)
        self.assertIsNone(result["current_reading"]["pm25"])
        self.assertIsNone(result["forecast_trend"])
        self.assertTrue(any(item["title"] == "Latest hourly estimate unavailable" for item in result["data_quality"]))

    def test_guidance_unavailable_keeps_data_quality_state_without_medical_risk(self):
        station, _, summary, forecast = make_inputs()
        result = build_exposure_aware_recommendations(
            station, {"status": "unavailable", "reason": "Only 5 readings."},
            summary, forecast, now=NOW,
        )
        self.assertEqual(result["current_air_quality"], [])
        self.assertTrue(any("16 distinct" in item["supporting_input"] for item in result["data_quality"]))
        self.assertNotIn("risk_score", result)
        self.assertIn("diagnose medical conditions", DISCLAIMER)

    def test_history_pattern_is_weighted_by_valid_hours_and_limited_to_recorded_days(self):
        station, guidance, summary, forecast = make_inputs()
        history_rows = [
            {"weighted_mean_pm25": 20.0, "valid_duration_hours": 1.0},
            {"weighted_mean_pm25": 40.0, "valid_duration_hours": 3.0},
            {"weighted_mean_pm25": None, "valid_duration_hours": 0.0},
        ]
        history = {
            "seven_day": {"available": True, "rows": history_rows},
        }
        result = build_exposure_aware_recommendations(
            station, guidance, summary, forecast, now=NOW, historical_trends=history
        )
        item = next(item for item in result["personal_exposure"] if item["type"] == "historical_exposure")
        self.assertIn("35.00 µg/m³ over 4.00 valid hours", item["explanation"])
        self.assertIn("untracked time is not extrapolated", item["supporting_input"])


class HistoricalTrendTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")

    def tearDown(self):
        self.conn.close()

    @staticmethod
    def _summary_for_day(day, conn=None):
        valid = day.day >= 24
        return {
            "total_tracked_duration_minutes": 45 if valid else 0,
            "tracked_coverage_percent": 3.1 if valid else 0,
            "activity_time_by_category_minutes": {"Walk": 45} if valid else {},
            "activity_exposure_proxy_by_category": {"Walk": 0.75} if valid else None,
            "exposure": {
                "status": "ok" if valid else "no_valid_intervals",
                "estimated_proxy": 1.5 if valid else None,
                "time_weighted_pm25": 30.0 if valid else None,
                "valid_duration_hours": 0.05 if valid else 0,
                "coverage_status": "partial" if valid else "unavailable",
                "coverage_note": "Synthetic coverage.",
            },
        }

    def test_history_reuses_daily_summary_and_builds_ist_windows_and_recurring_categories(self):
        with patch("recommendation_engine.build_daily_summary", side_effect=self._summary_for_day) as summarize:
            result = build_historical_exposure_trends(date(2026, 6, 30), conn=self.conn)
        self.assertEqual(summarize.call_count, 30)
        self.assertEqual(result["rows"][0]["date_ist"], "2026-06-01")
        self.assertEqual(result["rows"][-1]["date_ist"], "2026-06-30")
        self.assertTrue(result["seven_day"]["available"])
        self.assertEqual(result["seven_day"]["valid_day_count"], 7)
        self.assertTrue(result["thirty_day"]["available"])
        self.assertEqual(result["recurring_activity_categories"][0]["days_recorded"], 7)
        self.assertEqual(result["rows"][0]["exposure_proxy"], None)

    def test_insufficient_historical_data_produces_unavailable_trend_windows(self):
        def empty(_day, conn=None):
            return {
                "exposure": {"status": "no_valid_intervals", "estimated_proxy": None, "valid_duration_hours": 0},
                "activity_exposure_proxy_by_category": None,
                "activity_time_by_category_minutes": {},
            }
        with patch("recommendation_engine.build_daily_summary", side_effect=empty):
            result = build_historical_exposure_trends(date(2026, 6, 30), conn=self.conn)
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["seven_day"]["available"])
        self.assertFalse(result["thirty_day"]["available"])


if __name__ == "__main__":
    unittest.main()
