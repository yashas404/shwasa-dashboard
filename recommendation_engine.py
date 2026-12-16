"""Deterministic, evidence-aware exposure insights for the SHWASA dashboard.

This module presents recorded estimates and general precautions. It does not
calculate medical risk or infer behavior from GPS coordinates.
"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from daily_summary import build_daily_summary
from database import get_connection
from health_guidance import HEALTH_ADVISORY_SOURCE, IST

WHO_SOURCE = "https://www.who.int/publications/i/item/9789240034433"
NAAQS_SOURCE = "https://cpc.parivesh.nic.in/writereaddata/ENV/envstandard/envstandard26.pdf"
OPEN_METEO_SOURCE = "https://open-meteo.com/en/docs/air-quality-api"
CAMS_SOURCE = "https://ads.atmosphere.copernicus.eu/datasets/cams-global-atmospheric-composition-forecasts?tab=overview"
MAX_INPUT_AGE = timedelta(hours=3)
FORECAST_STABLE_TOLERANCE_UG_M3 = 5.0

DISCLAIMER = (
    "SHWASA provides educational air pollution awareness and exposure-reduction suggestions "
    "based on estimated environmental data. It does not measure actual inhaled dose, diagnose "
    "medical conditions, or predict individual health outcomes. Follow official public-health "
    "advisories and consult a qualified healthcare professional for medical concerns."
)


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _parse_ist(value: Any) -> datetime | None:
    try:
        result = datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        return None
    if result.tzinfo is None:
        return result.replace(tzinfo=IST)
    return result.astimezone(IST)


def _insight(title, explanation, supporting_input, recommendation_type, sources=()):
    return {
        "title": title,
        "explanation": explanation,
        "supporting_input": supporting_input,
        "type": recommendation_type,
        "sources": list(sources),
    }


def build_exposure_aware_recommendations(
    station_info: dict[str, Any] | None,
    guidance: dict[str, Any] | None,
    daily_summary: dict[str, Any] | None,
    forecast: dict[str, Any] | None,
    now: datetime | None = None,
    historical_trends: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Combine current ambient data, reliable exposure summaries and forecast.

    Forecast trend tolerance is an application display rule, not a health
    threshold. Forecast values are never classified with 24-hour breakpoints.
    """
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)

    current_value = None
    current_time = None
    station_name = None
    current_stale = True
    if isinstance(station_info, dict):
        current_value = _number(station_info.get("pm25"))
        current_time = _parse_ist(station_info.get("reading_timestamp"))
        station_name = station_info.get("station_name")
        current_stale = (
            current_time is None
            or current_time > now
            or now - current_time > MAX_INPUT_AGE
        )
        if current_stale:
            current_value = None

    current_precautions = []
    personal_insights = []
    plan_ahead = []
    data_quality = []

    category = (guidance or {}).get("category") if (guidance or {}).get("status") == "ok" else None
    if category:
        current_precautions.append(_insight(
            "Current 24-hour PM2.5-based precaution",
            category.get("guidance", "Follow official local air-quality advisories."),
            f"{category.get('name')} from a rolling 24-hour PM2.5 mean of "
            f"{float(guidance['average_pm25']):.2f} µg/m³ using "
            f"{guidance.get('valid_hour_count', 0)} distinct readings.",
            "current_air_quality",
            (HEALTH_ADVISORY_SOURCE,),
        ))
    else:
        data_quality.append(_insight(
            "24-hour category unavailable",
            (guidance or {}).get("reason") or "There is not enough recent station data to classify the rolling mean.",
            "A category requires at least 16 distinct valid hourly readings and a fresh latest reading.",
            "data_quality",
        ))
    if current_value is not None:
        data_quality.append(_insight(
            "Latest hourly estimate",
            f"{current_value:.2f} µg/m³ at {current_time.isoformat()} (IST) from {station_name or 'the selected station'}. "
            "This hourly estimate is shown separately and is not classified using 24-hour bands.",
            "Selected-station reading; Open-Meteo/CAMS modelled data.",
            "data_quality",
            (OPEN_METEO_SOURCE,),
        ))
    elif station_info:
        data_quality.append(_insight(
            "Latest hourly estimate unavailable",
            "The selected station reading is missing, invalid, in the future, or older than three hours.",
            "Latest reading freshness policy: three hours.",
            "data_quality",
        ))
    else:
        data_quality.append(_insight(
            "Selected station unavailable",
            "A latest ambient PM2.5 estimate cannot be shown until a station is selected.",
            "No selected station was supplied to the recommendation service.",
            "data_quality",
        ))

    summary = daily_summary or {}
    exposure = summary.get("exposure") or {}
    proxy = _number(exposure.get("estimated_proxy"))
    weighted = _number(exposure.get("time_weighted_pm25"))
    valid_hours = _number(exposure.get("valid_duration_hours")) or 0.0
    exposure_available = exposure.get("status") == "ok" and proxy is not None and valid_hours > 0
    if exposure_available:
        personal_insights.append(_insight(
            "Recorded exposure summary",
            f"The recorded cumulative concentration-time proxy is {proxy:.4f} µg·h/m³ over "
            f"{valid_hours:.2f} valid hours. The tracked-time weighted mean is "
            f"{weighted:.2f} µg/m³." if weighted is not None else
            f"The recorded cumulative concentration-time proxy is {proxy:.4f} µg·h/m³ over {valid_hours:.2f} valid hours; weighted mean is unavailable.",
            f"{exposure.get('valid_interval_count', 0)} valid intervals; coverage: "
            f"{exposure.get('coverage_status', 'unavailable')}. This is an estimate, not measured inhaled dose or a clinical risk score.",
            "personal_exposure",
        ))
    else:
        personal_insights.append(_insight(
            "Recorded exposure summary unavailable",
            "No valid time-weighted exposure estimate is available for this IST day.",
            exposure.get("coverage_note") or "Missing and excluded intervals are not counted as zero.",
            "personal_exposure",
        ))

    category_proxy = summary.get("activity_exposure_proxy_by_category")
    category_means = summary.get("activity_time_weighted_pm25_by_category")
    activity_contributions = []
    if category_proxy:
        total_contribution = sum(_number(value) or 0.0 for value in category_proxy.values())
        if total_contribution > 0:
            category_durations = summary.get("activity_time_by_category_minutes") or {}
            for activity_name, amount in category_proxy.items():
                activity_contributions.append({
                    "category": activity_name,
                    "exposure_proxy": float(amount),
                    "percentage": float(amount) / total_contribution * 100.0,
                    "duration_minutes": category_durations.get(activity_name),
                    "weighted_mean_pm25": (category_means or {}).get(activity_name),
                })
            ranked = sorted(category_proxy.items(), key=lambda item: (-float(item[1]), str(item[0])))
            name, amount = ranked[0]
            share = float(amount) / total_contribution * 100.0
            personal_insights.append(_insight(
                "Largest recorded activity contribution",
                f"{name} contributed {share:.1f}% of the exposure proxy across eligible recorded activity blocks.",
                f"{float(amount):.4f} of {total_contribution:.4f} µg·h/m³; contributions are available only for complete exact matches without overlapping blocks.",
                "activity_exposure",
            ))
            if category_means:
                if len(category_means) > 1:
                    mean_across_categories = sum(float(value) for value in category_means.values()) / len(category_means)
                    relatively_higher = [
                        key for key, value in category_means.items()
                        if float(value) > mean_across_categories
                    ]
                    if relatively_higher:
                        personal_insights.append(_insight(
                            "Relatively higher estimated concentrations",
                            ", ".join(relatively_higher)
                            + " had eligible category means above the average across these recorded categories. "
                            "This is a comparison within today's matched activity data, not a health threshold.",
                            "Complete exact-match, non-overlapping activity blocks only.",
                            "activity_exposure",
                        ))
                highest_mean = max(category_means, key=lambda key: float(category_means[key]))
                longest = max(
                    (summary.get("activity_time_by_category_minutes") or {}),
                    key=lambda key: float((summary.get("activity_time_by_category_minutes") or {}).get(key, 0)),
                    default=None,
                )
                if highest_mean != name:
                    personal_insights.append(_insight(
                        "Concentration and duration differ by activity",
                        f"{highest_mean} had the highest eligible time-weighted PM2.5 estimate "
                        f"({float(category_means[highest_mean]):.2f} µg/m³), while {name} had the largest accumulated proxy. "
                        "A larger cumulative contribution can reflect longer recorded duration as well as concentration.",
                        "Eligible saved activity blocks with complete exact PM2.5 matches.",
                        "activity_exposure",
                    ))
                elif longest == name:
                    personal_insights.append(_insight(
                        "Recorded duration contributes to the total",
                        f"{name} also had the most recorded activity time ({float((summary.get('activity_time_by_category_minutes') or {})[name]):.0f} min), so duration contributes to its accumulated proxy.",
                        "Recorded duration and complete activity-block exposure proxies.",
                        "activity_exposure",
                    ))
    else:
        personal_insights.append(_insight(
            "Activity-wise contributions unavailable",
            summary.get("activity_exposure_chart_reason") or "Saved activity exposure contributions are incomplete.",
            "Activity contributions require complete exact matches and non-overlapping intervals.",
            "data_quality",
        ))

    history = historical_trends or {}
    week = history.get("seven_day") or {}
    if week.get("available"):
        valid_rows = [
            row for row in week.get("rows", [])
            if _number(row.get("weighted_mean_pm25")) is not None
            and (_number(row.get("valid_duration_hours")) or 0) > 0
        ]
        hours = sum(float(row["valid_duration_hours"]) for row in valid_rows)
        weighted_proxy = sum(
            float(row["weighted_mean_pm25"]) * float(row["valid_duration_hours"])
            for row in valid_rows
        )
        if hours > 0:
            personal_insights.append(_insight(
                "Recent tracked-hour pattern",
                f"Across {len(valid_rows)} days with valid records in the selected 7-day window, "
                f"the combined tracked-time weighted PM2.5 mean was {weighted_proxy / hours:.2f} µg/m³ "
                f"over {hours:.2f} valid hours.",
                "Valid exposure intervals only; day coverage varies and untracked time is not extrapolated.",
                "historical_exposure",
            ))

    coverage_note = summary.get("coverage_note") or exposure.get("coverage_note")
    if coverage_note:
        data_quality.append(_insight(
            "Daily coverage",
            coverage_note,
            f"Recorded activity: {summary.get('total_tracked_duration_minutes', 0)} minutes; valid PM2.5 exposure duration: {valid_hours:.2f} hours.",
            "data_quality",
        ))
    if exposure.get("excluded_interval_count"):
        data_quality.append(_insight(
            "Incomplete or excluded exposure intervals",
            f"{exposure['excluded_interval_count']} interval(s) were excluded or incomplete. Missing data was not treated as zero.",
            exposure.get("coverage_note") or "Only valid matched durations enter the exposure calculation.",
            "data_quality",
        ))

    forecast_info = forecast or {}
    predicted = _number(forecast_info.get("predicted_pm25"))
    forecast_time = _parse_ist(forecast_info.get("forecast_timestamp"))
    forecast_valid = (
        forecast_info.get("status") == "ok"
        and predicted is not None
        and forecast_time is not None
        and forecast_time > now
        and forecast_time <= now + timedelta(hours=2)
        and (
            not forecast_info.get("station_id")
            or (
                isinstance(station_info, dict)
                and forecast_info.get("station_id") == station_info.get("station_id")
            )
        )
    )
    trend = None
    if forecast_valid and current_value is not None and not current_stale:
        delta = predicted - current_value
        if delta > FORECAST_STABLE_TOLERANCE_UG_M3:
            trend = "increasing"
            explanation = "PM2.5 is predicted to increase over the next hour. Consider official local forecasts when planning optional outdoor activity."
        elif delta < -FORECAST_STABLE_TOLERANCE_UG_M3:
            trend = "decreasing"
            explanation = "PM2.5 is predicted to decrease over the next hour, but current air-quality precautions still apply."
        else:
            trend = "approximately stable"
            explanation = "The next-hour prediction is within the application's ±5 µg/m³ stable band. Current precautions still apply."
        plan_ahead.append(_insight(
            f"Next-hour outlook: {trend}",
            explanation + " This is a model estimate and is not guaranteed.",
            f"Latest selected-station estimate {current_value:.2f} µg/m³; predicted {predicted:.2f} µg/m³ for {forecast_time.isoformat()} IST.",
            "forecast",
            (OPEN_METEO_SOURCE,),
        ))
    else:
        reason = forecast_info.get("reason") or "A fresh matching forecast and current station reading are required for a trend comparison."
        data_quality.append(_insight(
            "Forecast-based suggestion unavailable",
            reason,
            "Forecast unavailable, stale, invalid, or not aligned to the selected station/time.",
            "data_quality",
        ))

    data_quality.append(_insight(
        "Model and exposure limitations",
        "Open-Meteo/CAMS readings are modelled estimates. A nearby grid or station may differ from personal conditions; indoor levels can differ from outdoor levels. The cumulative proxy is concentration × valid tracked time, not inhaled dose, a personal allowance, or a health-risk score.",
        "Breathing rate, microenvironment, incomplete tracking, and individual susceptibility are not measured.",
        "data_quality",
        (OPEN_METEO_SOURCE,),
    ))

    return {
        "current_reading": {
            "pm25": current_value,
            "timestamp_ist": current_time.isoformat() if current_time and not current_stale else None,
            "station_name": station_name,
            "provider": "Open-Meteo/CAMS modelled estimate",
        },
        "activity_contributions": activity_contributions,
        "forecast_trend": trend,
        "current_air_quality": current_precautions,
        "personal_exposure": personal_insights,
        "plan_ahead": plan_ahead,
        "data_quality": data_quality,
        "disclaimer": DISCLAIMER,
        "forecast_stable_tolerance_ug_m3": FORECAST_STABLE_TOLERANCE_UG_M3,
    }


