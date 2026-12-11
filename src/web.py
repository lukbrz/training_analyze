"""Browser GUI (NiceGUI): the TUI's screens with real web graphics — AG Grid tables, ECharts
charts, Leaflet maps, stat tiles — and the same single-key shortcuts, shown in a clickable
footer. All behaviour comes from the shared modules (services, laps_session,
workout_library, display); this file is only presentation.

On a laptop it's served on 127.0.0.1 only: the app holds a logged-in Garmin session, so
it must not be reachable from the network. On a server (see server/SETUP.md) it listens
on the network behind a password (TA_PASSWORD), and with --server it keeps itself up to
date: a sync whenever the app is opened and the last one is over an hour old, and a
nightly sync + reprocess. Map tiles are loaded by the browser straight from OpenStreetMap
(with the attribution Leaflet shows).
"""

import argparse
import asyncio
import hmac
import logging
import os
import secrets
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

# NiceGUI keeps browser sessions (sign-ins) in NICEGUI_STORAGE_PATH, by default ./.nicegui —
# keep them with the athlete's data instead (the server's volume), so they survive updates.
os.environ.setdefault(
    "NICEGUI_STORAGE_PATH",
    str(Path(os.environ.get("TA_HOME") or Path(__file__).resolve().parent.parent) / "data" / ".nicegui"),
)

from fastapi import Request  # noqa: E402 (after the storage path is set)
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402

from nicegui import app, background_tasks, run, ui  # noqa: E402

import applog
import compare
import data_mirror
import display
import notes
import fit_parser
import garmin_client
import leaderboard
import services
import settings
import storage
import tpv_import
import training_export
import training_load
import workout_library
from theme import COLORS, SERIES_COLORS, SPORT_COLORS
from laps_session import MAP_METRICS, LapsError, LapsSession
from models import format_distance
from web_common import (
    APP_TITLE,
    ECHART_BASE,
    ROW_EVENT_ARGS,
    Frame,
    State,
    leave,
    axis_style,
    chart_panel,
    copy,
    draw_track,
    escape,
    grid,
    grid_rows,
    instrument_events,
    phone_activity_columns,
    layers_payload,
    legend_html,
    notify,
    on_row_change,
    open_on_tap,
    row_context_menu,
    run_job,
    run_with_progress,
    select_row,
    selected_row,
    set_selected,
    stat_strip,
    stat_tiles,
    track_payload,
)
from workout_library import LibraryError, WorkoutLibrary

ALL_SPORTS = "__all__"
MAX_WORKOUT_UPLOAD_BYTES = 5_000_000


# --- Login ---------------------------------------------------------------------------


@ui.page("/login")
def login_page() -> None:
    Frame("Log in to Garmin Connect")
    pending = {"garmin": None}
    with ui.card().classes("ta-card p-6 gap-3").style("width: 420px"):
        ui.label("Log in to Garmin Connect").classes("text-lg font-semibold")
        status = ui.label("").classes("ta-status")
        email = ui.input("Email").classes("w-full")
        password = ui.input("Password", password=True, password_toggle_button=True).classes("w-full")
        mfa = ui.input("MFA code").classes("w-full")
        mfa.visible = False
        submit = ui.button("Log in").classes("w-full")

    async def do_submit() -> None:
        submit.disable()
        try:
            if pending["garmin"] is not None:
                status.set_text("Verifying code...")
                client = await run.io_bound(garmin_client.complete_mfa, pending["garmin"], mfa.value.strip())
            else:
                status.set_text("Logging in...")
                client = await run.io_bound(garmin_client.begin_login, email.value.strip(), password.value)
        except garmin_client.MfaRequired as e:
            pending["garmin"] = e.garmin
            status.set_text("Enter the MFA code sent to your device")
            mfa.visible = True
            submit.enable()
            return
        except Exception as e:  # wrong password, network...
            status.set_text("")
            notify(str(e), "error")
            submit.enable()
            return
        State.client = client
        ui.navigate.to("/")

    submit.on_click(do_submit)
    for field in (email, password, mfa):
        field.on("keydown.enter", do_submit)


# --- Activities ----------------------------------------------------------------------


@ui.page("/")
def main_page() -> None:
    if State.client is None and not storage.SESSION_DIR.exists():
        ui.navigate.to("/login")
        return
    frame = Frame("Activities")
    state = {"shown": [], "sport": ALL_SPORTS}
    status = ui.label("").classes("ta-status")
    with ui.row().classes("items-center gap-2"):
        sync_button = ui.button("Sync (s)")
        # On a phone these are in the actions menu (Frame), which leaves room for the list.
        reprocess_button = ui.button("Reprocess (r)").props("outline").classes("ta-wide-only")
        ui.button("Routes (o)", on_click=lambda: ui.navigate.to("/routes")).props("outline").classes("ta-wide-only")
        ui.button("Workouts (w)", on_click=lambda: ui.navigate.to("/workouts")).props("outline").classes("ta-wide-only")
        ui.button("Calendar (c)", on_click=lambda: ui.navigate.to("/calendar")).props("outline").classes("ta-wide-only")
        period_select = ui.select(dict(settings.PERIOD_CHOICES), value=settings.get("activity_period_days")).classes("w-36").props("dense outlined")
        sport_select = ui.select({ALL_SPORTS: "All sports"}, value=ALL_SPORTS).classes("w-36").props("dense outlined")
    table = grid(display.ACTIVITY_COLUMNS, [], height="calc(100vh - 230px)")
    phone_activity_columns(table)

    def render() -> None:
        activities, hidden = services.listed_activities(period_select.value or 0)
        routes_by_id = {r.route_id: r for r in storage.load_routes()}
        sports = sorted({a.sport for a in activities})
        sport_select.set_options({ALL_SPORTS: "All sports", **{s: s.title() for s in sports}}, value=state["sport"] if state["sport"] in sports else ALL_SPORTS)
        shown = sorted((a for a in activities if state["sport"] == ALL_SPORTS or a.sport == state["sport"]), key=lambda a: a.start_time_local, reverse=True)
        state["shown"] = shown
        rows = [display.activity_row(a, routes_by_id[a.route_id].name if a.route_id in routes_by_id else "–") for a in shown]
        table.options["rowData"] = grid_rows(rows, [{"_sport_color": SPORT_COLORS.get(a.sport, COLORS["fg"])} for a in shown])
        table.options["columnDefs"][2][":cellStyle"] = "params => ({color: params.data._sport_color})"
        table.update()
        status.set_text(display.activities_status(len(shown), len(activities), hidden, period_select.value or 0))

    def on_sport(e) -> None:
        state["sport"] = e.value or ALL_SPORTS
        render()

    sport_select.on_value_change(on_sport)

    def on_period(e) -> None:
        settings.save({"activity_period_days": e.value or 0})  # the next start opens on it too
        render()

    period_select.on_value_change(on_period)

    def open_row(row: int | None) -> None:
        if row is not None and 0 <= row < len(state["shown"]):
            ui.navigate.to(f"/activity/{state['shown'][row].activity_id}")

    table.on("rowDoubleClicked", lambda e: open_row(e.args["data"]["_row"]), args=ROW_EVENT_ARGS)
    open_on_tap(table, open_row)

    async def open_selected() -> None:
        open_row(await selected_row(table))

    async def job(fn, *args) -> None:
        sync_button.disable()
        reprocess_button.disable()
        try:
            message = await run_with_progress(status, fn, *args)
        except Exception as e:
            message = f"Failed: {e}"
        sync_button.enable()
        reprocess_button.enable()
        render()
        status.set_text(message)
        notify(message)

    async def sync() -> None:
        if State.client is None:
            notify("Not logged in to Garmin", "warning")
            return
        await job(services.sync_activities, State.client)

    async def sync_history() -> None:
        if State.client is None:
            notify("Not logged in to Garmin", "warning")
            return
        with ui.dialog() as dialog, ui.card().classes("ta-card p-6"):
            ui.html(escape(services.FULL_HISTORY_PROMPT)).classes("ta-pre")
            with ui.row().classes("gap-2 justify-end w-full"):
                ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("outline")
                ui.button("Sync full history", on_click=lambda: dialog.submit(True))
        confirmed = await dialog
        dialog.delete()
        if confirmed:
            await job(lambda progress: services.sync_activities(State.client, progress, full_history=True))

    async def import_tpv() -> None:
        uploaded: list[str] = []

        async def save(e) -> None:
            name = Path(e.file.name).name
            if not name:
                return
            storage.IMPORT_DIR.mkdir(parents=True, exist_ok=True)
            await e.file.save(storage.IMPORT_DIR / name)
            uploaded.append(name)
            files.set_text("Uploaded: " + ", ".join(uploaded))

        with ui.dialog() as dialog, ui.card().classes("ta-card p-6"):
            ui.html(escape(
                f"{tpv_import.IMPORT_PROMPT}\n\nUpload the files here (they are kept in {storage.IMPORT_DIR} "
                "on the server), then press Import."
            )).classes("ta-pre")
            ui.upload(on_upload=save, multiple=True, auto_upload=True).props('accept=".zip,.fit,.gz,.gpx" flat bordered').classes("w-full")
            files = ui.label("").classes("ta-status")
            with ui.row().classes("gap-2 justify-end w-full"):
                ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("outline")
                ui.button("Import", on_click=lambda: dialog.submit(True))
        confirmed = await dialog
        dialog.delete()
        if confirmed:
            await job(tpv_import.import_message)

    async def options() -> None:
        actions = {"sync_history": sync_history, "import_tpv": import_tpv}
        with ui.dialog() as dialog, ui.card().classes("ta-card p-6 gap-2"):
            ui.label(display.MAIN_OPTIONS_PROMPT).classes("font-semibold")
            for key, text in [(k, t) for k, t in display.MAIN_OPTIONS if k not in display.DESKTOP_ONLY_OPTIONS]:
                ui.button(text, on_click=lambda key=key: dialog.submit(key)).props("flat no-caps align=left").classes("w-full")
            ui.button("Cancel", on_click=lambda: dialog.submit(None)).props("outline")
        chosen = await dialog
        dialog.delete()
        if chosen:
            await actions[chosen]()

    sync_button.on_click(sync)
    reprocess_button.on_click(lambda: job(services.reprocess_activities))
    frame.bind("s", "Sync", sync)
    frame.bind("r", "Reprocess", lambda: job(services.reprocess_activities))
    frame.bind("o", "Routes", lambda: ui.navigate.to("/routes"))
    frame.bind("w", "Workouts", lambda: ui.navigate.to("/workouts"))
    frame.bind("c", "Calendar & load", lambda: ui.navigate.to("/calendar"))
    frame.bind("p", "Settings", lambda: ui.navigate.to("/settings"))
    frame.bind("x", "Options", options)
    frame.bind("Enter", "Open", open_selected, shown_key="enter")
    frame.bind("y", "Copy table", lambda: copy(display.tsv(display.ACTIVITY_COLUMNS, [display.activity_row(a, "") for a in state["shown"]]), f"{len(state['shown'])} activities"))
    row_context_menu(table, lambda row: display.activity_menu(state["shown"][row]) if 0 <= row < len(state["shown"]) else [], {
        "open": open_selected,
        "copy": lambda: copy(display.tsv(display.ACTIVITY_COLUMNS, [display.activity_row(a, "") for a in state["shown"]]), f"{len(state['shown'])} activities"),
    })
    render()

    if State.server:
        # The server keeps itself up to date: show what its background sync is doing, and
        # redraw the list when one finishes.
        background = ui.label("").classes("ta-status")
        seen = {"version": State.data_version}

        def watch_background() -> None:
            background.set_text(State.background_message)
            if State.data_version != seen["version"]:
                seen["version"] = State.data_version
                render()

        ui.timer(1.0, watch_background)
        if State.client is not None and not State.background_running and services.sync_is_stale():
            background_tasks.create(_background("Sync", services.sync_activities, State.client))


