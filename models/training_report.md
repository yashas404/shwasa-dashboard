# SHWASA Module 4 — PM2.5 Forecasting Training Report

## 1. Row Retention Audit
- **Initial dataset rows:** 77,949
- **Rows dropped (`target_pm25_1h` is NaN):** 6,838
- **Total retained rows:** 71,111 (91.23%)
- **Train split (Nov 2023–Feb 2025):** 48,258 rows (2023-11-01 00:00:00 to 2025-02-28 21:00:00)
- **Test split (Nov 2025–Feb 2026):** 22,853 rows (2025-11-01 00:00:00 to 2026-02-28 21:00:00)
- **Global `dropna()` used:** No — zero rows were dropped for missing weather or lag features.

## 2. Missing-Value Strategy
1. **Causal short-gap weather fill:** Applied forward-fill capped at `limit=2` hours strictly within each `(cpcb_site_code, segment_id)` (never across stations or the 8-month seasonal gaps).
2. **Model-level missing handling:**
   - `HistGradientBoostingRegressor`: native `NaN` split routing (`passthrough` numeric features).
   - `RandomForestRegressor` & `ExtraTreesRegressor`: `SimpleImputer(strategy='median', add_indicator=True)` fit strictly on the training split inside `sklearn.pipeline.Pipeline`.
3. **Inference (`forecaster.py`):** Maps `None` inputs to `np.nan` and computes `pm25_rolling_mean_3h` over available `[pm25, pm25_lag_1h, pm25_lag_2h]` values without dropping or failing.

| Feature | Raw Missing % | After `ffill(limit=2)` % | Training/Inference Handling |
|---|---:|---:|---|
| `pm25` | 8.74% | 8.74% | Retained (not ffilled); native NaN / imputer+indicator |
| `temperature` | 10.23% | 9.69% | Causal ffill(limit=2) within station+season; native NaN / median+indicator in Pipeline |
| `humidity` | 9.04% | 7.90% | Causal ffill(limit=2) within station+season; native NaN / median+indicator in Pipeline |
| `wind_speed` | 34.69% | 34.07% | Causal ffill(limit=2) within station+season; native NaN / median+indicator in Pipeline |
| `wind_direction` | 18.29% | 15.91% | Causal ffill(limit=2) within station+season; native NaN / median+indicator in Pipeline |
| `pm25_lag_1h/2h/3h`, `pm25_diff_1h` | — | — | Strictly 1h consecutive within station+season; native NaN / median+indicator in Pipeline |
| `pm25_rolling_mean_3h` | — | — | 3h causal mean (min_periods=1) over [pm25, lag_1h, lag_2h] |

## 3. Model Comparison Table (2025–2026 Test Split)

| Model | Test Rows | MAE (µg/m³) | RMSE (µg/m³) | R² | Selected |
|---|---:|---:|---:|---:|:---:|
| Persistence Baseline (t -> t+1) | 22,560 | 5.7597 | 18.6446 | 0.5591 |  |
| HistGradientBoostingRegressor | 22,853 | 6.2135 | 21.2500 | 0.4880 |  |
| RandomForestRegressor | 22,853 | 6.2177 | 20.2861 | 0.5334 |  |
| ExtraTreesRegressor | 22,853 | 6.1353 | 19.4179 | 0.5725 | **WINNER** |

> **Matched-row verification (`pm25` non-NaN subset, n=22,560):** Persistence MAE=5.7597, RMSE=18.6446, R²=0.5591 vs. ExtraTreesRegressor MAE=5.6629, RMSE=16.7796, R²=0.6429.

## 4. Per-Station Breakdown (ExtraTreesRegressor)

| Station | CPCB Site Code | Test Rows | MAE (µg/m³) | RMSE (µg/m³) | R² |
|---|---|---:|---:|---:|---:|
| BAPU | `site_1553` | 1,566 | 4.3890 | 6.0693 | 0.8070 |
| BTML | `site_162` | 2,712 | 3.7872 | 6.3831 | 0.7929 |
| HEBB | `site_1554` | 2,803 | 5.4216 | 10.6074 | 0.8079 |
| HOMB | `site_1555` | 2,825 | 2.6277 | 3.7459 | 0.9239 |
| JAYA | `site_1556` | 2,750 | 4.1802 | 6.6947 | 0.8684 |
| PEEN | `site_163` | 2,723 | 6.3151 | 8.1011 | -0.0361 |
| RVCE | `site_5678` | 2,421 | 17.4647 | 53.1865 | 0.3265 |
| SHIV | `site_5686` | 2,353 | 6.8195 | 17.4111 | 0.6772 |
| SILK | `site_1558` | 2,700 | 4.9726 | 9.2259 | 0.7568 |

## 5. Top Feature Importances (Permutation MAE Impact on Test Split — ExtraTreesRegressor)

| Rank | Feature | Mean MAE Increase (µg/m³) | Std |
|---:|---|---:|---:|
| 1 | `pm25` | 14.9742 | 0.0448 |
| 2 | `pm25_rolling_mean_3h` | 1.6178 | 0.0112 |
| 3 | `pm25_lag_1h` | 0.4315 | 0.0138 |
| 4 | `pm25_diff_1h` | 0.1539 | 0.0056 |
| 5 | `pm25_lag_2h` | 0.0884 | 0.0017 |
| 6 | `hour_sin` | 0.0803 | 0.0069 |
| 7 | `pm25_lag_3h` | 0.0758 | 0.0034 |
| 8 | `hour_cos` | 0.0659 | 0.0096 |
| 9 | `wind_speed` | 0.0185 | 0.0043 |
| 10 | `wind_direction` | 0.0091 | 0.0019 |

## 6. Inference Smoke Test & Re-run Commands

- **Saved model artifact:** `models\pm25_forecaster.joblib` (18.30 MB)
- **Full-feature `predict_next_hour()` output:** `{"predicted_pm25": 47.9, "forecast_timestamp": "2026-01-15 09:00:00", "model_version": "1.0.0", "status": "ok"}`
- **Missing-weather/lags `predict_next_hour()` output:** `{"predicted_pm25": 60.61, "forecast_timestamp": "2026-01-15 22:00:00", "model_version": "1.0.0", "status": "ok"}`

### PowerShell Re-run Commands
```powershell
.\.venv\Scripts\python.exe train_forecaster.py
.\.venv\Scripts\python.exe forecaster.py
```
