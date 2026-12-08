"""
SHWASA – Personal Air-Quality Exposure Tracking System
Frontend UI Prototype

Built with Streamlit, Plotly, and Custom CSS.
Follows clean modular architecture: presentation logic separated from data models.
"""

import os
import base64
import math

from pathlib import Path
from datetime import datetime, timezone

import streamlit as st

from database import initialize_database, get_connection
from gps_component import get_gps_component
from location_services import get_nearby_air_quality
from exposure_calculator import compute_exposure_from_db
from forecast_service import get_next_hour_forecast
from activity_service import (
    ALLOWED_ALL_CATEGORIES,
    sync_and_get_today_activity_blocks,
    update_activity_block,
)

initialize_database()

# Import remaining static overview structures.
from data import OVERVIEW_METRICS

# ==============================================================================
# Page Configuration & Light Theme Setup
# ==============================================================================
st.set_page_config(
    page_title="SHWASA – Air Quality Exposure Dashboard",
    page_icon="🍃",
    layout="wide",
    initial_sidebar_state="collapsed",
)

def render_html(raw_html: str):
    """
    Renders pure HTML cleanly without markdown indentation parsing issues.
    Strips leading whitespace from every line so CommonMark never treats it as a code block.
    """
    clean_lines = []
    for line in raw_html.strip().splitlines():
        if line.strip():
            clean_lines.append(line.strip())
    cleaned_html="".join(clean_lines)       
    st.html(cleaned_html) 