# --- Settings --------------------------------------------------------------------------


@ui.page("/settings")
def settings_page() -> None:
    frame = Frame("Settings")
    values = settings.load()
    inputs: dict[str, object] = {}
    with ui.column().classes("gap-1"):
        for field in settings.FIELDS:
            if field.kind == "bool":
                inputs[field.key] = ui.checkbox(field.label, value=values[field.key])
            elif field.kind == "choice":
                ui.label(field.label).classes("font-semibold mt-2")
                inputs[field.key] = ui.select(dict(field.options), value=values[field.key]).classes("w-48").props("dense outlined")
            elif field.kind == "split":
                ui.label(field.label).classes("font-semibold mt-2")
                inputs[field.key] = ui.input(value=values[field.key], placeholder="none").classes("w-48").props("dense outlined")
            else:
                ui.label(field.label).classes("font-semibold mt-2")
                with ui.row().classes("gap-2"):
                    inputs[field.key] = {
                        sport: ui.checkbox(sport, value=sport in values[field.key]) for sport in settings.SPORT_GROUPS
                    }
            ui.label(field.help).classes("ta-status")

    def save() -> None:
        new = {}
        for field in settings.FIELDS:
            widget = inputs[field.key]
            if field.kind == "split":
                new[field.key] = (widget.value or "").strip()
            else:
                new[field.key] = widget.value if field.kind in ("bool", "choice") else [s for s, box in widget.items() if box.value]
        try:
            settings.save(new)
        except ValueError as e:
            notify(str(e), "warning")
            return
        notify(f"Settings saved to {storage.SETTINGS_PATH}")
        leave()

    with ui.row().classes("gap-2 mt-4"):
        ui.button("Save", on_click=save)
        ui.button("Cancel", on_click=leave).props("outline")
    frame.bind_back()


# --- Laps (with map / phases / compare / zones tabs) --------------------------------

LAP_ROW_STYLE = (
    "params => params.data._kind === 'interval' ? {fontWeight: 600}"
    f" : params.data._kind === 'phase' ? {{color: '{COLORS['comment']}', fontStyle: 'italic'}}"
    f" : params.data._kind === 'header' ? {{fontWeight: 700, color: '{COLORS['accent']}', background: '{COLORS['surface2']}'}} : {{}}"
)
MAP_MODES = [(str(key), text, metric) for key, (metric, text) in enumerate(MAP_METRICS.items(), start=1)]


async def edit_note_dialog(title: str, text: str) -> str | None:
    """A note editor (notes.py): the new text, or None when cancelled."""
    with ui.dialog() as dialog, ui.card().classes("ta-card p-6 gap-3").style("width: 560px; max-width: 94vw"):
        ui.label(title).classes("text-lg font-semibold")
        ui.label(notes.EDIT_PROMPT).classes("ta-status")
        box = ui.textarea(value=text).classes("w-full").props("autofocus autogrow outlined")
        with ui.row().classes("gap-2 justify-end w-full"):
            ui.button("Cancel", on_click=lambda: dialog.submit(None)).props("outline")
            ui.button("Save", on_click=lambda: dialog.submit(box.value or ""))
    result = await dialog
    dialog.delete()
    return result


