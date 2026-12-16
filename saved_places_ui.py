"""GPS-assisted, opt-in Streamlit controls for local Saved Places."""

from __future__ import annotations

import sqlite3

import streamlit as st

from saved_places_service import (
    CurrentGpsFixError,
    DuplicateSavedPlaceError,
    MAX_GEOFENCE_RADIUS_M,
    MIN_GEOFENCE_RADIUS_M,
    PLACE_CATEGORIES,
    create_saved_place,
    create_saved_place_from_gps_fix,
    delete_all_saved_location_data,
    delete_saved_place,
    get_classification_enabled,
    get_latest_gps_fix,
    get_saved_places,
    match_gps_to_saved_places,
    set_classification_enabled,
    update_saved_place,
    validate_current_gps_fix,
)


def _show_saved_places_error(action: str) -> None:
    st.error(f"Could not {action}. No success was recorded; check the local database and retry.")


def _render_current_location_card(fix, places, classification_enabled) -> None:
    """Show match status and a save form whose coordinates come only from GPS."""
    state = st.session_state
    if state.pop("saved_places_reset_current_confirmation", False):
        state["saved_place_current_confirm"] = False

    validation = validate_current_gps_fix(fix)
    with st.container(border=True):
        st.markdown("### Current Location")
        if not validation["ok"]:
            st.warning(validation["reason"])
        elif classification_enabled:
            match = match_gps_to_saved_places(
                validation["latitude"], validation["longitude"],
                validation["accuracy_m"], places, enabled=True,
            )
            if match["status"] == "matched":
                st.success(f"Matches Saved Place: {match['category']} · {match['place_name']}")
            else:
                st.info("Current location is Unclassified by Saved Places.")
        else:
            st.info("Saved Place matching is off. You can still save this location yourself.")

        if st.button(
            "Save this location",
            key="saved_place_open_current_form",
            type="primary",
            disabled=not validation["ok"],
            help=(None if validation["ok"] else validation["reason"]),
        ):
            state.saved_places_show_current_form = True

        if fix is not None:
            with st.expander("Advanced location details", expanded=False):
                st.write(f"Latitude: {fix['latitude']:.6f}")
                st.write(f"Longitude: {fix['longitude']:.6f}")
                accuracy = fix.get("accuracy_m")
                st.write(
                    f"GPS accuracy: ±{accuracy:.1f} m"
                    if accuracy is not None else "GPS accuracy: unavailable"
                )
                st.write(f"Fix time: {fix.get('timestamp') or 'unavailable'}")

        if state.get("saved_places_show_current_form") and validation["ok"]:
            st.caption("The current coordinates and accuracy are supplied by GPS; you do not need to enter them.")
            with st.form("saved_place_current_form"):
                place_name = st.text_input("Place name", key="saved_place_current_name")
                category = st.selectbox(
                    "Place category", PLACE_CATEGORIES, key="saved_place_current_category"
                )
                radius_m = st.number_input(
                    "Geofence radius (metres)", min_value=MIN_GEOFENCE_RADIUS_M,
                    max_value=MAX_GEOFENCE_RADIUS_M, value=150.0, step=25.0,
                    key="saved_place_current_radius",
                )
                confirmed = st.checkbox(
                    "I confirm that I want to save this GPS location locally.",
                    key="saved_place_current_confirm",
                )
                save_submitted = st.form_submit_button(
                    "Save place", key="saved_place_current_submit", disabled=not confirmed
                )
                cancel_submitted = st.form_submit_button(
                    "Cancel", key="saved_place_current_cancel"
                )

            if cancel_submitted:
                state.saved_places_show_current_form = False
                state.saved_places_reset_current_confirmation = True
                st.rerun()
            if save_submitted:
                try:
                    create_saved_place_from_gps_fix(
                        place_name,
                        category,
                        radius_m,
                        fix,
                        confirmed=bool(confirmed),
                    )
                except DuplicateSavedPlaceError as exc:
                    st.warning(
                        f"This location is already close to saved place "
                        f"'{exc.existing_place['name']}'. Edit that place to change its details."
                    )
                except CurrentGpsFixError as exc:
                    st.warning(str(exc))
                except Exception:
                    _show_saved_places_error("save the location")
                else:
                    state.saved_places_show_current_form = False
                    state.saved_places_reset_current_confirmation = True
                    state.saved_places_current_save_success = True
                    st.rerun()

    if state.pop("saved_places_current_save_success", False):
        st.success("Saved Place added locally.")


def _render_manual_place_form() -> None:
    with st.expander("Advanced: enter a location manually", expanded=False):
        st.caption("Use this only when you want to store coordinates other than the latest GPS fix.")
        with st.form("saved_place_manual_form"):
            name = st.text_input("Place name", key="saved_place_manual_name")
            category = st.selectbox("Category", PLACE_CATEGORIES, key="saved_place_manual_category")
            latitude = st.number_input(
                "Latitude", min_value=-90.0, max_value=90.0, value=0.0,
                format="%.6f", key="saved_place_manual_latitude",
            )
            longitude = st.number_input(
                "Longitude", min_value=-180.0, max_value=180.0, value=0.0,
                format="%.6f", key="saved_place_manual_longitude",
            )
            radius_m = st.number_input(
                "Radius (metres)", min_value=MIN_GEOFENCE_RADIUS_M,
                max_value=MAX_GEOFENCE_RADIUS_M, value=150.0, step=25.0,
                key="saved_place_manual_radius",
            )
            confirmed = st.checkbox(
                "I confirm that I want to store these coordinates locally.",
                key="saved_place_manual_confirm",
            )
            submitted = st.form_submit_button(
                "Add saved place", key="saved_place_manual_submit", disabled=not confirmed
            )
        if submitted:
            try:
                create_saved_place(name, category, latitude, longitude, radius_m)
            except DuplicateSavedPlaceError as exc:
                st.warning(f"A nearby saved place already exists: {exc.existing_place['name']}.")
            except Exception:
                _show_saved_places_error("save the place")
            else:
                st.success("Saved Place added locally.")
                st.rerun()