# ==============================================================================
# Custom CSS: Modern Environmental Aesthetic
# Deep Forest Green, Teal, Off-White, Subtle Greys
# ==============================================================================
CUSTOM_CSS = """
<style>
/* Import Clean Modern Typography */
@import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700&display=swap');

:root {
    --forest-950: #061910;
    --forest-900: #0a2e1d;
    --forest-800: #10432b;
    --forest-700: #185a3b;
    --forest-600: #1f724b;
    --teal-800: #115e59;
    --teal-700: #0f766e;
    --teal-600: #0d9488;
    --teal-500: #14b8a6;
    --teal-100: #ccfbf1;
    --teal-50: #f0fdfa;
    --sage-100: #e8f5e9;
    --sage-700: #1b5e20;
    --bg-page: #f8fafc;
    --bg-card: #ffffff;
    --border-color: #e2e8f0;
    --border-subtle: #edf2f7;
    --text-primary: #0f172a;
    --text-secondary: #334155;
    --text-muted: #64748b;
}

/* Global resets & typography */
html, body, [class*="css"], .stApp {
    font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif !important;
    background-color: var(--bg-page) !important;
    color: var(--text-primary) !important;
}

/* Hide default Streamlit decoration header & footer */
header[data-testid="stHeader"] {
    display: none !important;
}
footer {
    display: none !important;
}
#MainMenu {
    visibility: hidden;
}

/* Main content width & padding */
.block-container {
    max-width: 1240px !important;
    padding-top: 1.8rem !important;
    padding-bottom: 3rem !important;
    padding-left: 2rem !important;
    padding-right: 2rem !important;
}

/* Headings text color override - high contrast */
h1, h2, h3, h4, .section-title {
    color: var(--forest-900) !important;
    font-family: 'Plus Jakarta Sans', sans-serif !important;
    font-weight: 700 !important;
}

/* -------------------------------------------------------------------------- */
/* Header Component Styles                                                    */
/* -------------------------------------------------------------------------- */
.shwasa-header-card {
    background: #ffffff;
    border: 1px solid #e2e8f0;
    border-radius: 20px;
    padding: 24px 32px;
    margin-bottom: 26px;
    box-shadow: 0 4px 16px -2px rgba(10, 46, 29, 0.06);
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 20px;
}

.shwasa-brand-container {
    display: flex;
    align-items: center;
    gap: 18px;
}

.shwasa-logo-emblem {
    width: 64px;
    height: 64px;
    background: #ffffff;
    border: 1.5px solid #ccfbf1;
    border-radius: 16px;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 6px;
    box-shadow: 0 4px 14px rgba(13, 148, 136, 0.12);
    flex-shrink: 0;
}

.shwasa-logo-img {
    max-width: 100%;
    max-height: 100%;
    object-fit: contain;
    display: block;
}

.shwasa-title-text {
    font-size: 2.3rem !important;
    font-weight: 800 !important;
    color: #0a2e1d !important;
    letter-spacing: -0.03em;
    margin: 0 !important;
    line-height: 1.1;
}

.shwasa-subtitle-text {
    font-size: 0.88rem !important;
    font-weight: 600 !important;
    color: #0d9488 !important;
    letter-spacing: 0.02em;
    text-transform: uppercase;
    margin: 3px 0 0 0 !important;
}

.shwasa-greeting-panel {
    background: #f0fdfa;
    border: 1.5px solid #ccfbf1;
    border-radius: 14px;
    padding: 12px 22px;
    display: flex;
    align-items: center;
    gap: 14px;
    box-shadow: 0 2px 6px rgba(13, 148, 136, 0.08);
}

.shwasa-live-dot {
    width: 12px;
    height: 12px;
    background-color: #0d9488;
    border-radius: 50%;
    box-shadow: 0 0 0 4px rgba(20, 184, 166, 0.25);
    animation: pulse-ring 2.5s infinite;
}

@keyframes pulse-ring {
    0% { box-shadow: 0 0 0 0 rgba(20, 184, 166, 0.5); }
    70% { box-shadow: 0 0 0 8px rgba(20, 184, 166, 0); }
    100% { box-shadow: 0 0 0 0 rgba(20, 184, 166, 0); }
}

.shwasa-greeting-headline {
    font-size: 1.25rem !important;
    font-weight: 800 !important;
    color: #0d9488 !important;
    margin: 2px 0 0 0 !important;
    line-height: 1.2;
}

.shwasa-status-text {
    font-size: 0.92rem !important;
    font-weight: 700 !important;
    color: #0a2e1d !important;
    margin: 0 !important;
}

.shwasa-greeting-date {
    font-size: 0.80rem !important;
    font-weight: 600 !important;
    color: #0f766e !important;
    margin: 2px 0 0 0 !important;
}

/* -------------------------------------------------------------------------- */
/* Section Titles & Badges                                                    */
/* -------------------------------------------------------------------------- */
.section-heading-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 14px;
    margin-top: 8px;
}

.section-title {
    font-size: 1.32rem !important;
    font-weight: 750 !important;
    color: #0a2e1d !important;
    display: flex;
    align-items: center;
    gap: 10px;
    margin: 0 !important;
    letter-spacing: -0.01em;
}

.section-badge-pill {
    background: #f0fdfa;
    color: #0f766e;
    font-size: 0.78rem;
    font-weight: 700;
    padding: 4px 12px;
    border-radius: 9999px;
    border: 1px solid #ccfbf1;
    display: inline-block;
}

/* -------------------------------------------------------------------------- */
/* Overview Metric Cards                                                      */
/* -------------------------------------------------------------------------- */
.overview-card-box {
    background: #ffffff;
    border: 1px solid #e2e8f0;
    border-radius: 18px;
    padding: 24px 28px;
    box-shadow: 0 3px 12px rgba(15, 23, 42, 0.04);
    position: relative;
    overflow: hidden;
    height: 100%;
}

.overview-card-box:hover {
    box-shadow: 0 6px 20px rgba(15, 23, 42, 0.07);
    border-color: #cbd5e1;
}

.overview-accent-stripe-1 {
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    height: 4px;
    background: linear-gradient(90deg, #0a2e1d, #0d9488);
}

.overview-accent-stripe-2 {
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    height: 4px;
    background: linear-gradient(90deg, #0d9488, #10b981);
}

.overview-header-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 16px;
}

.overview-metric-title {
    font-size: 0.95rem !important;
    font-weight: 700 !important;
    color: #334155 !important;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    margin: 0 !important;
}

.overview-chip {
    font-size: 0.74rem;
    font-weight: 700;
    padding: 3px 10px;
    border-radius: 6px;
    background: #f1f5f9;
    color: #475569;
}

.overview-val-slot {
    display: flex;
    align-items: baseline;
    gap: 10px;
    min-height: 60px;
    margin-bottom: 14px;
}

.overview-empty-dash {
    font-family: 'JetBrains Mono', monospace;
    font-size: 3.4rem;
    font-weight: 800;
    color: #cbd5e1;
    line-height: 1;
    user-select: none;
}

.overview-unit-label {
    font-size: 1.25rem;
    font-weight: 700;
    color: #0f766e;
    font-family: 'Plus Jakarta Sans', sans-serif;
}

.overview-footer-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding-top: 14px;
    border-top: 1px solid #f1f5f9;
    font-size: 0.82rem;
    color: #64748b;
    font-weight: 500;
}

.status-dot-indicator {
    display: inline-block;
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #94a3b8;
    margin-right: 6px;
}

.status-dot-live {
    background: #0d9488;
}

.overview-submetrics-row {
    display: flex;
    flex-wrap: wrap;
    gap: 10px 18px;
    margin-bottom: 12px;
    font-size: 0.80rem;
    color: #475569;
    font-family: 'JetBrains Mono', monospace;
}

.overview-submetrics-row b {
    color: #0f766e;
}

/* -------------------------------------------------------------------------- */
/* Today's Activity Container & Scroll Panel                                  */
/* Requirement: Dedicated internal vertical scrollbar                         */
/* Top 3 blocks visible initially (~280px); remaining 2 reached via scroll    */
/* -------------------------------------------------------------------------- */
.activity-wrapper-card {
    background: #ffffff;
    border: 1px solid #e2e8f0;
    border-radius: 18px;
    padding: 20px 22px;
    box-shadow: 0 3px 12px rgba(15, 23, 42, 0.04);
    height: 100%;
}

.activity-panel-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 12px;
    font-size: 0.82rem;
    font-weight: 600;
    color: #64748b;
    padding-bottom: 8px;
    border-bottom: 1px solid #f1f5f9;
}

.activity-scroll-container {
    max-height: 255px;
    overflow-y: scroll;
    overflow-x: hidden;
    padding-right: 6px;
    display: flex;
    flex-direction: column;
    gap: 10px;
}

/* Clean Custom Scrollbar */
.activity-scroll-container::-webkit-scrollbar {
    width: 6px;
}

.activity-scroll-container::-webkit-scrollbar-track {
    background: #f1f5f9;
    border-radius: 6px;
}

.activity-scroll-container::-webkit-scrollbar-thumb {
    background: #94a3b8;
    border-radius: 6px;
}

.activity-scroll-container::-webkit-scrollbar-thumb:hover {
    background: #64748b;
}

/* Activity Row Item */
.activity-row {
    background: #ffffff;
    border: 1px solid #e2e8f0;
    border-radius: 12px;
    padding: 12px 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    transition: all 0.15s ease;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.02);
}

.activity-row:hover {
    border-color: #cbd5e1;
    background: #f8fafc;
}

.activity-row-left {
    display: flex;
    align-items: center;
    gap: 14px;
}

.activity-block-tag {
    background: #0a2e1d;
    color: #ffffff;
    font-size: 0.74rem;
    font-weight: 700;
    padding: 4px 9px;
    border-radius: 6px;
    letter-spacing: 0.03em;
    font-family: 'JetBrains Mono', monospace;
    white-space: nowrap;
}

.activity-title {
    font-size: 0.94rem !important;
    font-weight: 700 !important;
    color: #0f172a !important;
    margin: 0 !important;
}

.activity-metrics-line {
    display: flex;
    align-items: center;
    gap: 12px;
    font-size: 0.78rem;
    color: #475569;
    margin-top: 3px;
    font-family: 'JetBrains Mono', monospace;
}

.activity-metrics-line b {
    color: #0a2e1d;
}

.badge-indoor {
    background: #e0f2fe;
    color: #0369a1;
    font-size: 0.74rem;
    font-weight: 700;
    padding: 5px 12px;
    border-radius: 9999px;
    border: 1px solid #bae6fd;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    white-space: nowrap;
}

.badge-outdoor {
    background: #e8f5e9;
    color: #1b5e20;
    font-size: 0.74rem;
    font-weight: 700;
    padding: 5px 12px;
    border-radius: 9999px;
    border: 1px solid #c8e6c9;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    white-space: nowrap;
}

.badge-neutral {
    background: #f0fdfa;
    color: #0f766e;
    font-size: 0.74rem;
    font-weight: 700;
    padding: 5px 12px;
    border-radius: 9999px;
    border: 1px solid #ccfbf1;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    white-space: nowrap;
}

.badge-gap {
    background: #fffbeb;
    color: #b45309;
    font-size: 0.74rem;
    font-weight: 700;
    padding: 5px 12px;
    border-radius: 9999px;
    border: 1px solid #fde68a;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    white-space: nowrap;
}

.activity-row-gap {
    background: #f8fafc;
    border: 1px dashed #cbd5e1;
}

.activity-block-tag-gap {
    background: #64748b;
}

.match-pill-exact {
    color: #0f766e;
    font-weight: 700;
}

.match-pill-fallback {
    color: #b45309;
    font-weight: 700;
}

.match-pill-missing {
    color: #dc2626;
    font-weight: 700;
}

.badge-edited {
    background: #eff6ff;
    color: #1d4ed8;
    font-size: 0.70rem;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 9999px;
    border: 1px solid #bfdbfe;
    margin-left: 6px;
}

.badge-incomplete {
    background: #fef2f2;
    color: #b91c1c;
    font-size: 0.70rem;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 9999px;
    border: 1px solid #fecaca;
    margin-left: 6px;
}

.activity-empty-state {
    padding: 36px 16px;
    text-align: center;
    color: #64748b;
    font-size: 0.90rem;
}

.activity-empty-state strong {
    display: block;
    color: #0f172a;
    margin-bottom: 6px;
    font-size: 0.98rem;
}

/* -------------------------------------------------------------------------- */
/* Forecast Outer Box & Bordered Containers                                   */
/* -------------------------------------------------------------------------- */
[data-testid="stVerticalBlockBorderWrapper"] {
    background-color: #ffffff !important;
    border: 1px solid #e2e8f0 !important;
    border-radius: 18px !important;
    padding: 8px 12px !important;
    box-shadow: 0 3px 12px rgba(15, 23, 42, 0.04) !important;
}

/* Align edit timeline button to the right */
div[data-testid="column"]:has(button[key="edit_timeline_btn"]),
div[data-testid="column"] button:has(span:contains("Edit Timeline")) {
    float: right;
}

/* -------------------------------------------------------------------------- */
/* Streamlit Buttons Styling                                                  */
/* -------------------------------------------------------------------------- */
/* Edit Timeline Button */
div[data-testid="stButton"] > button[kind="secondary"] {
    background-color: #ffffff !important;
    color: #0a2e1d !important;
    border: 1.5px solid #cbd5e1 !important;
    border-radius: 10px !important;
    font-weight: 700 !important;
    font-size: 0.88rem !important;
    padding: 6px 16px !important;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05) !important;
    transition: all 0.2s ease !important;
}

div[data-testid="stButton"] > button[kind="secondary"]:hover {
    border-color: #0d9488 !important;
    color: #0f766e !important;
    background-color: #f0fdfa !important;
}

/* Prominent Bottom Action Button */
.summary-button-wrap {
    margin-top: 36px;
    margin-bottom: 24px;
    display: flex;
    justify-content: center;
}

div[data-testid="stButton"] > button[kind="primary"] {
    background: linear-gradient(135deg, #0a2e1d 0%, #0d9488 100%) !important;
    color: #ffffff !important;
    border: none !important;
    border-radius: 14px !important;
    padding: 16px 48px !important;
    font-size: 1.05rem !important;
    font-weight: 800 !important;
    letter-spacing: 0.02em !important;
    box-shadow: 0 6px 20px rgba(10, 46, 29, 0.25) !important;
    cursor: pointer !important;
    transition: all 0.2s ease !important;
}

div[data-testid="stButton"] > button[kind="primary"]:hover {
    box-shadow: 0 8px 26px rgba(10, 46, 29, 0.35) !important;
    transform: translateY(-2px) !important;
}

/* Footer note */
.prototype-credits {
    text-align: center;
    font-size: 0.80rem;
    font-weight: 600;
    color: #94a3b8;
    margin-top: 24px;
}
</style>
"""