@ui.page("/activity/{activity_id}")
def laps_page(activity_id: str) -> None:
    _, activities = storage.load_index()
    activity = next((a for a in activities if a.activity_id == activity_id), None)
    frame = Frame(activity.name if activity else "Activity not found")
    if activity is None:
        frame.bind_back()
        return
    session = LapsSession(activity)
    state = {"rows": [], "map_mode": "speed_mps", "x": "time", "value": "absolute", "smooth": compare.DEFAULT_SMOOTHING_S, "speed_note": None}

    ui.query("body").classes("ta-dense")
    with frame.info:  # in the header, beside the activity's name
        ui.html(f"<span style='color:{SPORT_COLORS.get(activity.sport, COLORS['fg'])}; font-weight:600'>· {activity.sport}</span>")
        ui.label(f"·  {activity.start_time_local.replace('T', ' ')[:16]}").classes("ta-status")
        route_label = ui.label("").classes("ta-status")
        rename_button = ui.button(icon="edit", on_click=lambda: rename_route()).props("flat dense round size=sm").tooltip("Rename this route (e)")

    def show_route() -> None:
        route = next((r for r in storage.load_routes() if r.route_id == activity.route_id), None)
        route_label.set_text(f"·  {route.name}" if route else "·  no route")
        rename_button.set_visibility(route is not None)

    async def rename_route() -> None:
        route = next((r for r in storage.load_routes() if r.route_id == activity.route_id), None)
        if route is None:
            notify("This activity has no route (no GPS track) — sync or reprocess to match one", "warning")
            return
        shared = sum(a.route_id == route.route_id for a in activities)
        with ui.dialog() as dialog, ui.card().classes("ta-card p-6 gap-3").style("width: 400px; max-width: 92vw"):
            ui.label("Rename route").classes("text-lg font-semibold")
            ui.label(f"The new name shows on all {shared} activities on this route." if shared > 1 else "").classes("ta-status")
            name_input = ui.input("Name", value=route.name).classes("w-full").props("autofocus")
            name_input.on("keydown.enter", lambda: dialog.submit(name_input.value))
            with ui.row().classes("gap-2 justify-end w-full"):
                ui.button("Cancel", on_click=lambda: dialog.submit(None)).props("outline")
                ui.button("Rename", on_click=lambda: dialog.submit(name_input.value))
        new_name = await dialog
        dialog.delete()
        if new_name is None or new_name.strip() == route.name:
            return
        try:
            renamed = services.rename_route(route.route_id, new_name)
        except ValueError as e:
            notify(str(e), "warning")
            return
        show_route()
        notify(f"Route renamed to {renamed.name}")

    note_label = ui.label("").classes("ta-status").style("white-space: pre-wrap")

    def show_note() -> None:
        note = session.note()
        note_label.set_text(f"Note: {note}" if note else "")
        note_label.set_visibility(bool(note))

    async def edit_note() -> None:
        text = await edit_note_dialog("Note for the coach", session.note())
        if text is not None:
            notify(session.save_note(text))
            show_note()

    show_route()
    show_note()
    stat_tiles(display.activity_stats(activity))
    metrics_area = ui.column().classes("w-full gap-0")  # filled once the record stream is loaded
    if session.multisport:
        with ui.row().classes("w-full gap-3 ta-tiles"):
            for name, sport, stats in display.leg_stats(storage.load_laps(activity_id)):
                lines = "".join(
                    f"<div><span class='unit' style='margin:0'>{s.label}</span> <b style='color:{COLORS.get(s.color, COLORS['fg']) if s.color else COLORS['fg']}'>{s.value}</b><span class='unit'>{s.unit}</span></div>"
                    for s in stats
                )
                ui.html(f"<div class='val' style='font-size:1.1rem; color:{SPORT_COLORS.get(sport, COLORS['fg'])}'>{name}</div>{lines}").classes("ta-tile")

    with ui.tabs().classes("w-full").props("dense active-color=primary indicator-color=primary align=left") as tabs:
        laps_tab = ui.tab("Laps")
        map_tab = ui.tab("Map (g)")
        phases_tab = ui.tab("Phases (h)")
        compare_tab = ui.tab("Compare (c)")
        zones_tab = ui.tab("Zones (z)")
        power_tab = ui.tab("Power (w)") if training_load.sport_family(activity.sport) == "cycling" else None
        sets_tab = ui.tab("Sets (t)") if services.is_strength(activity) else None
    # A gym session opens on its sets; everything else on its laps.
    with ui.tab_panels(tabs, value=sets_tab or laps_tab).classes("w-full").style("background: transparent"):
        with ui.tab_panel(laps_tab).classes("p-0 gap-2"):
            with ui.row().classes("w-full items-center gap-2 no-wrap ta-wrap"):
                split_input = ui.input(placeholder="400 = metres · 60s / 1m / 1:30 = time").classes("flex-grow").style("min-width: 220px").props("dense outlined")
                ui.button("Split", on_click=lambda: run_op(lambda: session.split(split_input.value or ""))).props("outline")
                ui.button("Split intervals (i)", on_click=lambda: split_intervals()).props("outline")
                filter_button = ui.button("Interval only (f)", on_click=lambda: toggle_filter()).props("outline")
                ui.button("Reset", on_click=lambda: run_op(session.reset)).props("outline")
                with ui.button(icon="map", on_click=lambda: toggle_side_map()).props("flat dense round") as map_toggle:
                    map_tip = ui.tooltip("")
            # The table only needs part of the width: the rest shows the track, with the selected
            # row's lap highlighted (g opens the big map tab). The bar between them drags, and
            # M hides the map; both are remembered (per browser).
            prefs = app.storage.user
            splitter = ui.splitter(value=prefs.get("laps_split", 60), limits=(25, 85)).classes("w-full ta-splitter ta-fill")
            with splitter.before:
                table = grid(session.columns, [], height="100%", row_style=LAP_ROW_STYLE).classes("ta-table")
            with splitter.after:
                side_map = ui.leaflet(center=(52.0, 19.0), zoom=13).classes("ta-map").style("height: 100%; width: calc(100% - 6px); margin-left: 6px")
            splitter.on_value_change(lambda e: prefs.update(laps_split=round(e.value, 1)))
            interval_area = ui.column().classes("w-full")
        with ui.tab_panel(map_tab).classes("p-0 gap-2"):
            with ui.row().classes("items-center gap-2"):
                map_buttons = {attr: ui.button(f"{text} ({key})", on_click=lambda a=attr: draw_map(a)).props("outline") for key, text, attr in MAP_MODES}
            leaflet = ui.leaflet(center=(52.0, 19.0), zoom=13).classes("w-full ta-map ta-fill").style("height: calc(100vh - 420px)")
            map_legend = ui.html("")
        with ui.tab_panel(phases_tab).classes("p-0"):
            phases_area = ui.column().classes("w-full gap-2")
        with ui.tab_panel(compare_tab).classes("p-0"):
            with ui.row().classes("items-center gap-2 ta-wrap"):
                compare_buttons = {}
                for kind, choices in (("x", compare.X_MODES), ("value", compare.VALUE_MODES), ("smooth", compare.SMOOTHING_CHOICES)):
                    for value, text in choices:
                        compare_buttons[(kind, value)] = ui.button(text, on_click=lambda k=kind, v=value: draw_compare(**{k: v})).props("outline")
                    ui.element("div").style("width: 12px")
                ui.label("click a chart to enlarge it").classes("ta-status")
            compare_area = ui.column().classes("w-full gap-2")
        with ui.tab_panel(zones_tab).classes("p-0"):
            zones_area = ui.column().classes("w-full gap-2")
        if power_tab is not None:
            with ui.tab_panel(power_tab).classes("p-0"):
                power_area = ui.column().classes("w-full gap-2")
        if sets_tab is not None:
            with ui.tab_panel(sets_tab).classes("p-0"):
                sets_area = ui.column().classes("w-full gap-2")

    def show_side_map(shown: bool) -> None:
        splitter.classes(remove="ta-nomap") if shown else splitter.classes("ta-nomap")
        map_toggle.props(f"color={'primary' if shown else 'grey'}")
        map_tip.set_text("Hide the map (M)" if shown else "Show the map (M)")

    def toggle_side_map() -> None:
        prefs["laps_map"] = not prefs.get("laps_map", True)
        show_side_map(prefs["laps_map"])

    def rebuild(keep_row: int | None = None) -> None:
        state["rows"] = session.rows()
        table.options["rowData"] = grid_rows([r.values for r in state["rows"]], [{"_kind": r.kind} for r in state["rows"]])
        for column in session.right_aligned_columns:
            table.options["columnDefs"][column]["cellStyle"] = {"textAlign": "right"}
        table.update()
        hint = session.take_cursor_hint()
        keep_row = hint if hint is not None else keep_row
        select_row(table, keep_row)
        if session.records is not None:  # laps/marks changed: redraw the side map's highlights
            background_tasks.create(refresh_side_map(keep_row))
        interval_area.clear()
        stats = display.interval_stats(session.marked_laps(), activity.sport)
        with interval_area:
            if stats:
                stat_tiles(stats)
            else:
                ui.label(session.interval_summary()).classes("ta-status")

    def run_op(operation, keep_row: int | None = None) -> bool:
        try:
            message = operation()
        except LapsError as e:
            notify(str(e), "warning")
            return False
        rebuild(keep_row)
        if message:
            notify(message)
        return True

    async def toggle_interval() -> None:
        row = await selected_row(table)
        if row is not None:
            run_op(lambda: session.toggle_interval(row), keep_row=row)

    def split_intervals() -> None:
        run_op(lambda: session.split_intervals(split_input.value or ""))

    def toggle_filter() -> None:
        def toggle():
            warning = session.toggle_filter()
            filter_button.props(remove="outline") if session.show_intervals_only else filter_button.props("outline")
            if warning:
                notify(warning, "warning")
        run_op(toggle)

    async def physical_laps() -> None:
        try:
            radius = session.physical_laps_radius(split_input.value or "")
        except LapsError as e:
            notify(str(e), "warning")
            return
        notify("Detecting course loops...")
        laps = await run.io_bound(session.detect_physical_laps, radius)
        run_op(lambda: session.apply_physical_laps(laps))

    async def initial_load() -> None:
        """Track on the side map, then the PHYSICAL section (seconds each on a long ride)."""
        what = f"activity {activity_id} ({activity.sport}, {display.format_duration(activity.duration_s)})"
        with applog.timed(f"{what}: track on the side map", page_log):
            await refresh_side_map(0, fit=True)
        if session.records is not None:
            with applog.timed(f"{what}: advanced metrics", page_log):
                extra = display.activity_metric_stats(await run.io_bound(session.advanced_metrics), session.pause_stat(),
                                                      session.incline_stat(), await run.io_bound(session.power_stats))
            if extra:
                with metrics_area:
                    stat_tiles(extra, small=True)
        if not session.auto_detect:
            rebuild(await selected_row(table))  # (the CLIMBS section, found with the records)
            return
        try:
            with applog.timed(f"{what}: loop detection", page_log):
                laps = await run.io_bound(session.detect_physical_laps)
        except LapsError:
            session.physical_laps_failed()
            rebuild(await selected_row(table))
            return
        run_op(lambda: session.apply_physical_laps(laps, explicit=False), keep_row=await selected_row(table))

    async def refresh_side_map(row: int | None = None, fit: bool = False) -> None:
        selected = session.row_lap(row) if row is not None else None
        try:
            # First open of a long activity parses its FIT file (seconds): off the event loop.
            layers = await run.io_bound(session.map_layers, "speed_mps", selected)
        except LapsError:
            return
        if layers is not None:
            await draw_track(side_map, await run.io_bound(layers_payload, layers), fit=fit)

    async def draw_map(attr: str | None = None) -> None:
        tabs.set_value(map_tab)
        state["map_mode"] = attr or state["map_mode"]
        for a, b in map_buttons.items():
            b.props(remove="outline") if a == state["map_mode"] else b.props("outline")
        row = await selected_row(table)
        selected_lap = session.row_lap(row) if row is not None else None
        mode = state["map_mode"]
        if session.records is None:
            map_legend.set_content("<span class='ta-status'>Loading track...</span>")
        try:
            layers = await run.io_bound(session.map_layers, mode, selected_lap)
        except LapsError as e:
            notify(str(e), "warning")
            return
        if layers is None:
            map_legend.set_content("<span class='ta-status'>No GPS track for this activity</span>")
            return
        payload = await run.io_bound(layers_payload, layers)
        await draw_track(leaflet, payload)
        map_legend.set_content(legend_html(mode, activity.sport, payload["range"]))

    def show_phases() -> None:
        try:
            histograms = display.phase_histograms(session.histogram_phases(), activity.sport)
        except LapsError as e:
            notify(str(e), "warning")
            return
        tabs.set_value(phases_tab)
        phases_area.clear()
        with phases_area:
            for (title, rows), color in zip(histograms, (COLORS["accent"], COLORS["green"], COLORS["magenta"])):
                ui.echart({
                    **ECHART_BASE, "title": {"text": title, "left": "center", "textStyle": {"color": COLORS["fg"], "fontSize": 13}},
                    "xAxis": axis_style(type="category", data=[bar.label for bar in rows]),
                    "yAxis": axis_style(type="value", minInterval=1, name="Phases"),
                    # Outlier edge bars ("<x" / "≥y") in grey, the regular ones in the chart colour.
                    "series": [{"type": "bar", "data": [
                        {"value": bar.count, "itemStyle": {"color": COLORS["comment"] if bar.outlier else color}} for bar in rows
                    ], "itemStyle": {"borderRadius": [4, 4, 0, 0]}}],
                }).classes("w-full").style("height: 30vh")

    def draw_compare(x: str | None = None, value: str | None = None, smooth: int | None = None) -> None:
        try:
            marked, records, offset = session.compare_inputs()
        except LapsError as e:
            notify(str(e), "warning")
            return
        tabs.set_value(compare_tab)
        for kind, chosen in (("x", x), ("value", value), ("smooth", smooth)):
            if chosen is not None:
                state[kind] = chosen
        if state["speed_note"] is None:
            state["speed_note"] = services.speed_note(activity)
        for (kind, choice), b in compare_buttons.items():
            b.props(remove="outline") if state[kind] == choice else b.props("outline")
        charts = compare.interval_charts(
            marked, compare.interval_labels(marked), records, offset, state["x"], state["value"], state["smooth"], state["speed_note"],
        )
        compare_area.clear()
        with compare_area:
            for i, chart in enumerate(charts):
                chart_panel(frame, chart, legend=i == 0)

    def compare_key(kind: str) -> None:
        if tabs.value not in (compare_tab, "Compare (c)"):
            return
        if kind == "value":
            draw_compare(value="relative" if state["value"] == "absolute" else "absolute")
        else:
            choices = [seconds for seconds, _ in compare.SMOOTHING_CHOICES]
            draw_compare(smooth=choices[(choices.index(state["smooth"]) + 1) % len(choices)])

    async def show_zones() -> None:
        tabs.set_value(zones_tab)
        zones_area.clear()
        cached = storage.load_zones(activity_id)
        if cached is None:
            if State.client is None:
                with zones_area:
                    ui.label("Not logged in — zones aren't cached for this activity").classes("ta-status")
                return
            with zones_area:
                waiting = ui.label("Fetching zones from Garmin Connect...").classes("ta-status")

            def fetch():
                hr = garmin_client.get_hr_zones(State.client, activity_id)
                power = garmin_client.get_power_zones(State.client, activity_id)
                storage.save_zones(activity_id, hr, power)
                return hr, power

            try:
                cached = await run.io_bound(fetch)
            except Exception as e:
                waiting.set_text(f"Couldn't fetch zones: {e}")
                return
            waiting.delete()
        with zones_area:
            for title, zones in zip(("Heart rate", "Power"), cached):
                ui.label(title).classes("font-semibold")
                grid(display.ZONE_COLUMNS, grid_rows(display.zone_rows(zones)), height="28vh")

    def open_leaderboard() -> None:
        if activity.route_id is None:
            notify("This activity has no route (no GPS track) — sync or reprocess to match one", "warning")
            return
        ui.navigate.to(f"/leaderboard/{activity.route_id}?highlight={activity_id}")

    async def show_sets() -> None:
        if sets_tab is None:
            notify("Not a strength activity", "warning")
            return
        state["sets_loaded"] = True
        tabs.set_value(sets_tab)
        sets_area.clear()
        with sets_area:
            status = ui.label("Fetching sets from Garmin Connect...").classes("ta-status")
        try:
            sets = await run.io_bound(services.exercise_sets, State.client, activity_id)
        except Exception as e:
            status.set_text(f"Couldn't fetch sets: {e}")
            return
        if sets is None:
            status.set_text("Not logged in — sets aren't downloaded for this activity")
            return
        status.delete()
        with sets_area:
            ui.html(escape(display.strength_summary(sets))).classes("ta-pre")
            grid(display.SET_COLUMNS, grid_rows(display.strength_rows(sets)), height="55vh")

    async def show_power() -> None:
        if power_tab is None:
            notify("No ride power in this activity (power metrics are for rides)", "warning")
            return
        state["power_loaded"] = True
        tabs.set_value(power_tab)
        power_area.clear()
        with power_area:
            status = ui.label("Computing power metrics...").classes("ta-status")
        try:
            await run.io_bound(session.ensure_records)
            report = await run.io_bound(session.power_report)
            charts = await run.io_bound(session.power_charts)
        except Exception as e:
            status.set_text(f"Couldn't compute power metrics: {e}")
            return
        if report is None:
            status.set_text("No ride power in this activity (power metrics are for rides)")
            return
        status.delete()
        with power_area:
            for c in report.comparisons:
                ui.label(c.title).classes("font-semibold")
                ui.html("<ul style='margin:0 0 0 1.2em; list-style:disc'>" + "".join(f"<li>{escape(line)}</li>" for line in c.conclusions) + "</ul>")
                ui.label(display.comparison_facts(c)).classes("ta-status")
            if charts:  # the sources over the ride: where they part (a click enlarges a chart)
                with ui.row().classes("w-full gap-4 items-start ta-wrap"):
                    for chart in charts:
                        with ui.column().classes("gap-0").style("flex: 1 1 520px; min-width: 320px"):
                            chart_panel(frame, chart, height="300px")
            with ui.row().classes("w-full gap-4 items-start ta-wrap"):
                for table in display.power_tables(report):
                    wide = "Note" in table.columns  # (the metrics table's notes need the room)
                    with ui.column().classes("gap-1").style(f"flex: {'2 1 760px' if wide else '1 1 420px'}; min-width: 320px"):
                        ui.label(table.title).classes("font-semibold")
                        grid(table.columns, grid_rows(table.rows), height=f"{min(len(table.rows), 18) * 42 + 60}px")
            ui.button("Copy (y)", on_click=lambda: copy(display.power_text(report), "power report")).props("outline")

    async def go_back() -> None:
        if tabs.value != laps_tab and tabs.value != "Laps":
            tabs.set_value(laps_tab)
        else:
            leave()

    frame.bind_back(go_back)
    frame.bind("m", "Mark interval", toggle_interval)
    frame.bind("z", "Zones", show_zones)
    # Keys for what this activity has only, so the footer stays on one line.
    if sets_tab is not None:
        frame.bind("t", "Strength sets", show_sets)
    if power_tab is not None:  # clicking the tab loads it too
        frame.bind("w", "Power", show_power)
        tabs.on_value_change(lambda e: show_power() if e.value in (power_tab, "Power (w)") and not state.get("power_loaded") else None)
    if activity.route_id is not None:
        frame.bind("b", "Route leaderboard", lambda: open_leaderboard())
        frame.bind("e", "Rename route", rename_route)
    frame.bind("n", "Note for coach", edit_note)
    if sets_tab is not None:  # clicking the tab loads it too, not only the t key
        tabs.on_value_change(lambda e: show_sets() if e.value in (sets_tab, "Sets (t)") and not state.get("sets_loaded") else None)
    frame.bind("c", "Compare intervals", draw_compare)
    frame.keys["v"] = lambda: compare_key("value")  # compare tab: values / vs best
    frame.keys["s"] = lambda: compare_key("smooth")  # compare tab: next smoothing
    frame.bind("p", "Re-detect loops", physical_laps)
    frame.bind("i", "Split intervals", split_intervals)
    frame.bind("f", "Interval-only", toggle_filter)
    frame.bind("h", "Phases", show_phases)
    frame.bind("g", "Map", draw_map)
    frame.bind("M", "Side map", toggle_side_map, shown_key="M")
    for key, text, attr in MAP_MODES:
        frame.keys[key] = lambda a=attr: draw_map(a) if tabs.value in (map_tab, "Map (g)") else None
    frame.bind("y", "Copy table", lambda: copy(session.copy_tsv(), f"{len(state['rows'])} laps"))
    row_context_menu(table, lambda row: display.lap_menu(session.row(row)), {
        "toggle_interval": toggle_interval, "split_intervals": split_intervals, "toggle_filter": toggle_filter,
        "map": draw_map, "compare": draw_compare, "phase_metrics": show_phases, "physical_laps": physical_laps,
        "zones": show_zones, "power": show_power,
        "leaderboard": lambda: open_leaderboard(), "rename_route": rename_route, "note": edit_note,
        "copy": lambda: copy(session.copy_tsv(), f"{len(state['rows'])} laps"),
    })
    on_row_change(table, lambda row: set_selected(side_map, session.lap_coords(session.row_lap(row))))
    show_side_map(prefs.get("laps_map", True))
    tabs.on_value_change(lambda: ui.run_javascript("document.dispatchEvent(new Event('ta-fill'))"))
    rebuild(0)
    ui.timer(0.2, initial_load, once=True)
    if sets_tab is not None:
        ui.timer(0.1, show_sets, once=True)