def _render_place_management(places) -> None:
    if not places:
        st.caption("No Saved Places have been created.")
        return

    st.markdown("**Edit or remove a Saved Place**")
    labels = {place["id"]: f"{place['category']} · {place['name']}" for place in places}
    selected_id = st.selectbox(
        "Saved Place", list(labels), format_func=lambda place_id: labels[place_id],
        key="saved_place_edit_selection",
    )
    selected = next(place for place in places if place["id"] == selected_id)
    with st.form(f"saved_place_edit_form_{selected_id}"):
        name = st.text_input("Name", value=selected["name"], key=f"saved_place_edit_name_{selected_id}")
        category = st.selectbox(
            "Category", PLACE_CATEGORIES, index=PLACE_CATEGORIES.index(selected["category"]),
            key=f"saved_place_edit_category_{selected_id}",
        )
        latitude = st.number_input(
            "Latitude", min_value=-90.0, max_value=90.0, value=selected["latitude"],
            format="%.6f", key=f"saved_place_edit_latitude_{selected_id}",
        )
        longitude = st.number_input(
            "Longitude", min_value=-180.0, max_value=180.0, value=selected["longitude"],
            format="%.6f", key=f"saved_place_edit_longitude_{selected_id}",
        )
        radius_m = st.number_input(
            "Radius (metres)", min_value=MIN_GEOFENCE_RADIUS_M,
            max_value=MAX_GEOFENCE_RADIUS_M, value=selected["radius_m"], step=25.0,
            key=f"saved_place_edit_radius_{selected_id}",
        )
        confirmed = st.checkbox(
            "I confirm these edits to the locally stored place.",
            key=f"saved_place_edit_confirm_{selected_id}",
        )
        save_edit = st.form_submit_button(
            "Save place changes", key=f"saved_place_edit_submit_{selected_id}",
            disabled=not confirmed,
        )
    if save_edit:
        try:
            update_saved_place(selected_id, name, category, latitude, longitude, radius_m)
        except Exception:
            _show_saved_places_error("update the place")
        else:
            st.success("Saved Place updated locally.")
            st.rerun()

    delete_confirm = st.checkbox(
        f"Confirm deleting {selected['name']}.", key=f"saved_place_delete_confirm_{selected_id}"
    )
    if st.button("Delete selected Saved Place", disabled=not delete_confirm):
        try:
            delete_saved_place(selected_id)
        except Exception:
            _show_saved_places_error("delete the place")
        else:
            st.success("Saved Place deleted.")
            st.rerun()


def render_saved_places_settings() -> None:
    """Render current-location save card and opt-in local Saved Places settings."""
    try:
        places = get_saved_places()
        latest_fix = get_latest_gps_fix()
        stored_enabled = get_classification_enabled()
    except sqlite3.OperationalError:
        _show_saved_places_error("read local Saved Places data")
        return

    _render_current_location_card(latest_fix, places, stored_enabled)

    with st.expander("Saved Places settings", expanded=False):
        st.caption(
            "Place names and coordinates stay in this local SQLite database. Matching runs on this device "
            "and never sends saved coordinates to an external service. This database is single-user shared "
            "local storage; anyone with access to its file may be able to access the location data."
        )
        if "saved_places_classification_enabled" not in st.session_state:
            st.session_state.saved_places_classification_enabled = stored_enabled
        enabled = st.checkbox(
            "Enable Saved Place matching (preview only; activity blocks are not relabeled)",
            key="saved_places_classification_enabled",
            help="Off by default. Matching uses only places you explicitly save.",
        )
        classification_enabled = stored_enabled
        if bool(enabled) != stored_enabled:
            try:
                set_classification_enabled(bool(enabled))
                classification_enabled = bool(enabled)
            except Exception:
                _show_saved_places_error("update the matching setting")

        if classification_enabled and latest_fix:
            validation = validate_current_gps_fix(latest_fix)
            if validation["ok"]:
                match = match_gps_to_saved_places(
                    validation["latitude"], validation["longitude"],
                    validation["accuracy_m"], places, enabled=True,
                )
                if match["status"] == "matched":
                    st.caption(f"Current-fix preview: {match['category']} · {match['place_name']}.")
                else:
                    st.caption("Current-fix preview: Unclassified.")

        st.caption(
            "Automatic unfamiliar-place suggestions are deferred until reliable dwell detection is available. "
            "No unfamiliar location is automatically saved or prompted."
        )
        _render_manual_place_form()
        _render_place_management(places)

        st.markdown("**Remove stored location information**")
        st.caption(
            "This removes Saved Places, GPS history, and derived activity blocks, including manual corrections. "
            "Air-quality station readings are retained, and matching is switched off."
        )
        clear_confirm = st.checkbox(
            "I understand this permanently removes the location data listed above.",
            key="saved_place_clear_all_confirm",
        )
        if st.button("Delete all saved location data", disabled=not clear_confirm):
            try:
                deleted = delete_all_saved_location_data()
                st.session_state.saved_places_classification_enabled = False
                st.session_state.tracking_active = False
                st.success(
                    "Location data deleted: "
                    f"{deleted['saved_places']} places, {deleted['gps_fixes']} GPS fixes, "
                    f"{deleted['activity_blocks']} activity blocks."
                )
                st.rerun()
            except Exception:
                _show_saved_places_error("remove saved location information")