def build_historical_exposure_trends(
    target_date_ist: date | None = None,
    conn=None,
    days: int = 30,
    minimum_7_day_points: int = 3,
    minimum_30_day_points: int = 7,
) -> dict[str, Any]:
    """Reuse daily summary calculations to build coverage-aware history rows.

    Minimum point counts control whether a chart is shown; they are display
    sufficiency rules, not health or exposure-risk thresholds.
    """
    if target_date_ist is None:
        target_date_ist = datetime.now(IST).date()
    if isinstance(target_date_ist, datetime) or not isinstance(target_date_ist, date):
        raise TypeError("target_date_ist must be an IST calendar date")
    if days < 30:
        raise ValueError("At least 30 days are required to supply both trend windows")
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()
    start_date = target_date_ist - timedelta(days=days - 1)
    rows = []
    try:
        for day_offset in range(days):
            day = start_date + timedelta(days=day_offset)
            summary = build_daily_summary(day, conn=conn)
            exposure = summary.get("exposure") or {}
            valid = (
                exposure.get("status") == "ok"
                and _number(exposure.get("estimated_proxy")) is not None
                and (_number(exposure.get("valid_duration_hours")) or 0) > 0
            )
            rows.append({
                "date_ist": day.isoformat(),
                "exposure_proxy": _number(exposure.get("estimated_proxy")) if valid else None,
                "weighted_mean_pm25": _number(exposure.get("time_weighted_pm25")) if valid else None,
                "valid_duration_hours": _number(exposure.get("valid_duration_hours")) or 0.0,
                "coverage_status": exposure.get("coverage_status", "unavailable"),
                "coverage_note": exposure.get("coverage_note"),
                "tracked_duration_minutes": _number(summary.get("total_tracked_duration_minutes")) or 0.0,
                "tracked_coverage_percent": _number(summary.get("tracked_coverage_percent")) or 0.0,
                "activity_exposure_proxy_by_category": summary.get("activity_exposure_proxy_by_category"),
                "activity_time_by_category_minutes": summary.get("activity_time_by_category_minutes") or {},
            })
    finally:
        if owns_conn:
            conn.close()

    recent7 = rows[-7:]
    valid7 = sum(row["exposure_proxy"] is not None for row in recent7)
    valid30 = sum(row["exposure_proxy"] is not None for row in rows)
    category_days: dict[str, int] = {}
    category_proxy: dict[str, float] = {}
    for row in rows:
        contributions = row.get("activity_exposure_proxy_by_category") or {}
        for category_name, value in contributions.items():
            category_days[category_name] = category_days.get(category_name, 0) + 1
            category_proxy[category_name] = category_proxy.get(category_name, 0.0) + float(value)
    recurring = sorted(
        ({"category": name, "days_recorded": count, "recorded_proxy_total": round(category_proxy[name], 4)}
         for name, count in category_days.items()),
        key=lambda item: (-item["days_recorded"], item["category"]),
    )
    return {
        "status": "ok" if valid30 else "unavailable",
        "rows": rows,
        "seven_day": {
            "rows": recent7,
            "valid_day_count": valid7,
            "available": valid7 >= minimum_7_day_points,
        },
        "thirty_day": {
            "rows": rows,
            "valid_day_count": valid30,
            "available": valid30 >= minimum_30_day_points,
        },
        "recurring_activity_categories": recurring,
        "minimum_point_rules": {
            "seven_day": minimum_7_day_points,
            "thirty_day": minimum_30_day_points,
        },
        "note": (
            "Daily totals use only valid recorded exposure intervals. Compare totals with each day's coverage; "
            "weighted means are shown alongside them. These short records do not establish annual exposure or health risk."
        ),
    }