# --- Routes --------------------------------------------------------------------------


@ui.page("/routes")
def routes_page() -> None:
    frame = Frame("Routes")
    state = {"grouped": [], "routes": [], "listed": [], "region_of": {}}
    status = ui.label("").classes("ta-status")
    with ui.row().classes("w-full no-wrap gap-4 ta-split"):
        with ui.column().classes("gap-2").style("flex: 1 1 45%"):
            with ui.row().classes("w-full items-center gap-2 no-wrap"):
                discipline_select = ui.select({display.ALL_ROUTES: "All disciplines"}, value=display.ALL_ROUTES).classes("w-40").props("dense outlined")
                region_select = ui.select({display.ALL_ROUTES: "All regions"}, value=display.ALL_ROUTES).classes("flex-grow").props("dense outlined")
            with ui.row().classes("w-full items-center gap-2 no-wrap"):
                rename_input = ui.input(placeholder="New name").classes("flex-grow").props("dense outlined")
                ui.button("Rename", on_click=lambda: rename()).props("outline")
            table = grid(display.ROUTE_COLUMNS, [], height="calc(100vh - 280px)").classes("ta-table")
        with ui.column().classes("gap-2").style("flex: 1 1 55%"):
            caption = ui.html("")
            leaflet = ui.leaflet(center=(52.0, 19.0), zoom=12).classes("w-full ta-map").style("height: calc(100vh - 230px)")

    def refresh() -> None:
        state["routes"] = storage.load_routes()
        state["listed"] = services.listed_routes()
        disciplines, regions = display.route_filter_options(state["listed"])
        for select, options in ((discipline_select, disciplines), (region_select, regions)):
            values = [v for v, _ in options]
            select.set_options(dict(options), value=select.value if select.value in values else display.ALL_ROUTES)
        render_routes()

    def render_routes() -> None:
        shown = display.filter_routes(state["listed"], discipline_select.value or display.ALL_ROUTES, region_select.value or display.ALL_ROUTES)
        # Rename looks routes up here; keep the Route objects that get saved.
        by_id = {r.route_id: r for r in state["routes"]}
        state["grouped"] = [(by_id.get(route.route_id, route), count) for route, count, _ in shown]
        state["region_of"] = {route.route_id: region for route, _, region in state["listed"]}
        table.options["rowData"] = grid_rows([display.route_row(r, n, region) for r, n, region in shown])
        table.update()
        status.set_text(f"{len(shown)} of {len(state['listed'])} routes with 2+ activities — click one to see it on the map, double-click to list its activities")

    discipline_select.on_value_change(lambda _: render_routes())
    region_select.on_value_change(lambda _: render_routes())

    async def show(row: int) -> None:
        if not 0 <= row < len(state["grouped"]):
            return
        route, count = state["grouped"][row]
        caption.set_content(
            f"<b>{route.name}</b> <span class='ta-status'>· {route.sport} · {state['region_of'].get(route.route_id, route.place or 'unknown place')} · "
            f"{format_distance(route.signature.distance_m)} · {count} activities</span>"
        )
        points = [[lat, lon] for lat, lon in route.signature.points]
        await draw_track(leaflet, track_payload(points, [None] * len(points)))
        # The stored signature is a coarse outline; swap in the latest activity's full track.
        _, activities = storage.load_index()
        latest = max((a for a in activities if a.route_id == route.route_id), key=lambda a: a.start_time_local, default=None)
        if latest is None or not storage.has_fit(latest.activity_id):
            return
        records = await run.io_bound(fit_parser.load_records, latest.activity_id, storage.fit_path(latest.activity_id).read_bytes())
        track = [[r.lat, r.lon] for r in records if r.lat is not None and r.lon is not None]
        if len(track) > len(points) and await selected_row(table) == row:
            await draw_track(leaflet, await run.io_bound(track_payload, track, [None] * len(track)))

    async def rename() -> None:
        row = await selected_row(table)
        if row is None:
            return
        name = (rename_input.value or "").strip()
        if not name:
            notify("Enter a new name", "warning")
            return
        state["grouped"][row][0].name = name
        storage.save_routes(state["routes"])
        rename_input.set_value("")
        refresh()

    on_row_change(table, show)
    table.on("rowDoubleClicked", lambda e: ui.navigate.to(f"/routes/{state['grouped'][e.args['data']['_row']][0].route_id}"), args=ROW_EVENT_ARGS)
    frame.bind_back()
    frame.bind("e", "Rename route", rename)

    async def open_leaderboard() -> None:
        row = await selected_row(table)
        if row is not None and row < len(state["grouped"]):
            ui.navigate.to(f"/leaderboard/{state['grouped'][row][0].route_id}")

    frame.bind("b", "Leaderboard", open_leaderboard)
    refresh()
    ui.timer(0.8, lambda: select_row(table, 0) if state["grouped"] else None, once=True)  # show the top route on the map