# ==============================================================================
# Location Tracking
# ==============================================================================

if "tracking_active" not in st.session_state:
    st.session_state.tracking_active = False

col1, col2 = st.columns(2)

with col1:
    if st.button("Start Tracking", disabled=st.session_state.tracking_active):
        st.session_state.tracking_active = True
        st.rerun()

with col2:
    if st.button("Stop Tracking", disabled=not st.session_state.tracking_active):
        st.session_state.tracking_active = False
        st.rerun()



# Browser-side GPS tracking
gps_result = get_gps_component(
    st.session_state.tracking_active
)

location = gps_result.location

if st.session_state.tracking_active:

    if location is None:
        st.info("Waiting for GPS location...")

    elif "error" in location:
        st.warning(f"GPS error: {location['error']}")

    else:
        latitude = location.get("latitude")
        longitude = location.get("longitude")
        accuracy = location.get("accuracy")
        timestamp_ms = location.get("timestamp")

        try:
            valid = (
                all(
                    isinstance(v, (int, float))
                    and math.isfinite(v)
                    for v in [
                        latitude, longitude, accuracy, timestamp_ms
                    ]
                )
                and -90 <= latitude <= 90
                and -180 <= longitude <= 180
                and accuracy > 0
            )
        except (TypeError, ValueError):
            valid = False

        if not valid:
            st.warning("Invalid GPS reading.")

        else:
            timestamp = datetime.fromtimestamp(
                timestamp_ms / 1000,
                tz=timezone.utc
            ).isoformat()

            conn = get_connection()

            try:
                existing = conn.execute(
                    """
                    SELECT 1 FROM location_records
                    WHERE timestamp = ?
                    """,
                    (timestamp,)
                ).fetchone()

                if not existing:
                    conn.execute(
                        """
                        INSERT INTO location_records
                        (timestamp, latitude, longitude)
                        VALUES (?, ?, ?)
                        """,
                        (timestamp, latitude, longitude)
                    )
                    conn.commit()
                    st.success("New GPS reading saved!")

                st.write(f"Latitude: {latitude}")
                st.write(f"Longitude: {longitude}")
                st.write(f"Accuracy: {accuracy:.1f} m")
                st.write(f"Timestamp: {timestamp}")

            finally:
                conn.close()



