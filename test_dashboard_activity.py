"""Dashboard activity wiring tests without importing app.py's Streamlit entrypoint."""

import ast
import logging
import sqlite3
import unittest
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from unittest.mock import patch

import activity_service
from dashboard_data import load_dashboard_day_data
from test_activity_service import create_activity_db, TEST_DATE


class RerunRequested(Exception):
    pass


class SessionState(dict):
    def __getattr__(self, key):
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key, value):
        self[key] = value


class FakeStreamlit:
    def __init__(self, button_results=None, text_values=None):
        self.session_state = SessionState()
        self.button_results = button_results or {}
        self.text_values = text_values or {}
        self.html = []
        self.messages = []

    def columns(self, spec, **kwargs):
        count = spec if isinstance(spec, int) else len(spec)
        return [nullcontext() for _ in range(count)]

    def button(self, label, key=None, on_click=None, **kwargs):
        result = self.button_results.get(key, False)
        if result and on_click:
            on_click()
        return result

    def container(self, **kwargs):
        return nullcontext()

    def selectbox(self, label, options, **kwargs):
        return options[0]

    def text_input(self, label, value=None, key=None, **kwargs):
        return self.text_values.get(key, value)

    def rerun(self):
        raise RerunRequested()

    def __getattr__(self, name):
        if name in {"success", "error", "info", "markdown", "caption", "metric", "write"}:
            return lambda value, **kwargs: self.messages.append((name, value))
        raise AttributeError(name)


def load_render_activity_section():
    """Compile only the actual renderer, avoiding app startup and live DB setup."""
    app_path = Path(__file__).with_name("app.py")
    tree = ast.parse(app_path.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == "render_activity_section"
    )
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {
        "st": None,
        "sqlite3": sqlite3,
        "logger": logging.getLogger("dashboard-test"),
        "ALLOWED_ALL_CATEGORIES": activity_service.ALLOWED_ALL_CATEGORIES,
        "update_activity_block": activity_service.update_activity_block,
        "toggle_activity_timeline_editor": lambda: namespace["st"].session_state.__setitem__(
            "edit_timeline_open",
            not namespace["st"].session_state.get("edit_timeline_open", False),
        ),
        "datetime": __import__("datetime").datetime,
        "render_html": lambda raw: namespace["st"].html.append(raw),
    }
    exec(compile(module, str(app_path), "exec"), namespace)
    return namespace["render_activity_section"], namespace


class TestDashboardActivityIntegration(unittest.TestCase):
    def setUp(self):
        self.conn = create_activity_db()

    def tearDown(self):
        self.conn.close()

    def test_activity_panel_renders_saved_database_blocks(self):
        data = load_dashboard_day_data(TEST_DATE, conn=self.conn)
        self.assertEqual(data["activity_info"]["sync_info"]["inserted_count"], 1)
        saved_block = self.conn.execute("SELECT id FROM activity_blocks").fetchone()[0]
        renderer, namespace = load_render_activity_section()
        fake_st = FakeStreamlit()
        namespace["st"] = fake_st
        renderer(data["activity_info"])
        rendered = "".join(fake_st.html)
        self.assertIn(f"{saved_block} saved", rendered)
        self.assertIn("Location tracked", rendered)
        self.assertIn("21:00", rendered)

    def test_save_correction_calls_service_then_refreshes_timeline_and_exposure(self):
        initial = load_dashboard_day_data(TEST_DATE, conn=self.conn)
        block_id = initial["activity_info"]["timeline"][0]["id"]
        renderer, namespace = load_render_activity_section()
        fake_st = FakeStreamlit(
            button_results={"edit_timeline_btn": True, "save_timeline_edit_btn": True},
            text_values={
                f"edit_block_start_{block_id}": "21:00:00",
                f"edit_block_end_{block_id}": "21:10:00",
            },
        )
        namespace["st"] = fake_st
        namespace["update_activity_block"] = lambda **kwargs: activity_service.update_activity_block(
            **kwargs, conn=self.conn
        )

        with self.assertRaises(RerunRequested):
            renderer(initial["activity_info"])

        refreshed = load_dashboard_day_data(TEST_DATE, conn=self.conn)
        corrected = refreshed["activity_info"]["timeline"][0]
        self.assertEqual(corrected["id"], block_id)
        self.assertTrue(corrected["is_manual"])
        self.assertEqual(corrected["end_time_short"], "21:10")
        self.assertEqual(corrected["duration_minutes"], 10.0)
        self.assertEqual(corrected["exposure_proxy"], 5.0)
        self.assertEqual(refreshed["summary_info"]["total_tracked_duration_minutes"], 10.0)
        # Daily exposure continues to be recalculated from the unchanged GPS interval.
        self.assertEqual(refreshed["exposure_info"]["exposure_proxy"], 2.5)
        fake_st.button_results = {}
        renderer(refreshed["activity_info"])
        rendered = "".join(fake_st.html)
        self.assertIn("21:10", rendered)
        self.assertIn("5.00", rendered)

    def test_persistent_lock_is_shown_without_claiming_correction_was_saved(self):
        data = load_dashboard_day_data(TEST_DATE, conn=self.conn)
        block_id = data["activity_info"]["timeline"][0]["id"]
        renderer, namespace = load_render_activity_section()
        fake_st = FakeStreamlit(
            button_results={"edit_timeline_btn": True, "save_timeline_edit_btn": True}
        )
        namespace["st"] = fake_st

        def locked_update(**kwargs):
            raise sqlite3.OperationalError("database is locked")

        namespace["update_activity_block"] = locked_update
        renderer(data["activity_info"])
        self.assertTrue(any(
            name == "error" and "Could not save the correction" in message
            for name, message in fake_st.messages
        ))
        self.assertFalse(any(name == "success" for name, _ in fake_st.messages))

    def test_saved_block_read_does_not_issue_schema_mutations(self):
        self.conn.execute(
            "INSERT INTO activity_blocks (start_time, end_time, activity_date, category) "
            "VALUES ('2026-12-08 19:00:00', '2026-12-08 19:05:00', '2026-12-08', 'Stationary')"
        )
        self.conn.commit()
        statements = []
        self.conn.set_trace_callback(statements.append)
        activity_service.get_saved_activity_blocks(conn=self.conn, target_date_ist=TEST_DATE)
        self.assertFalse(any(statement.lstrip().upper().startswith(("CREATE", "ALTER")) for statement in statements))


if __name__ == "__main__":
    unittest.main()