@ui.page("/leaderboard/{route_id}")
def leaderboard_page(route_id: str, highlight: str = "") -> None:
    route = next((r for r in storage.load_routes() if r.route_id == route_id), None)
    frame = Frame(f"Leaderboard — {route.name}" if route else "Route not found")
    frame.bind_back(lambda: back() if route else leave())
    if route is None:
        return
    state = {"board": None, "kind": "loops", "best_only": False, "marked": set()}
    status = ui.label(f"{route.name} — finding loops...").classes("ta-status")
    table = grid(display.LEADERBOARD_COLUMNS, [], height="calc(100vh - 170px)")
    compare_area = ui.column().classes("w-full gap-2")  # replaces the table while comparing (c)
    compare_area.set_visibility(False)

    def shown() -> list:
        board = state["board"]
        if board is None:
            return []
        if state["kind"] == "routes":
            return board.routes
        return leaderboard.best_per_activity(board.loops) if state["best_only"] else board.loops

    def render() -> None:
        efforts, board, kind = shown(), state["board"], state["kind"]
        other = len(board.routes if kind == "loops" else board.loops) if board else 0
        length = (board.loop_m if kind == "loops" else board.route_m) if board else None
        status.set_text(display.leaderboard_status(route.name, kind, length, efforts, state["best_only"], other))
        table.options["rowData"] = grid_rows(display.leaderboard_rows(efforts, route.sport, state["marked"]), [{"_mine": e.activity_id == highlight} for e in efforts])
        table.options[":getRowStyle"] = f"params => params.data._mine ? {{fontWeight: 600, color: '{COLORS['yellow']}'}} : {{}}"
        table.update()

    def toggle() -> None:
        state["best_only"] = not state["best_only"]
        render()

    def toggle_kind() -> None:
        state["kind"] = "routes" if state["kind"] == "loops" else "loops"
        render()

    def open_row(row: int) -> None:
        efforts = shown()
        if 0 <= row < len(efforts):
            ui.navigate.to(f"/activity/{efforts[row].activity_id}")

    async def mark() -> None:
        efforts, row = shown(), await selected_row(table)
        if row is not None and 0 <= row < len(efforts):
            state["marked"] ^= {efforts[row].key}
            render()
            select_row(table, min(row + 1, len(efforts) - 1))

    async def compare_efforts() -> None:
        board, kind = state["board"], state["kind"]
        length = (board.loop_m if kind == "loops" else board.route_m) if board else None
        try:
            charts = leaderboard.compare_charts(shown(), state["marked"], await selected_row(table), length)
        except ValueError as e:
            notify(str(e), "warning")
            return
        compare_area.clear()
        with compare_area:
            ui.label(f"{display.LEADERBOARD_KINDS[kind]} vs the fastest · click a chart to enlarge it · esc: back to the board").classes("ta-status")
            for chart in charts:
                chart_panel(frame, chart, height="38vh")
        table.set_visibility(False)
        compare_area.set_visibility(True)

    def back() -> None:
        if compare_area.visible:
            compare_area.set_visibility(False)
            table.set_visibility(True)
        else:
            leave()

    table.on("rowDoubleClicked", lambda e: open_row(e.args["data"]["_row"]), args=ROW_EVENT_ARGS)
    open_on_tap(table, open_row)
    frame.bind("m", "Mark to compare", mark)
    frame.bind("c", "Compare with #1", compare_efforts)
    frame.bind("w", "Loops / whole route", toggle_kind)
    frame.bind("o", "Best per ride / all", toggle)
    frame.bind("y", "Copy table", lambda: copy(display.tsv(display.LEADERBOARD_COLUMNS, display.leaderboard_rows(shown(), route.sport)), "leaderboard"))
    async def load() -> None:
        # The first time, finding loops on GPS-only activities takes a few seconds.
        board = await run_with_progress(status, lambda progress: leaderboard.route_leaderboard(route_id, progress))
        state["board"], state["kind"] = board, "loops" if board.loops else "routes"
        render()

    ui.timer(0.1, load, once=True)