# ==============================================================================
# Helper: Dynamic Greeting Based on Local Time
# ==============================================================================
def get_dynamic_greeting() -> str:
    """
    Computes a friendly greeting based on the current local hour:
    - 00:00 - 11:59: 'Good Morning'
    - 12:00 - 16:59: 'Good Afternoon'
    - 17:00 - 23:59: 'Good Evening'
    """
    current_hour = datetime.now().hour
    if current_hour < 12:
        return "Good Morning"
    elif current_hour < 17:
        return "Good Afternoon"
    else:
        return "Good Evening"

def get_logo_html() -> str:
    """
    Returns an HTML image tag with the base64-encoded wind & green leaf logo
    matching the user's reference design.
    """
    logo_path = Path(__file__).parent / "assets" / "shwasa_logo.png"
    if logo_path.exists():
        with open(logo_path, "rb") as f:
            b64_str = base64.b64encode(f.read()).decode("utf-8")
        return f'<img src="data:image/png;base64,{b64_str}" class="shwasa-logo-img" alt="SHWASA Air Logo" />'
    
    # SVG fallback matching the wind-flow + green leaf motif
    return """
    <svg width="44" height="44" viewBox="0 0 100 100" fill="none" xmlns="http://www.w3.org/2000/svg">
        <path d="M15 32H65C74 32 78 22 70 17C64 13 54 20 54 26" stroke="#00A3FF" stroke-width="7" stroke-linecap="round"/>
        <path d="M8 48H72C83 48 87 62 76 68C67 73 57 63 60 54" stroke="#0D9488" stroke-width="7" stroke-linecap="round"/>
        <path d="M18 64H55C63 64 68 74 61 80C54 84 46 76 48 69" stroke="#14B8A6" stroke-width="7" stroke-linecap="round"/>
        <path d="M74 24C78 12 90 10 93 11C95 21 87 31 77 33C74 33 73 28 74 24Z" fill="#22C55E"/>
    </svg>
    """

