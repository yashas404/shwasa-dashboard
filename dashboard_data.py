"""Read and refresh the dashboard's date-scoped activity and exposure data."""

from __future__ import annotations

import logging
from datetime import date

from daily_summary import build_daily_summary
from database import get_connection
from exposure_calculator import compute_daily_exposure_from_db
from activity_service import sync_and_get_today_activity_blocks

logger = logging.getLogger(__name__)


def load_dashboard_day_data(target_date_ist: date, conn=None) -> dict:
    """Load fresh exposure and persisted activity data for a dashboard rerun.

    A single short-lived connection is shared by the two reads/sync operations.
    The sync service only writes when generated blocks actually differ.
    """
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()

    try:
        try:
            exposure_info = compute_daily_exposure_from_db(
                target_date_ist=target_date_ist, conn=conn
            )
        except Exception as exc:
            logger.exception("Daily exposure calculation failed.")
            exposure_info = {"status": "error", "error": str(exc)}

        try:
            activity_info = sync_and_get_today_activity_blocks(
                conn=conn, target_date_ist=target_date_ist
            )
        except Exception as exc:
            logger.exception("Today's activity timeline could not be loaded.")
            activity_info = {"status": "error", "error": str(exc), "timeline": []}

        summary_info = build_daily_summary(
            target_date_ist=target_date_ist,
            activity_info=activity_info,
            exposure_info=exposure_info,
        )
        return {
            "exposure_info": exposure_info,
            "activity_info": activity_info,
            "summary_info": summary_info,
        }
    finally:
        if owns_conn:
            conn.close()
