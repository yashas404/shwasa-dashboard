"""In-memory database tests for station-specific forecast input collection."""

import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import forecast_service


class ForecastServiceTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("""CREATE TABLE environmental_readings (
            id INTEGER PRIMARY KEY, timestamp TEXT, station_id TEXT, pm25 REAL,
            temperature REAL, humidity REAL, wind_speed REAL, wind_direction REAL
        )""")
        self.station = {
            "station_id": "ST_A",
            "cpcb_site_code": "site_a",
            "reading_timestamp": "2026-12-09 08:00:00",
        }
        for hour, pm in ((5, 20), (6, 25), (7, 30), (8, 35)):
            self._insert(f"2026-12-09 {hour:02}:00:00", "ST_A", pm,
                         21 if hour == 8 else None, 55 if hour == 8 else None,
                         1.1 if hour == 8 else None, 180 if hour == 8 else None)
        # An unrelated station has a newer reading and must never become an input.
        self._insert("2026-12-09 08:00:00", "ST_B", 999, 99, 99, 99, 99)

    def tearDown(self):
        self.conn.close()

    def _insert(self, timestamp, station_id, pm25, temp, humidity, wind, direction):
        self.conn.execute(
            "INSERT INTO environmental_readings "
            "(timestamp, station_id, pm25, temperature, humidity, wind_speed, wind_direction) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (timestamp, station_id, pm25, temp, humidity, wind, direction),
        )
        self.conn.commit()

    def test_features_use_only_selected_station_current_weather_and_lags(self):
        features = forecast_service.collect_forecast_inputs(self.station, self.conn)
        self.assertEqual(features, {
            "cpcb_site_code": "site_a", "timestamp": "2026-12-09 08:00:00",
            "pm25": 35.0, "temperature": 21.0, "humidity": 55.0,
            "wind_speed": 1.1, "wind_direction": 180.0,
            "pm25_lag_1h": 30.0, "pm25_lag_2h": 25.0, "pm25_lag_3h": 20.0,
        })
        self.assertNotIn("user_location", features)
        self.assertNotIn("latitude", features)
        self.assertNotIn("longitude", features)

    def test_missing_hour_breaks_lag_segment(self):
        self.conn.execute("DELETE FROM environmental_readings WHERE station_id='ST_A' AND timestamp='2026-12-09 07:00:00'")
        self.conn.commit()
        features = forecast_service.collect_forecast_inputs(self.station, self.conn)
        self.assertIsNone(features["pm25_lag_1h"])
        self.assertIsNone(features["pm25_lag_2h"])
        self.assertIsNone(features["pm25_lag_3h"])

    def test_missing_station_or_current_reading_is_unavailable(self):
        self.assertEqual(forecast_service.get_next_hour_forecast(None)["status"], "unavailable")
        missing = {**self.station, "station_id": "ST_MISSING"}
        self.assertEqual(forecast_service.get_next_hour_forecast(missing)["status"], "unavailable")
        self._insert("2026-12-09 08:00:00", "ST_NULL", None, None, None, None, None)
        null_current = {**self.station, "station_id": "ST_NULL", "cpcb_site_code": "site_null"}
        self.assertEqual(forecast_service.get_next_hour_forecast(null_current)["status"], "unavailable")

    def test_collected_database_features_reach_model_prediction(self):
        expected = forecast_service.collect_forecast_inputs(self.station, self.conn)
        with patch.object(forecast_service, "collect_forecast_inputs", return_value=expected), \
             patch.object(forecast_service, "predict_next_hour", return_value={"status": "ok"}) as predict:
            result = forecast_service.get_next_hour_forecast(self.station)
        predict.assert_called_once_with(expected)
        self.assertEqual(result["status"], "ok")

    def test_prediction_import_or_runtime_failure_is_unavailable(self):
        with patch.object(forecast_service, "collect_forecast_inputs", return_value={}), \
             patch.object(forecast_service, "predict_next_hour", side_effect=ImportError("model dependency unavailable")):
            result = forecast_service.get_next_hour_forecast(self.station)
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["predicted_pm25"])
        self.assertIn("model dependency", result["reason"])


class DashboardForecastIntegrationTests(unittest.TestCase):
    def test_dashboard_uses_forecast_service_and_no_demo_forecast(self):
        source = Path(__file__).with_name("app.py").read_text(encoding="utf-8")
        self.assertIn("from forecast_service import get_next_hour_forecast", source)
        self.assertIn("forecast_info = get_next_hour_forecast(selected_station)", source)
        self.assertIn("render_forecast_section(forecast_info)", source)
        self.assertIn("Predicted PM2.5", source)
        self.assertIn("Forecast for {timestamp} IST", source)
        self.assertNotIn("get_forecast_data", source)
        self.assertNotIn("Sample Demo Data", source)


if __name__ == "__main__":
    unittest.main()
