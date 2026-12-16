"""Saved Places dashboard workflow tests with a small Streamlit test double."""

import unittest
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone
from unittest.mock import patch

import saved_places_service as service
import saved_places_ui
from test_saved_places_service import make_saved_places_db


class RerunRequested(Exception):
    pass


class SessionState(dict):
    __getattr__ = dict.get

    def __setattr__(self, key, value):
        self[key] = value


class FakeStreamlit:
    def __init__(self, buttons=None, submits=None, checks=None, values=None):
        self.session_state = SessionState()
        self.buttons = buttons or {}
        self.submits = submits or {}
        self.checks = checks or {}
        self.values = values or {}
        self.active_form = None
        self.form_inputs = {}
        self.messages = []
        self.disabled_buttons = {}
        self.disabled_submits = {}

    def expander(self, *args, **kwargs):
        return nullcontext()

    def container(self, *args, **kwargs):
        return nullcontext()

    def form(self, key, **kwargs):
        owner = self

        class FormContext:
            def __enter__(self):
                owner.active_form = key
                owner.form_inputs.setdefault(key, [])
                return self

            def __exit__(self, *args):
                owner.active_form = None

        return FormContext()

    def button(self, label, key=None, disabled=False, **kwargs):
        self.disabled_buttons[key] = disabled
        return bool(self.buttons.get(key, False)) and not disabled

    def form_submit_button(self, label, key=None, disabled=False, **kwargs):
        self.disabled_submits[key] = disabled
        return bool(self.submits.get(key, False)) and not disabled

    def checkbox(self, label, key=None, value=False, **kwargs):
        return bool(self.checks.get(key, value))

    def text_input(self, label, key=None, value="", **kwargs):
        if self.active_form:
            self.form_inputs[self.active_form].append(key)
        return self.values.get(key, value)

    def selectbox(self, label, options, key=None, index=0, **kwargs):
        if self.active_form:
            self.form_inputs[self.active_form].append(key)
        return self.values.get(key, options[index])

    def number_input(self, label, key=None, value=0, **kwargs):
        if self.active_form:
            self.form_inputs[self.active_form].append(key)
        return self.values.get(key, value)

    def rerun(self):
        raise RerunRequested()

    def __getattr__(self, name):
        if name in {"markdown", "caption", "info", "warning", "success", "error", "write"}:
            return lambda message, **kwargs: self.messages.append((name, str(message)))
        raise AttributeError(name)