# ==============================================================================
# UI Component: Header (Title: SHWASA, and then Good Afternoon)
# ==============================================================================
def render_header():
    """
    Renders the dashboard top header:
    - Prominently displays the Title: SHWASA with the user's wind & leaf logo
    - Displays dynamic greeting: Good Afternoon (or Morning/Evening)
    """
    greeting = get_dynamic_greeting()
    date_str = datetime.now().strftime("%A, %d %B %Y")
    logo_markup = get_logo_html()
    
    header_html = f"""
    <div class="shwasa-header-card">
        <div class="shwasa-brand-container">
            <div class="shwasa-logo-emblem">
                {logo_markup}
            </div>
            <div>
                <h1 class="shwasa-title-text">SHWASA</h1>
                <p class="shwasa-greeting-headline">{greeting}!</p>
                <p class="shwasa-subtitle-text">Personal Air-Quality Exposure Tracking System</p>
            </div>
        </div>
        <div class="shwasa-greeting-panel">
            <div class="shwasa-live-dot"></div>
            <div>
                <p class="shwasa-status-text">System Active • Live Tracking</p>
                <p class="shwasa-greeting-date">{date_str}</p>
            </div>
        </div>
    </div>
    """
    render_html(header_html)

# ==============================================================================
# UI Component: Today's Overview
# ==============================================================================
def _format_duration_display(total_minutes: float | None) -> str:
    """Format tracking duration cleanly without implying a full-day span."""
    if total_minutes is None or total_minutes <= 0:
        return "0 min"
    if total_minutes < 60:
        return f"{total_minutes:.1f} min"
    hours = total_minutes / 60.0
    return f"{hours:.2f} h ({total_minutes:.0f} min)"


def render_overview_section(
    nearby_info: dict | None = None,
    exposure_info: dict | None = None,
):
    """
    Renders the Today's Overview section with two distinct cards:
    - Card 1: Nearby PM2.5 (live nearest station with valid PM2.5, unit µg/m³)
    - Card 2: Exposure So Far (time-weighted PM2.5, exposure proxy, valid duration & intervals)
    """
    section_header_html = """
    <div class="section-heading-row">
        <h2 class="section-title"><span>🍃</span> Today's Overview</h2>
        <span class="section-badge-pill">Live Telemetry</span>
    </div>
    """
    render_html(section_header_html)

    nearby_data = OVERVIEW_METRICS["nearby_pm25"]
    exposure_data = OVERVIEW_METRICS["exposure_so_far"]

    # Default card values from OVERVIEW_METRICS
    pm25_display = nearby_data["display_placeholder"]
    pm25_status = nearby_data["status"]
    station_caption = "Sensor Station #1"

    if nearby_info and nearby_info.get("status") == "ok":
        st_info = nearby_info["station"]
        pm25_display = f"{st_info['pm25']:.1f}"
        pm25_status = "Live Reading"
        short_name = st_info["station_name"].split(",")[0]
        fallback_note = " (nearest active)" if st_info.get("fallback_used") else ""
        station_caption = f"{short_name} • {st_info['distance_km']} km{fallback_note}"
    elif nearby_info and nearby_info.get("status") == "no_gps":
        pm25_status = "Awaiting GPS"
        station_caption = "Enable GPS tracking"
    elif nearby_info and nearby_info.get("status") == "no_pm25_data":
        pm25_status = "No PM2.5 yet"
        station_caption = "Run fetcher or wait for data"

    # Exposure So Far card values from compute_exposure_from_db()
    exp_pm25_display = exposure_data["display_placeholder"]
    exp_pm25_color = "#cbd5e1"
    exp_chip = "Tracked Window"
    exp_proxy_display = "—"
    exp_duration_display = "0 min"
    exp_intervals_display = "0"
    exp_status_dot_class = "status-dot-indicator"
    exp_status_text = "Insufficient Tracking Data"
    exp_footer_note = "Need at least 2 valid GPS points"

    if exposure_info:
        exp_status = exposure_info.get("status")
        valid_intervals = int(exposure_info.get("valid_interval_count") or 0)
        excluded_intervals = int(exposure_info.get("excluded_interval_count") or 0)
        dur_minutes = float(exposure_info.get("total_valid_duration_minutes") or 0.0)
        exp_duration_display = _format_duration_display(dur_minutes)
        exp_intervals_display = str(valid_intervals)

        if exp_status == "ok" and exposure_info.get("time_weighted_pm25") is not None:
            tw_pm25 = float(exposure_info["time_weighted_pm25"])
            proxy_val = float(exposure_info["exposure_proxy"])
            exp_pm25_display = f"{tw_pm25:.1f}"
            exp_pm25_color = "#0a2e1d"
            exp_proxy_display = f"{proxy_val:.2f}"
            exp_status_dot_class = "status-dot-indicator status-dot-live"

            if dur_minutes < 360.0:
                exp_chip = "Partial Window"
                exp_status_text = "Short Tracked Period"
                exp_footer_note = "Tracked window only (not full-day)"
            else:
                exp_chip = "Time-Weighted"
                exp_status_text = "Live Time-Weighted"
                exp_footer_note = (
                    f"{valid_intervals} valid intervals"
                    + (f" • {excluded_intervals} excluded" if excluded_intervals else "")
                )
        elif exp_status == "no_valid_intervals":
            exp_status_text = "No Valid Exposure Result"
            exp_footer_note = (
                f"{excluded_intervals} interval(s) excluded (gaps/missing PM2.5)"
                if excluded_intervals
                else "No valid consecutive GPS intervals"
            )
        elif exp_status == "error":
            exp_status_text = "Exposure Unavailable"
            exp_footer_note = str(exposure_info.get("error") or "Could not compute exposure")
        else:
            total_records = int(exposure_info.get("total_records") or 0)
            exp_status_text = "Insufficient Tracking Data"
            exp_footer_note = (
                f"{total_records} GPS point recorded • need ≥ 2"
                if total_records == 1
                else "Start GPS tracking to compute"
            )

    if st.button("🔄 Refresh Air Quality", key="refresh_env_btn", type="secondary"):
        st.session_state.force_env_refresh = True
        st.rerun()

    col1, col2 = st.columns(2, gap="medium")

    with col1:
        card1_html = f"""
        <div class="overview-card-box">
            <div class="overview-accent-stripe-1"></div>
            <div class="overview-header-row">
                <span class="overview-metric-title">{nearby_data['title']}</span>
                <span class="overview-chip">{nearby_data['badge']}</span>
            </div>
            <div class="overview-val-slot">
                <span class="overview-empty-dash">{pm25_display}</span>
                <span class="overview-unit-label">{nearby_data['unit']}</span>
            </div>
            <div class="overview-footer-row">
                <div>
                    <span class="status-dot-indicator"></span>
                    <span>{pm25_status}</span>
                </div>
                <span>{station_caption}</span>
            </div>
        </div>
        """
        render_html(card1_html)

    with col2:
        card2_html = f"""
        <div class="overview-card-box">
            <div class="overview-accent-stripe-2"></div>
            <div class="overview-header-row">
                <span class="overview-metric-title">{exposure_data['title']}</span>
                <span class="overview-chip">{exp_chip}</span>
            </div>
            <div class="overview-val-slot">
                <span class="overview-empty-dash" style="color: {exp_pm25_color};">{exp_pm25_display}</span>
                <span class="overview-unit-label">µg/m³</span>
            </div>
            <div class="overview-submetrics-row">
                <span>Proxy: <b>{exp_proxy_display} µg·h/m³</b></span>
                <span>Duration: <b>{exp_duration_display}</b></span>
                <span>Valid Intervals: <b>{exp_intervals_display}</b></span>
            </div>
            <div class="overview-footer-row">
                <div>
                    <span class="{exp_status_dot_class}"></span>
                    <span>{exp_status_text}</span>
                </div>
                <span>{exp_footer_note}</span>
            </div>
        </div>
        """
        render_html(card2_html)