@ui.page("/routes/{route_id}")
def route_activities_page(route_id: str) -> None:
    route = next((r for r in storage.load_routes() if r.route_id == route_id), None)
    frame = Frame(f"Route: {route.name}" if route else "Route not found")
    frame.bind_back()
    if route is None:
        return
    _, activities = storage.load_index()
    matching = sorted((a for a in activities if a.route_id == route_id), key=lambda a: a.start_time_local, reverse=True)
    ui.label(f"Route: {route.name}  |  {len(matching)} activities").classes("ta-status")
    table = grid(display.ACTIVITY_COLUMNS, grid_rows([display.activity_row(a, route.name) for a in matching]), height="calc(100vh - 180px)")
    phone_activity_columns(table)
    table.on("rowDoubleClicked", lambda e: ui.navigate.to(f"/activity/{matching[e.args['data']['_row']].activity_id}"), args=ROW_EVENT_ARGS)
    open_on_tap(table, lambda row: ui.navigate.to(f"/activity/{matching[row].activity_id}"))


# --- Workouts ------------------------------------------------------------------------


@ui.page("/workouts")
def workouts_page() -> None:
    frame = Frame("Workouts")
    library = WorkoutLibrary()
    status = ui.label("").classes("ta-status")
    table = grid(workout_library.COLUMNS, [], height="45vh", row_style=(
        f"params => params.data._kind === 'week' ? {{fontWeight: 600, color: '{COLORS['accent']}'}}"
        f" : params.data._kind === 'invalid' ? {{color: '{COLORS['red']}'}} : {{}}"
    ))
    with ui.card().classes("ta-card w-full p-4"):
        preview = ui.html("").classes("ta-pre")

    async def uploaded(e) -> None:
        # The planning agent's week zip or single workout JSON, into workouts/ (the folder
        # isn't at hand on a server); refresh() unpacks and validates it.
        name = Path(e.file.name).name
        if Path(name).suffix.lower() not in (".zip", ".json"):
            notify(f"{name}: only .zip week plans and .json workouts", "warning")
            return
        storage.WORKOUTS_DIR.mkdir(parents=True, exist_ok=True)
        (storage.WORKOUTS_DIR / name).write_bytes(await e.file.read())
        notify(f"Added {name}")
        refresh()

    ui.upload(label="Add a week plan (.zip) or workout (.json)", on_upload=uploaded, auto_upload=True, multiple=True,
              max_file_size=MAX_WORKOUT_UPLOAD_BYTES).props("accept=.zip,.json flat bordered").classes("w-full")

    def fill(select_key: str | None = None) -> None:
        rows = library.rows
        table.options["rowData"] = grid_rows([r.values for r in rows], [{"_kind": r.kind, "_key": r.key} for r in rows])
        table.update()
        keys = [r.key for r in rows]
        if select_key in keys:
            select_row(table, keys.index(select_key))
        status.set_text(library.status_text)

    def refresh() -> None:
        for message in library.refresh():
            notify(message, "information" if message.startswith("Unpacked") else "error")
        fill()

    async def selected_key() -> str | None:
        row = await table.get_selected_row()
        return row["_key"] if row else None

    def show_preview(key: str | None) -> None:
        text, is_error = library.preview(key)
        color = COLORS["red"] if is_error else COLORS["fg"]
        preview.set_content(f"<span style='color:{color}'>{escape(text)}</span>")

    def toggle(key: str | None) -> None:
        if key is None or not library.toggle_week(key):
            notify("Not part of a week plan", "warning")
            return
        fill(f"{workout_library.WEEK_KEY_PREFIX}{library.week_of(key)}")

    async def upload(items) -> None:
        if State.client is None:
            notify("Not logged in to Garmin", "warning")
            return
        notes = await run_with_progress(status, workout_library.upload_many, State.client, items)
        for severity, message in notes:
            notify(message, severity)
        refresh()

    async def upload_one() -> None:
        try:
            items, warning = library.single_upload(await selected_key())
        except LibraryError as e:
            notify(str(e), e.severity)
            return
        if warning:
            notify(warning, "warning")
        await upload(items)

    async def upload_week() -> None:
        try:
            items, prompt = library.week_upload(await selected_key())
        except LibraryError as e:
            notify(str(e), e.severity)
            return
        with ui.dialog() as dialog, ui.card().classes("ta-card p-6"):
            ui.html(escape(prompt)).classes("ta-pre")
            with ui.row().classes("gap-2 justify-end w-full"):
                ui.button("Cancel (n)", on_click=lambda: dialog.submit(False)).props("outline")
                ui.button("Upload (y)", on_click=lambda: dialog.submit(True))
        confirmed = await dialog
        if confirmed:
            await upload(items)

    on_row_change(table, lambda row: show_preview(library.rows[row].key if row < len(library.rows) else None))
    table.on("rowDoubleClicked", lambda e: toggle(e.args["data"]["_key"]) if e.args["data"]["_kind"] == "week" else None, args=ROW_EVENT_ARGS)

    async def toggle_selected() -> None:
        toggle(await selected_key())

    frame.bind_back()
    frame.bind("u", "Upload workout", upload_one)
    frame.bind("U", "Upload week", upload_week)
    frame.bind("x", "Expand/collapse week", toggle_selected)
    frame.bind("r", "Refresh", refresh)

    def workout_menu(row: int) -> list:
        rows = library.rows
        key = rows[row].key if 0 <= row < len(rows) else None
        return display.workout_menu(key, library.week_of(key) in library.week_dirs)

    row_context_menu(table, workout_menu, {
        "upload": upload_one, "upload_week": upload_week, "toggle_week": toggle_selected, "refresh": refresh,
    })
    refresh()
    show_preview(None)


# --- Training week -------------------------------------------------------------------


