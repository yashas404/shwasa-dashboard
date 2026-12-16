# SHWASA – Personal Air-Quality Exposure Tracking System
## Frontend UI Prototype

This repository contains the first UI prototype for **SHWASA**, designed with a modern, calming environmental aesthetic using deep forest green, teal, off-white, and subtle grey tones.

---

### Key Features & Prototype Highlights

1. **Brand Header & Dynamic Greeting**:
   - Prominent **SHWASA** branding with an air-flow / breathing motif.
   - Dynamic greeting that adapts automatically to local time:
     - *Good Morning!* (< 12:00)
     - *Good Afternoon!* (12:00 – 16:59)
     - *Good Evening!* (17:00+)

2. **Today's Overview**:
   - **Nearby PM2.5 Card**: Reserved prominent area for ambient numerical value (`µg/m³`), displaying formatted placeholder `—` awaiting sensor stream.
   - **Exposure So Far Card**: Reserved prominent area for cumulative exposure numerical value (`µg·h/m³`), displaying formatted placeholder `—`.

3. **Today's Activity**:
   - Right-aligned **Edit Timeline** button (visible, non-functional).
   - 5 sample activity blocks with start time (`00:00`), end time (`00:00`), duration (`00:00`), and Indoor/Outdoor classification badges.
   - **Internal Vertical Scrollbar**: Exactly 3 blocks are visible initially; the remaining 2 blocks are revealed by scrolling inside the activity card without scrolling the overall dashboard.

4. **PM2.5 Forecast**:
   - Smooth spline line chart using **Plotly**.
   - Displays sample simulated forecast for the next 60 minutes with subtle gridlines and custom tooltips.
   - Marked clearly as sample/demo data.

5. **Generate Today's Summary**:
   - Prominent hero call-to-action button at the bottom (visible, non-functional).

---

### Running the Application Locally

#### Prerequisites
- Python 3.10+
- Streamlit & Plotly (see `requirements.txt`)

#### Quick Launch (Windows)
Double-click `run_dashboard.bat` or run:

```powershell
# Activate virtual environment
.venv\Scripts\activate

# Launch Streamlit
streamlit run app.py
```

The dashboard will open automatically in your browser at `http://localhost:8501`.

For a disposable manual test database, set `SHWASA_DB_PATH` before launching Streamlit:

```powershell
$env:SHWASA_DB_PATH = "$PWD\saved-places-manual-test.db"
streamlit run app.py
```

The application initializes that separate file. Remove it after the manual check; do
not point this variable at a database containing data you want to keep.

# Optional Saved Places and location privacy

Saved Places are optional and saved place matching is off by default. When enabled,
SHWASA compares a sufficiently accurate GPS fix with circular boundaries that the
user explicitly created. This is a local preview only in this milestone; activity
blocks are not automatically relabeled. Historical GPS records whose accuracy was
not recorded remain uncertain and do not produce a place match.

Saved place coordinates, GPS history, and derived activity blocks are stored in the
local SQLite database. Saved place matching does not send saved coordinates to an
external service. The current database is single-user and is shared by anyone who
can access the same local database file; it does not provide account-level privacy,
database encryption, or forensic secure deletion.
The Saved Places panel can disable matching, delete individual places, or remove
all saved places, GPS history, and derived activity blocks. Air-quality station
readings are retained by the location-data removal control.

Local SQLite databases, journals, and location-history exports are excluded from
Git by `.gitignore`.