# ==============================================================================
# UI Component: Today's Activity (With Dedicated Vertical Scrollbar)
# ==============================================================================
def toggle_activity_timeline_editor():
    st.session_state.edit_timeline_open = not st.session_state.get(
        "edit_timeline_open", False
    )


def render_activity_section(activity_info: dict | None = None):
    """
    Renders Today's Activity section from saved SQLite `activity_blocks`:
    - Displays chronological tracked periods, isolated fixes, and GPS gaps.
    - Shows start/end time, duration, conservative category, estimated PM2.5,
      exposure proxy, match quality, completeness, and manual-edit status.
    - Provides interactive timeline editing via 'Edit Timeline' with overlap
      validation, SQLite persistence, and recalculation.
    """
    if "edit_timeline_open" not in st.session_state:
        st.session_state.edit_timeline_open = False

    timeline = (activity_info or {}).get("timeline") or []
    tracked_count = int((activity_info or {}).get("tracked_period_count") or 0)
    gap_count = int((activity_info or {}).get("gap_count") or 0)
    manual_count = int((activity_info or {}).get("manual_count") or 0)
    incomplete_count = int((activity_info or {}).get("incomplete_count") or 0)
    date_ist = (activity_info or {}).get("date_ist") or datetime.now().strftime("%Y-%m-%d")

    if tracked_count == 0 and gap_count == 0:
        pill_text = "No Data Today"
    elif gap_count > 0:
        pill_text = f"{tracked_count} Tracked • {gap_count} Gap"
    else:
        pill_text = f"{tracked_count} Tracked"

    # Header row with title and Edit Timeline button aligned right
    head_left, head_right = st.columns([3, 1], vertical_alignment="center")
    with head_left:
        render_html(f"""
            <div style="display: flex; align-items: center; gap: 10px;">
                <h2 class="section-title"><span>⏱️</span> Today's Activity</h2>
                <span class="section-badge-pill">{pill_text}</span>
            </div>
        """)
    with head_right:
        st.button(
            "✏️ Edit Timeline",
            key="edit_timeline_btn",
            type="secondary",
            help="Edit activity categories or start/end times for saved blocks.",
            on_click=toggle_activity_timeline_editor,
        )

    if st.session_state.get("activity_edit_success"):
        st.success(st.session_state.pop("activity_edit_success"))

    if st.session_state.edit_timeline_open and timeline:
        with st.container(border=True):
            st.markdown("**Correct Activity Block**")
            editable_blocks = [b for b in timeline if b.get("id") is not None]
            if not editable_blocks:
                st.info("No saved blocks available to edit.")
            else:
                block_options = {
                    b["id"]: (
                        f"#{b['id']} • {b['start_time_short']}–{b['end_time_short']} "
                        f"• {b['category']}"
                    )
                    for b in editable_blocks
                }
                selected_id = st.selectbox(
                    "Select block",
                    options=list(block_options.keys()),
                    format_func=lambda bid: block_options[bid],
                    key="edit_block_select",
                )
                selected_block = next(b for b in editable_blocks if b["id"] == selected_id)

                default_cat = (
                    selected_block["category"]
                    if selected_block["category"] in ALLOWED_ALL_CATEGORIES
                    else "Location tracked"
                )
                cat_index = ALLOWED_ALL_CATEGORIES.index(default_cat)

                new_category = st.selectbox(
                    "Category",
                    options=list(ALLOWED_ALL_CATEGORIES),
                    index=cat_index,
                    key=f"edit_block_category_{selected_id}",
                )

                t_col1, t_col2 = st.columns(2)
                with t_col1:
                    new_start = st.text_input(
                        "Start Time (HH:MM:SS)",
                        value=selected_block["start_time_ist"][11:19],
                        key=f"edit_block_start_{selected_id}",
                    )
                with t_col2:
                    new_end = st.text_input(
                        "End Time (HH:MM:SS)",
                        value=selected_block["end_time_ist"][11:19],
                        key=f"edit_block_end_{selected_id}",
                    )

                btn_col1, btn_col2 = st.columns(2)
                with btn_col1:
                    if st.button("Save Correction", key="save_timeline_edit_btn", type="secondary"):
                        res = update_activity_block(
                            block_id=selected_id,
                            category=new_category,
                            start_time_str=new_start,
                            end_time_str=new_end,
                        )
                        if res.get("ok"):
                            st.session_state.activity_edit_success = (
                                f"Updated block #{selected_id} ({new_category})."
                            )
                            st.session_state.edit_timeline_open = False
                            st.rerun()
                        else:
                            st.error(res.get("error") or "Failed to update block.")
                with btn_col2:
                    if st.button("Cancel", key="cancel_timeline_edit_btn", type="secondary"):
                        st.session_state.edit_timeline_open = False
                        st.rerun()

    if not timeline:
        error_msg = (activity_info or {}).get("error")
        empty_subtitle = (
            error_msg
            if error_msg
            else "Start GPS tracking to record today's location timeline and matched PM2.5."
        )
        activity_panel_html = f"""
        <div class="activity-wrapper-card">
            <div class="activity-panel-header">
                <span>Activity Timeline ({date_ist})</span>
                <span>0 saved blocks</span>
            </div>
            <div class="activity-empty-state">
                <strong>No activity data available for today</strong>
                <span>{empty_subtitle}</span>
            </div>
        </div>
        """
        render_html(activity_panel_html)
        return

    rows_html_list = []
    tracked_index = 0
    for entry in timeline:
        edited_badge = (
            '<span class="badge-edited">Edited</span>' if entry.get("is_manual") else ""
        )
        if entry["entry_type"] == "gps_gap":
            row_str = f"""
            <div class="activity-row activity-row-gap">
                <div class="activity-row-left">
                    <span class="activity-block-tag activity-block-tag-gap">GAP</span>
                    <div>
                        <p class="activity-title">GPS Tracking Gap{edited_badge}</p>
                        <div class="activity-metrics-line">
                            <span>Start: <b>{entry['start_time_short']}</b></span>
                            <span>•</span>
                            <span>End: <b>{entry['end_time_short']}</b></span>
                            <span>•</span>
                            <span>Dur: <b>{entry['duration_minutes']:.1f} min</b></span>
                            <span>•</span>
                            <span>PM2.5: <b>—</b></span>
                            <span>•</span>
                            <span>Proxy: <b>—</b></span>
                        </div>
                    </div>
                </div>
                <div>
                    <span class="badge-gap">⏸️ {entry['category']}</span>
                </div>
            </div>
            """
        else:
            tracked_index += 1
            is_single_point = entry["entry_type"] == "tracked_point"
            tag_label = f"Fix {tracked_index}" if is_single_point else f"Block {tracked_index}"
            station_suffix = f" • {entry['station_name']}" if entry.get("station_name") else ""
            dur_str = "Single fix" if is_single_point else f"{entry['duration_minutes']:.1f} min"

            pm25_str = f"{entry['pm25']:.1f} µg/m³" if entry["pm25"] is not None else "Missing"
            proxy_str = (
                f"{entry['exposure_proxy']:.2f} µg·h/m³"
                if entry.get("exposure_proxy") is not None
                else "—"
            )

            if entry["match_status"] == "exact":
                match_span = '<span class="match-pill-exact">Exact Match</span>'
            elif entry["match_status"] == "fallback":
                match_span = '<span class="match-pill-fallback">Fallback Match</span>'
            else:
                match_span = '<span class="match-pill-missing">Missing PM2.5</span>'

            incomplete_badge = (
                '<span class="badge-incomplete">Incomplete</span>'
                if not entry.get("exposure_complete")
                else ""
            )

            row_str = f"""
            <div class="activity-row">
                <div class="activity-row-left">
                    <span class="activity-block-tag">{tag_label}</span>
                    <div>
                        <p class="activity-title">{entry['category']}{station_suffix}{edited_badge}{incomplete_badge}</p>
                        <div class="activity-metrics-line">
                            <span>Start: <b>{entry['start_time_short']}</b></span>
                            <span>•</span>
                            <span>End: <b>{entry['end_time_short']}</b></span>
                            <span>•</span>
                            <span>Dur: <b>{dur_str}</b></span>
                            <span>•</span>
                            <span>PM2.5: <b>{pm25_str}</b></span>
                            <span>•</span>
                            <span>Proxy: <b>{proxy_str}</b></span>
                            <span>•</span>
                            {match_span}
                        </div>
                    </div>
                </div>
                <div>
                    <span class="badge-neutral">📍 {entry['category']}</span>
                </div>
            </div>
            """
        rows_html_list.append(row_str)

    all_rows_html = "".join(rows_html_list)
    meta_notes = [f"{len(timeline)} saved"]
    if incomplete_count:
        meta_notes.append(f"{incomplete_count} incomplete")
    if manual_count:
        meta_notes.append(f"{manual_count} edited")

    activity_panel_html = f"""
    <div class="activity-wrapper-card">
        <div class="activity-panel-header">
            <span>Activity Timeline ({date_ist} IST)</span>
            <span>{' • '.join(meta_notes)}</span>
        </div>
        <div class="activity-scroll-container">
            {all_rows_html}
        </div>
    </div>
    """
    render_html(activity_panel_html)