@ui.page("/calendar")
def calendar_page() -> None:
    frame = Frame("Calendar & training load")
    state = {"week": training_load.week_start(date.today()), "view": None}
    with ui.row().classes("w-full items-center gap-2 no-wrap ta-wrap"):
        ui.button("◀ Previous ([)", on_click=lambda: change(-7)).props("outline")
        week_title = ui.label("").classes("text-lg font-semibold flex-grow text-center ta-week-title")
        ui.button("Next (]) ▶", on_click=lambda: change(7)).props("outline")
        ui.button("This week (t)", on_click=lambda: this_week()).props("outline")
        ui.button("Refresh (r)", on_click=lambda: refresh()).props("outline").classes("ta-wide-only")
    # The week's rows are the page's main part: a one-line stat strip and a slim TSS bar
    # above them, a shorter fitness chart below.
    tiles_area = ui.column().classes("w-full gap-1")
    bar = ui.html("").classes("w-full")
    # As tall as the week's rows (a week is a dozen or so), so the chart follows right below.
    table = grid(display.WEEK_COLUMNS, [], height="auto", domLayout="autoHeight")
    notes = ui.label("").classes("ta-notes")
    chart = ui.echart({**ECHART_BASE}).classes("w-full").style("height: 230px")

    def load(keep_row: int | None = None) -> None:
        view = services.load_training_week(state["week"])
        state["view"] = view
        today = date.today()
        week_title.set_text(display.week_title(state["week"]))
        tiles_area.clear()
        with tiles_area:
            load, load_metrics, caption = display.week_strip_stats(view)
            stat_strip([(load, True), (load_metrics, False)], caption)
        parts = display.week_tss_parts(view)
        total = sum(parts.values()) or 1
        segments = "".join(
            f"<div style='width:{value / total * 100:.2f}%; background:{color}'>{name} {value}</div>"
            for name, value, color in (("done", parts["done"], COLORS["green"]), ("remaining", parts["remaining"], COLORS["accent"]), ("missed", parts["missed"], COLORS["red"]))
            if value
        )
        bar.set_content(
            f"<div class='ta-status' style='margin-bottom:2px'>{escape(display.week_tss_caption(view))}</div>"
            f"<div class='ta-bar' style='height:18px; font-size:0.75rem'>{segments}</div>"
        )
        rows, extras = [], []
        for item in view.visible_items:
            cells, color = display.week_item_cells(item, today)
            rows.append(cells)
            extras.append({"_color": COLORS.get(color, COLORS["fg"]) if color else COLORS["fg"],
                           "_sport_color": SPORT_COLORS.get(item.sport, COLORS["fg"]), "_today": item.day == today})
        table.options["rowData"] = grid_rows(rows, extras)
        table.options["columnDefs"][2][":cellStyle"] = "params => ({color: params.data._color})"
        table.options["columnDefs"][3][":cellStyle"] = "params => ({color: params.data._sport_color})"
        table.options[":getRowStyle"] = "params => params.data._today ? {fontWeight: 600} : {}"
        table.update()
        if keep_row is not None and rows:
            select_row(table, min(keep_row, len(rows) - 1))
        note_lines = list(view.notes)
        if not view.calendar_cached:
            note_lines.insert(0, "This week's calendar isn't downloaded yet — refreshing...")
        notes.set_text("\n".join(note_lines))
        points = view.pmc
        days = [p.day.isoformat() for p in points]
        split = next((i for i, p in enumerate(points) if p.day > today), len(points))

        def series(name, values, color):
            actual = [round(v, 1) if i < split else None for i, v in enumerate(values)]
            planned = [round(v, 1) if i >= split - 1 else None for i, v in enumerate(values)] if split < len(points) else []
            out = [{"type": "line", "name": name, "data": actual, "showSymbol": False, "lineStyle": {"width": 2.2}, "color": color}]
            if planned:
                out.append({"type": "line", "name": name, "data": planned, "showSymbol": False, "lineStyle": {"width": 2, "type": "dashed"}, "color": color})
            return out

        all_series = (
            series("CTL fitness", [p.ctl for p in points], COLORS["accent"])
            + series("ATL fatigue", [p.atl for p in points], COLORS["magenta"])
            + series("TSB form", [p.tsb for p in points], COLORS["yellow"])
        )
        all_series[0]["markLine"] = {"symbol": "none", "label": {"formatter": "today", "color": COLORS["comment"]},
                                     "lineStyle": {"color": COLORS["comment"], "type": "dashed"}, "data": [{"xAxis": today.isoformat()}]}
        chart.options.clear()
        chart.options.update({
            **ECHART_BASE,
            "title": {"text": "Fitness (CTL) / fatigue (ATL) / form (TSB) — dashed: planned", "left": "center", "textStyle": {"color": COLORS["fg"], "fontSize": 13}},
            "legend": {"data": ["CTL fitness", "ATL fatigue", "TSB form"], "bottom": 0, "textStyle": {"color": COLORS["fg"]}},
            "xAxis": axis_style(type="category", data=days, axisLabel={"color": COLORS["comment"], "formatter": "{value}"}),
            "yAxis": axis_style(type="value"),
            "series": all_series,
        })
        chart.update()

    async def refresh() -> None:
        if State.client is None:
            notify("Not logged in to Garmin — showing cached data", "warning")
            return
        try:
            warnings = await run_with_progress(week_title, services.refresh_training_data, State.client, state["week"])
        except Exception as e:
            notify(f"Refresh failed: {e}", "error")
            warnings = []
        for message in warnings:
            notify(message, "warning")
        load()

    async def change(days: int) -> None:
        state["week"] += timedelta(days=days)
        load()
        if not state["view"].calendar_cached:
            await refresh()

    async def this_week() -> None:
        state["week"] = training_load.week_start(date.today())
        load()

    async def selected_item() -> training_load.WeekItem | None:
        row = await selected_row(table)
        items = state["view"].visible_items
        return items[row] if row is not None and row < len(items) else None

    async def dialog_result(build) -> object:
        """Show a dialog built by `build(dialog)`; single-key shortcuts pause while it's open."""
        state["dialog"] = True
        with ui.dialog() as dialog, ui.card().classes("ta-card p-6 gap-2").style("min-width: 480px"):
            build(dialog)
        try:
            return await dialog
        finally:
            state["dialog"] = False
            dialog.delete()

    async def choose(prompt: str, options: list[str]) -> int | None:
        def build(dialog) -> None:
            ui.label(prompt).classes("font-semibold")
            for n, text in enumerate(options):
                ui.button(text, on_click=lambda n=n: dialog.submit(n)).props("flat no-caps align=left").classes("w-full")
            ui.button("Cancel", on_click=lambda: dialog.submit(None)).props("outline")
        return await dialog_result(build)

    async def confirm(prompt: str, label: str) -> bool:
        def build(dialog) -> None:
            ui.html(escape(prompt)).classes("ta-pre")
            with ui.row().classes("gap-2 justify-end w-full"):
                ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("outline")
                ui.button(label, on_click=lambda: dialog.submit(True))
        return bool(await dialog_result(build))

    async def garmin_change(operation) -> None:
        row = await selected_row(table)
        try:
            notify(await run.io_bound(operation))
        except services.CalendarError as e:
            notify(str(e), "warning")
        except Exception as e:  # network/auth trouble: Garmin is unchanged or partly changed
            notify(f"Garmin change failed: {e}", "error")
        load(row)

    async def local_change(operation) -> None:
        row = await selected_row(table)
        try:
            notify(operation())
        except services.CalendarError as e:
            notify(str(e), "warning")
        load(row)

    def unless_dialog(action):
        async def run_action() -> None:
            if not state.get("dialog"):
                await action()
        return run_action

    async def move_workout() -> None:
        item = await selected_item()
        try:
            days = services.move_targets(item)
        except services.CalendarError as e:
            notify(str(e), "warning")
            return
        if State.client is None:
            notify("Not logged in to Garmin", "warning")
            return
        index = await choose(services.move_prompt(item), [display.week_day_choice(d, state["view"].week.items) for d in days])
        if index is not None:
            await garmin_change(lambda: services.move_planned(State.client, item, days[index]))

    async def cancel_workout() -> None:
        item = await selected_item()
        try:
            prompt = services.cancel_prompt(item)
        except services.CalendarError as e:
            notify(str(e), "warning")
            return
        if State.client is None:
            notify("Not logged in to Garmin", "warning")
            return
        if await confirm(prompt, "Remove from calendar"):
            await garmin_change(lambda: services.cancel_planned(State.client, item))

    async def link() -> None:
        item = await selected_item()
        if item is not None and item.status == "done (planned)":
            try:
                prompt = services.unlink_prompt(item)
            except services.CalendarError as e:
                notify(str(e), "warning")
                return
            if await confirm(prompt, "Unlink"):
                await local_change(lambda: services.unlink(item))
            return
        try:
            candidates = services.link_candidates(state["view"].week, item)
        except services.CalendarError as e:
            notify(str(e), "warning")
            return
        index = await choose(services.link_prompt(item), [display.week_item_choice(c) for c in candidates])
        if index is not None:
            await local_change(lambda: services.link(item, candidates[index]))

    async def export() -> None:
        index = await choose(training_export.EXPORT_PROMPT, training_export.choice_labels(date.today()))
        if index is None:
            return
        try:
            path, warnings = await run_with_progress(week_title, services.export_training, State.client, training_export.CHOICES[index])
        except Exception as e:
            notify(f"Export failed: {e}", "error")
            load()
            return
        for message in warnings:
            notify(message, "warning")
        notify(f"Exported to {path}")
        ui.download(path)  # a copy in the browser's downloads too
        load()

    frame.bind_back()
    frame.bind("[", "Prev week", lambda: change(-7))
    frame.bind("]", "Next week", lambda: change(7))
    frame.bind("t", "This week", this_week)
    frame.bind("r", "Refresh from Garmin", refresh)
    frame.bind("m", "Move workout", unless_dialog(move_workout))
    frame.bind("x", "Cancel workout", unless_dialog(cancel_workout))
    async def edit_note() -> None:
        item = await selected_item()
        key = notes.item_key(item) if item else None
        if key is None:
            notify("Pick an activity or a planned workout", "warning")
            return
        state["dialog"] = True
        try:
            text = await edit_note_dialog(display.week_item_title(item), notes.get(key))
        finally:
            state["dialog"] = False
        if text is not None:
            notes.save(key, text)
            notify("Note saved — it goes into the training export" if text.strip() else "Note deleted")
            load(await selected_row(table))

    frame.bind("l", "Link/unlink plan", unless_dialog(link))
    frame.bind("n", "Note for coach", unless_dialog(edit_note))
    frame.bind("e", "Export weeks", unless_dialog(export))

    async def open_activity() -> None:
        item = await selected_item()
        if item is not None and item.activity_id:
            ui.navigate.to(f"/activity/{item.activity_id}")

    table.on("rowDoubleClicked", lambda e: open_activity(), args=ROW_EVENT_ARGS)

    def week_menu(row: int) -> list:
        items = state["view"].visible_items
        return display.week_menu(items[row] if 0 <= row < len(items) else None)

    row_context_menu(table, week_menu, {
        "open": open_activity, "move": unless_dialog(move_workout), "cancel": unless_dialog(cancel_workout),
        "link": unless_dialog(link), "note": unless_dialog(edit_note), "export": unless_dialog(export),
        "copy": lambda: copy(display.week_summary_text(state["view"]) + "\n\n" + display.tsv(
            display.WEEK_COLUMNS, [display.week_item_cells(i, date.today())[0] for i in state["view"].visible_items]), "week"),
    })
    frame.bind("y", "Copy table", lambda: copy(display.week_summary_text(state["view"]) + "\n\n" + display.tsv(
        display.WEEK_COLUMNS, [display.week_item_cells(i, date.today())[0] for i in state["view"].visible_items]), "week"))
    load()
    ui.timer(0.1, refresh, once=True)