class TestSavedPlacesDashboardWorkflow(unittest.TestCase):
    def setUp(self):
        self.conn = make_saved_places_db()
        self.now = datetime.now(timezone.utc)
        self.fix = {
            "id": 101,
            "timestamp": self.now.isoformat(),
            "latitude": 12.345678,
            "longitude": 77.654321,
            "accuracy_m": 8.0,
        }

    def tearDown(self):
        self.conn.close()

    def render_with(self, fake):
        return (
            patch.object(saved_places_ui, "st", fake),
            patch.object(saved_places_ui, "get_latest_gps_fix", return_value=self.fix),
            patch.object(saved_places_ui, "get_saved_places", side_effect=lambda: service.get_saved_places(self.conn)),
            patch.object(saved_places_ui, "get_classification_enabled", side_effect=lambda: service.get_classification_enabled(self.conn)),
            patch.object(saved_places_ui, "set_classification_enabled", side_effect=lambda enabled: service.set_classification_enabled(enabled, self.conn)),
            patch.object(saved_places_ui, "create_saved_place_from_gps_fix", side_effect=lambda *a, **kw: service.create_saved_place_from_gps_fix(*a, conn=self.conn, now=self.now, **kw)),
            patch.object(saved_places_ui, "create_saved_place", side_effect=lambda *a, **kw: service.create_saved_place(*a, conn=self.conn, **kw)),
            patch.object(saved_places_ui, "update_saved_place", side_effect=lambda *a, **kw: service.update_saved_place(*a, conn=self.conn, **kw)),
            patch.object(saved_places_ui, "delete_saved_place", side_effect=lambda *a, **kw: service.delete_saved_place(*a, conn=self.conn, **kw)),
            patch.object(saved_places_ui, "delete_all_saved_location_data", side_effect=lambda: service.delete_all_saved_location_data(self.conn)),
        )

    def test_primary_save_uses_gps_coordinates_and_streamlit_reruns_do_not_duplicate(self):
        fake = FakeStreamlit(
            buttons={"saved_place_open_current_form": True},
            checks={"saved_place_current_confirm": True},
            values={"saved_place_current_name": "Campus", "saved_place_current_category": "College"},
        )
        patches = self.render_with(fake)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patches[9]:
            saved_places_ui.render_saved_places_settings()
            self.assertTrue(fake.session_state.saved_places_show_current_form)
            self.assertNotIn("saved_place_current_latitude", fake.form_inputs["saved_place_current_form"])
            self.assertNotIn("saved_place_current_longitude", fake.form_inputs["saved_place_current_form"])

            fake.buttons["saved_place_open_current_form"] = False
            fake.submits["saved_place_current_submit"] = True
            with self.assertRaises(RerunRequested):
                saved_places_ui.render_saved_places_settings()

            rows = service.get_saved_places(self.conn)
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["latitude"], rows[0]["longitude"]),
                             (self.fix["latitude"], self.fix["longitude"]))
            self.assertEqual(rows[0]["radius_m"], 150.0)
            self.assertFalse(fake.session_state.saved_places_show_current_form)

            # A further Streamlit rerun does not resubmit the prior form action.
            saved_places_ui.render_saved_places_settings()
            self.assertEqual(len(service.get_saved_places(self.conn)), 1)

    def test_cancel_and_unconfirmed_form_do_not_save(self):
        fake = FakeStreamlit(
            buttons={"saved_place_open_current_form": True},
            checks={"saved_place_current_confirm": False},
        )
        patches = self.render_with(fake)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patches[9]:
            saved_places_ui.render_saved_places_settings()
            self.assertTrue(fake.disabled_buttons["saved_place_open_current_form"] is False)
            self.assertTrue(fake.session_state.saved_places_show_current_form)
            self.assertTrue(fake.disabled_submits["saved_place_current_submit"])
            self.assertEqual(service.get_saved_places(self.conn), [])

    def test_database_failure_is_reported_without_showing_save_success(self):
        fake = FakeStreamlit(
            buttons={"saved_place_open_current_form": True},
            submits={"saved_place_current_submit": True},
            checks={"saved_place_current_confirm": True},
            values={"saved_place_current_name": "Campus"},
        )
        patches = self.render_with(fake)
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             patch.object(saved_places_ui, "create_saved_place_from_gps_fix",
                          side_effect=sqlite3.OperationalError("database is locked")), \
             patches[6], patches[7], patches[8], patches[9]:
            saved_places_ui.render_saved_places_settings()
            fake.buttons["saved_place_open_current_form"] = False
            with patch.object(saved_places_ui.st, "rerun", side_effect=RerunRequested):
                # The failed save is handled in place and does not request a success rerun.
                saved_places_ui.render_saved_places_settings()
            self.assertTrue(any(
                name == "error" and "Could not save the location" in message
                for name, message in fake.messages
            ))
            self.assertFalse(any(name == "success" for name, _ in fake.messages))
            self.assertEqual(service.get_saved_places(self.conn), [])

            fake.buttons["saved_place_open_current_form"] = False
            fake.submits["saved_place_current_cancel"] = True
            with self.assertRaises(RerunRequested):
                saved_places_ui.render_saved_places_settings()
            self.assertFalse(fake.session_state.saved_places_show_current_form)
            self.assertEqual(service.get_saved_places(self.conn), [])

    def test_existing_saved_place_is_recognized_without_showing_raw_coordinates(self):
        service.create_saved_place(
            "Home", "Home", self.fix["latitude"], self.fix["longitude"], 150, conn=self.conn
        )
        service.set_classification_enabled(True, conn=self.conn)
        fake = FakeStreamlit(checks={"saved_places_classification_enabled": True})
        patches = self.render_with(fake)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patches[9]:
            saved_places_ui.render_saved_places_settings()
        self.assertTrue(any("Matches Saved Place" in message for _, message in fake.messages))
        # Raw coordinates are written only inside the separately expandable detail section.
        self.assertNotIn(f"{self.fix['latitude']:.6f}", [message for _, message in fake.messages])

    def test_missing_stale_and_inaccurate_fixes_disable_save_action(self):
        cases = (
            (None, "No recent GPS fix"),
            ({**self.fix, "timestamp": "2000-01-01T00:00:00+00:00"}, "15 minutes old"),
            ({**self.fix, "accuracy_m": 150}, "accuracy is too low"),
        )
        for fix, expected in cases:
            fake = FakeStreamlit()
            patches = self.render_with(fake)
            with self.subTest(expected=expected), patches[0], \
                 patch.object(saved_places_ui, "get_latest_gps_fix", return_value=fix), \
                 patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patches[9]:
                saved_places_ui.render_saved_places_settings()
                self.assertTrue(fake.disabled_buttons["saved_place_open_current_form"])
                self.assertTrue(any(expected in message for _, message in fake.messages))


if __name__ == "__main__":
    unittest.main()