# ==============================================================================
# UI Component: PM2.5 Forecast
# ==============================================================================
def render_forecast_section(forecast: dict):
    """Display the saved model's next-hour forecast or its unavailable reason."""
    render_html("""
        <div class="section-heading-row">
            <h2 class="section-title"><span>📈</span> PM2.5 Forecast</h2>
        </div>
    """)
    if not isinstance(forecast, dict) or forecast.get("status") != "ok":
        reason = (forecast or {}).get("reason") if isinstance(forecast, dict) else None
        st.info(f"Next-hour forecast unavailable. {reason or 'Required reading data or the trained model is unavailable.'}")
        return

    value = forecast.get("predicted_pm25")
    timestamp = forecast.get("forecast_timestamp")
    if value is None or timestamp is None:
        st.info("Next-hour forecast unavailable. The model did not return a complete prediction.")
        return
    st.metric("Predicted PM2.5", f"{value:.2f} µg/m³")
    st.caption(f"Forecast for {timestamp} IST · Trained ML model")
    

# ==============================================================================
# UI Component: Generate Today's Summary Action
# ==============================================================================
def render_summary_action():
    """
    Renders the prominent 'Generate Today's Summary' button at the bottom.
    Visible but non-functional for this prototype phase.
    """
    _, center_col, _ = st.columns([1, 2, 1])
    with center_col:
        st.button(
            "📊 Generate Today's Summary",
            key="generate_summary_btn",
            type="primary",
            width="stretch",
            help="Summary generation will connect to the exposure calculation module.",
        )
    
    render_html("""
        <div class="prototype-credits">
            SHWASA v0.1 Prototype • Environmental Monitoring System • Frontend UI Stage
        </div>
    """)

