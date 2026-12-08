"""Isolated tests for next-hour model feature preparation and failures."""

import unittest
from unittest.mock import patch

import numpy as np

import forecaster


class FakePipeline:
    def __init__(self, output=52.34, error=None):
        self.output = output
        self.error = error
        self.features = None

    def predict(self, features):
        self.features = features
        if self.error:
            raise self.error
        return [self.output]


class ForecasterTests(unittest.TestCase):
    def setUp(self):
        self.inputs = {
            "cpcb_site_code": "site_test",
            "timestamp": "2026-12-09 08:00:00",
            "pm25": 40.0,
            "pm25_lag_1h": 36.0,
            "pm25_lag_2h": 30.0,
            "pm25_lag_3h": 25.0,
            "temperature": 22.0,
            "humidity": 60.0,
            "wind_speed": 1.2,
            "wind_direction": 90.0,
        }

    def test_success_builds_expected_pipeline_features_and_timestamp(self):
        model = FakePipeline()
        with patch.object(forecaster, "_load_model_and_version", return_value=(model, "test")):
            result = forecaster.predict_next_hour(self.inputs)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["predicted_pm25"], 52.34)
        self.assertEqual(result["forecast_timestamp"], "2026-12-09 09:00:00")
        self.assertEqual(list(model.features.columns), forecaster.FEATURE_COLS)
        row = model.features.iloc[0]
        self.assertEqual(row["pm25_rolling_mean_3h"], (40 + 36 + 30) / 3)
        self.assertEqual(row["pm25_diff_1h"], 4)
        self.assertEqual(row["cpcb_site_code"], "site_test")

    def test_missing_optional_features_remain_nan_for_saved_pipeline(self):
        model = FakePipeline()
        inputs = {**self.inputs, "temperature": None, "pm25_lag_2h": None}
        with patch.object(forecaster, "_load_model_and_version", return_value=(model, "test")):
            result = forecaster.predict_next_hour(inputs)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(np.isnan(model.features.iloc[0]["temperature"]))
        self.assertTrue(np.isnan(model.features.iloc[0]["pm25_lag_2h"]))

    def test_missing_required_inputs_and_invalid_timestamp_are_unavailable(self):
        for inputs in (
            {**self.inputs, "pm25": None},
            {**self.inputs, "cpcb_site_code": None},
            {**self.inputs, "timestamp": "not-a-time"},
            {**self.inputs, "timestamp": None},
            {**self.inputs, "pm25": float("inf")},
        ):
            with self.subTest(inputs=inputs):
                result = forecaster.predict_next_hour(inputs)
                self.assertEqual(result["status"], "unavailable")
                self.assertIsNone(result["predicted_pm25"])
                self.assertTrue(result["reason"])

    def test_missing_or_failed_model_load_is_unavailable(self):
        with patch.object(forecaster, "_load_model_and_version", return_value=(None, "none")):
            result = forecaster.predict_next_hour(self.inputs)
        self.assertEqual(result["status"], "unavailable")
        with patch.object(forecaster, "_load_model_and_version", side_effect=OSError("load failed")):
            result = forecaster.predict_next_hour(self.inputs)
        self.assertEqual(result["status"], "unavailable")

    def test_prediction_exception_and_non_finite_outputs_are_unavailable(self):
        for model in (FakePipeline(error=RuntimeError("failure")), FakePipeline(float("nan")), FakePipeline(float("inf"))):
            with self.subTest(model=model):
                with patch.object(forecaster, "_load_model_and_version", return_value=(model, "test")):
                    result = forecaster.predict_next_hour(self.inputs)
                self.assertEqual(result["status"], "unavailable")
                self.assertIsNone(result["predicted_pm25"])


if __name__ == "__main__":
    unittest.main()