# --- Startup -------------------------------------------------------------------------


async def _cached_login() -> None:
    with applog.timed("Garmin login from the saved session", page_log):
        State.client = await run.io_bound(garmin_client.try_cached_login)
    if State.client is None:
        page_log.info("Not logged in to Garmin: log in on the /login page")


# --- Server mode: background jobs, sign-in ------------------------------------------------

PASSWORD = os.environ.get("TA_PASSWORD", "")
page_log = logging.getLogger("ta.page")
OPEN_PATHS = ("/signin", "/health", "/favicon.ico", "/_ta/timing")  # timing: the sign-in page reports too
NIGHTLY_WINDOW_HOURS = 3  # a nightly run missed by more than this (server was off) waits a day


async def _background(what: str, job, *args) -> None:
    """Run a data-changing job off the event loop, reporting its progress to every open
    page (State.background_message) and bumping State.data_version when it's done."""
    def progress(message: str) -> None:
        State.background_message = f"{what}: {message}"

    State.background_message = f"{what}..."
    State.background_running = True
    try:
        result = await run_job(f"background {what.lower()}", job, *args, progress=progress)
        State.background_message = f"{what} done{': ' + result if isinstance(result, str) else ''}"
    except Exception as e:  # a background job must never take the server down (run_job logged it)
        State.background_message = f"{what} failed: {e}"
    finally:
        State.background_running = False
    State.data_version += 1


async def _nightly_loop(at: tuple[int, int]) -> None:
    """Once a day, at `at` (hour, minute) local time: sync + reprocess + calendar refresh."""
    while True:
        await asyncio.sleep(60)
        now = datetime.now()
        start = now.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
        due = start <= now < start + timedelta(hours=NIGHTLY_WINDOW_HOURS)
        if due and storage.load_server_state().get("last_nightly") != date.today().isoformat():
            await _background("Nightly sync and reprocess", services.nightly, State.client)


class _RequestLog(BaseHTTPMiddleware):
    """Log each page request (not NiceGUI's own assets and socket) with how long the server
    took to build and send it."""

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path.startswith("/_nicegui") or path == "/favicon.ico":
            return await call_next(request)
        start = time.perf_counter()
        response = await call_next(request)
        level = logging.DEBUG if path in ("/health", "/_ta/timing") or path == data_mirror.FILE_PATH else logging.INFO
        page_log.log(level, "%s %s -> %s in %s", request.method, path, response.status_code, applog.duration(time.perf_counter() - start))
        return response


@app.post("/_ta/timing")
async def browser_timing(request: Request) -> dict:
    """The browser's own page-load timing (web_common.BROWSER_TIMING_JS)."""
    try:
        t = await request.json()
        page_log.info("browser %s (%spx wide): first byte %s ms, page ready %s ms, loaded %s ms, %s kB",
                      str(t.get("path"))[:80].encode("unicode_escape").decode(), int(t.get("width") or 0), round(t.get("ttfb") or 0), round(t.get("dom") or 0),
                      round(t.get("load") or 0), round((t.get("bytes") or 0) / 1000))
    except Exception:  # a malformed report isn't worth an error
        pass
    return {}


class _SignInRequired(BaseHTTPMiddleware):
    """With TA_PASSWORD set, every page but the sign-in page asks for it first. (The data
    endpoints check the password themselves: another computer's app calls them.)"""

    async def dispatch(self, request, call_next):
        path = request.url.path
        if (PASSWORD and not path.startswith("/_nicegui") and not path.startswith(DATA_PREFIX) and path not in OPEN_PATHS
                and not app.storage.user.get("signed_in")):
            return RedirectResponse(f"/signin?next={quote(path)}")
        return await call_next(request)


@ui.page("/signin")
def signin_page(next: str = "/") -> None:
    target = next if next.startswith("/") and not next.startswith("//") else "/"
    if not PASSWORD or app.storage.user.get("signed_in"):
        ui.navigate.to(target)
        return
    Frame("Sign in")
    with ui.card().classes("ta-card p-6 gap-3").style("width: 380px"):
        ui.label(APP_TITLE).classes("text-lg font-semibold")
        password = ui.input("Password", password=True, password_toggle_button=True).classes("w-full")
        message = ui.label("").classes("ta-status")

        async def submit() -> None:
            if hmac.compare_digest(password.value.encode(), PASSWORD.encode()):
                app.storage.user["signed_in"] = True
                ui.navigate.to(target)
            else:
                await asyncio.sleep(1)  # slows down guessing
                message.set_text("Wrong password")

        password.on("keydown.enter", submit)
        ui.button("Sign in", on_click=submit).classes("w-full")


DATA_PREFIX = "/_ta/data/"


def _data_access(request: Request) -> Response | None:
    """None when the request may read the data (data_mirror): its Authorization header has
    the server password. Without a password set, nobody may — the data stays on this computer."""
    if not PASSWORD:
        return PlainTextResponse("Data downloads need TA_PASSWORD set on the server", status_code=403)
    given = request.headers.get("authorization", "")
    if not hmac.compare_digest(given.encode(), f"Bearer {PASSWORD}".encode()):
        return PlainTextResponse("Wrong password", status_code=401)
    return None


@app.get(data_mirror.MANIFEST_PATH)
async def data_manifest(request: Request):
    """The data's file list with checksums, for another computer's "Pull data from the server"."""
    denied = _data_access(request)
    if denied is not None:
        await asyncio.sleep(1)  # slows down guessing
        return denied
    page_log.info("Data manifest requested by %s", request.client.host if request.client else "?")
    return JSONResponse(await run.io_bound(data_mirror.manifest))


@app.get(data_mirror.FILE_PATH)
async def data_file(request: Request, path: str):
    denied = _data_access(request)
    if denied is not None:
        await asyncio.sleep(1)
        return denied
    target = data_mirror.file_path(path)
    if target is None:
        return PlainTextResponse("No such file", status_code=404)
    return FileResponse(target)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "garmin": State.client is not None}


def _storage_secret() -> str:
    """Signs the browser's session cookie: TA_SECRET, else a random one kept in the data
    folder (so sign-ins survive restarts)."""
    if os.environ.get("TA_SECRET"):
        return os.environ["TA_SECRET"]
    path = storage.DATA_DIR / ".web_secret"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return path.read_text().strip()


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve Training Analyze in the browser")
    parser.add_argument("--host", default="127.0.0.1",
                        help="address to listen on (default: this computer only; 0.0.0.0 on a server, with TA_PASSWORD set)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    parser.add_argument("--server", action="store_true",
                        help="keep up to date unattended: sync when the app is opened, and a nightly sync + reprocess")
    parser.add_argument("--nightly-at", default=os.environ.get("TA_NIGHTLY_AT", "03:00"),
                        help="time of the nightly run with --server (HH:MM, local time; or TA_NIGHTLY_AT)")
    args = parser.parse_args()
    if args.host not in ("127.0.0.1", "localhost") and not PASSWORD:
        parser.error("listening on the network needs a password: set TA_PASSWORD")
    State.server = args.server
    applog.setup("web")
    _, activities = storage.load_index()
    logging.getLogger("ta").info(
        "Training Analyze %s starting on %s:%s%s — data in %s, %d activities", os.environ.get("TA_VERSION", "(local)"),
        args.host, args.port, " (server mode)" if args.server else "", storage.BASE_DIR, len(activities))
    instrument_events()
    app.on_startup(lambda: background_tasks.create(applog.watch_event_loop()))
    app.on_startup(_cached_login)
    if args.server:
        hour, minute = (int(x) for x in args.nightly_at.split(":"))
        app.on_startup(lambda: background_tasks.create(_nightly_loop((hour, minute))))
    if PASSWORD:
        app.add_middleware(_SignInRequired)
    app.add_middleware(_RequestLog)  # added last, so it runs first and times the sign-in check too
    ui.run(host=args.host, port=args.port, title=APP_TITLE, dark=True, reload=False, show=not args.no_browser,
           favicon=Path(__file__).parent / "assets" / "icon-64.png", show_welcome_message=False,
           storage_secret=_storage_secret())


if __name__ in {"__main__", "__mp_main__"}:
    main()