# ==============================================================================
# Main Application Controller
# ==============================================================================
def main():
    # Inject Custom CSS Styles
    st.html(CUSTOM_CSS)

    if "force_env_refresh" not in st.session_state:
        st.session_state.force_env_refresh = False

    # Fetch live Open-Meteo data (once per hour automatically, or on Refresh button)
    nearby_info = get_nearby_air_quality(
        force_refresh=st.session_state.force_env_refresh
    )
    st.session_state.force_env_refresh = False
    selected_station = (nearby_info or {}).get("station")
    forecast_info = get_next_hour_forecast(selected_station)

    # Compute time-weighted PM2.5 exposure safely from existing DB records
    try:
        exposure_info = compute_exposure_from_db()
    except Exception as exc:
        exposure_info = {"status": "error", "error": str(exc)}

    # Sync and read today's persistent activity blocks from SQLite
    try:
        activity_info = sync_and_get_today_activity_blocks()
    except Exception as exc:
        activity_info = {"status": "error", "error": str(exc), "timeline": []}

    # 1. Header (Brand: SHWASA, Dynamic Greeting: Good Afternoon)
    render_header()

    # 2. Today's Overview (Nearby PM2.5, Exposure So Far)
    render_overview_section(nearby_info, exposure_info)

    render_html("<div style='height: 18px;'></div>")

    # 3. Two-Column Dashboard Core: Today's Activity & PM2.5 Forecast
    col_activity, col_forecast = st.columns([1, 1], gap="medium")

    with col_activity:
        render_activity_section(activity_info)

    with col_forecast:
        render_forecast_section(forecast_info)

    # 4. Action: Generate Today's Summary
    render_summary_action()

if __name__ == "__main__":
    main()
