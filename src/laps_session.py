"""The laps view's state and operations, independent of any UI. The view is one list in
three sections:

- INTERVALS — the marked laps, whichever section they were marked in, in time order, each
  followed by its phase splits ("2.1", "2.2", ...). Marked laps next to each other (5, 6, 7)
  are one interval ("5–7", see intervals.py) with those laps as its phases;
- LAPS — the device's own laps, or a whole-activity split by distance/time when one is set;
- PHYSICAL — repeated course loops detected from GPS (in the background on open).

Interval marks on device laps are saved; marks on a split or on physical laps last for this
session only (neither is saved). The Textual LapsScreen, the Qt laps page and the web laps
page are all thin shells around a LapsSession, so they can't drift apart in behaviour."""

from dataclasses import dataclass
from datetime import timedelta

import climbs
import compare
import display
import fit_parser
import intervals
import metrics
import notes
import power
import services
import settings
import storage
import training_load
from models import ActivitySummary, Lap, format_split_value, parse_split_value

DEFAULT_INTERVAL_SPLIT_M = 300.0
SPLIT_HELP = "Split size: 400 (metres), 1.5km, or a time like 60s, 1m, 1m30s, 1:30"

# Where a lap comes from, and its prefix when listed among the intervals (device laps keep
# their plain number).
DEVICE, SPLIT, PHYSICAL, CLIMB = "device", "split", "physical", "climb"
INTERVAL_LABEL_PREFIX = {DEVICE: "", SPLIT: "S", PHYSICAL: "P", CLIMB: ""}  # (climbs' own labels say C1, C2...)
# Another recording of the same session (merged as a duplicate, see dedupe): its laps are
# source "device:<its activity id>", prefixed V (a virtual-ride app) or R among intervals.
OTHER_DEVICE = "device:"


def _prefix(source: str, virtual: bool = False) -> str:
    if source.startswith(OTHER_DEVICE):
        return "V" if virtual else "R"
    return INTERVAL_LABEL_PREFIX[source]


@dataclass
class Recording:
    """One device's recording of the activity, with its own laps (marks saved per file)."""
    activity_id: str
    name: str
    laps: list[Lap]
    virtual: bool = False


class LapsError(Exception):
    """Something the user should be told (bad input, nothing to act on) — not a bug."""


@dataclass
class LapRow:
    values: tuple[str, ...]
    # "header" (section title), "interval" (marked lap), "plain" (unmarked lap) or "phase"
    # (split of an interval)
    kind: str
    section: str  # "intervals", "laps", "physical" or "climbs"
    lap: Lap | None = None  # the lap (or phase split) this row shows; None on headers
    source: str | None = None  # DEVICE / SPLIT / PHYSICAL list the lap belongs to


# Metrics a track can be coloured by: record attribute -> label.
MAP_METRICS = {"speed_mps": "Speed / pace", "heart_rate": "Heart rate", "power": "Power", "altitude_m": "Elevation"}

LatLon = tuple[float, float]

# Copied with the laps table but not shown in it: cadence (steps/min on foot, rpm on a bike)
# and ground contact time.
COPY_EXTRA_COLUMNS = ("Cadence", "GCT ms", "Incline %", "Grade %", "Max grade %", "VAM m/h", "W/kg")


@dataclass
class MapLayers:
    """What a map of the current laps view shows, as plain data for any front end."""
    points: list[LatLon]
    values: list[float | None]  # the colouring metric per point (None = no data there)
    highlights: list[list[LatLon]]  # marked intervals
    selected: list[LatLon]  # the selected lap / phase
    markers: list[tuple[float, float, str]]  # (lat, lon, lap number) at each lap start


def _gps(records) -> list[LatLon]:
    return [(r.lat, r.lon) for r in records if r.lat is not None and r.lon is not None]


class LapsSession:
    def __init__(self, activity: ActivitySummary) -> None:
        self.activity = activity
        self.multisport = activity.sport == fit_parser.MULTISPORT
        self.device_laps: list[Lap] = storage.load_laps(activity.activity_id)
        self.primary_name = _recording_name(activity.activity_id)
        # The session's other recordings (e.g. a TrainingPeaks Virtual ride beside the bike
        # computer's), each shown as its own LAPS section.
        self.other_recordings = _other_recordings(activity.activity_id)
        self.split_laps: list[Lap] | None = None  # the LAPS section's split, when one is set
        self.split_name = ""
        self.physical_laps: list[Lap] | None = None
        # "pending" until detection has run, then "found", "none" or "no GPS"; "off" when
        # it doesn't run on open (settings) until p is pressed
        self.physical_status = "pending" if settings.get("auto_detect_physical_laps") else "off"
        # A TrainingPeaks Virtual ride's loops come from TPV's own laps (it laps at the
        # route's lap line) — exact, and no GPS loop detection needed.
        self.tpv = services.tpv_loops(activity)
        if self.tpv is not None:
            self.physical_laps, self.physical_status = self.tpv.laps, "found"
        # (source, lap_index) -> phase splits of that (marked) lap
        self.interval_splits: dict[tuple[str, int], list[Lap]] = {}
        self.show_intervals_only = False
        self.records: list[fit_parser.RecordPoint] | None = None
        self._power: tuple | None = None  # (power_report(),) once computed
        # The CLIMBS section, found once the records are loaded (None until then); each climb
        # lap's Climb and ClimbStats by id(lap). Not for sports without climbs (swims...).
        self.climbs_kind = climbs.kind(activity.sport)
        self.climb_laps: list[Lap] | None = None
        self.climb_info: dict[int, tuple[climbs.Climb, climbs.ClimbStats | None]] = {}
        self.utc_offset: timedelta | None = None
        # Row a front end should move its cursor to after the next rebuild (an operation
        # moved the row it acted on), or None to keep the cursor where it is.
        self.cursor_hint: int | None = None
        self._rows: list[LapRow] = []
        self._joined: dict[int, list[Lap]] = {}  # id(joined interval's lap) -> its laps (last rows())

    # --- what to display ---------------------------------------------------------

    @property
    def columns(self) -> tuple[str, ...]:
        return display.lap_columns(self.multisport)

    @property
    def right_aligned_columns(self) -> set[int]:
        return display.lap_right_aligned_columns(self.multisport)

    @property
    def current_laps(self) -> list[Lap]:
        """The LAPS section: the split when one is set, else the device's laps."""
        return self.split_laps if self.split_laps is not None else self.device_laps

    def _sources(self) -> list[tuple[str, list[Lap]]]:
        sources = [(DEVICE, self.device_laps)]
        sources += [(OTHER_DEVICE + r.activity_id, r.laps) for r in self.other_recordings]
        if self.split_laps is not None:
            sources.append((SPLIT, self.split_laps))
        if self.physical_laps:
            sources.append((PHYSICAL, self.physical_laps))
        if self.climb_laps:
            sources.append((CLIMB, self.climb_laps))
        return sources

    def _marked(self) -> list[tuple[str, Lap]]:
        marked = [(source, lap) for source, laps in self._sources() for lap in laps if lap.is_interval]
        return sorted(marked, key=lambda m: m[1].start_time_local)

    def found_intervals(self) -> list[intervals.Interval]:
        """The marked laps as intervals: adjacent marked laps joined (intervals.group)."""
        return intervals.group(self._marked())

    def marked_laps(self) -> list[Lap]:
        """One lap per interval — adjacent marked laps combined into one."""
        return [interval.lap for interval in self.found_intervals()]

    def summary_text(self) -> str:
        device_laps = storage.load_laps(self.activity.activity_id) if self.multisport else []
        note = self.note()
        return display.activity_summary_text(self.activity, device_laps) + (f"\nNote: {note}" if note else "")

    def note(self) -> str:
        """The athlete's note on this session (notes.py) — "" when none."""
        return notes.get(notes.activity_key(self.activity.activity_id))

    def save_note(self, text: str) -> str:
        notes.save(notes.activity_key(self.activity.activity_id), text)
        return "Note saved — it goes into the training export" if text.strip() else "Note deleted"

    def interval_summary(self) -> str:
        return display.interval_summary_text(self.marked_laps(), self.activity.sport)

    def _header(self, section: str, title: str, note: str) -> LapRow:
        values = (title, note) + ("",) * (len(self.columns) - 2)
        return LapRow(values, "header", section)

    def _lap_rows(self, section: str, laps: list[tuple[str, Lap]], label) -> list[LapRow]:
        """A section's lap rows; the Total column runs from the section's start."""
        rows = []
        total = 0.0
        for source, lap in laps:
            total += lap.duration_s
            rows.append(LapRow(
                display.lap_row(lap, label(source, lap), self.activity.sport, self.multisport, lap.is_interval, total),
                "interval" if lap.is_interval else "plain", section, lap, source,
            ))
        return rows

    def _interval_rows(self, found: list[intervals.Interval], label) -> list[LapRow]:
        """The INTERVALS section: each interval, then its phases — its phase split when one
        is set (v), else, for joined laps, the laps themselves."""
        rows = []
        total = 0.0
        for interval in found:
            lap, source = interval.lap, interval.source
            start_total = total
            total += lap.duration_s
            rows.append(LapRow(
                display.lap_row(lap, label(source, lap), self.activity.sport, self.multisport, True, total),
                "interval", "intervals", lap, source,
            ))
            phases = self.interval_splits.get((source, lap.lap_index)) or (interval.phases if interval.joined else [])
            for number, phase in enumerate(phases, start=1):
                start_total += phase.duration_s
                rows.append(LapRow(
                    display.lap_row(phase, f"  {label(source, lap)}.{number}", self.activity.sport, self.multisport, True, start_total),
                    "phase", "intervals", phase, source,
                ))
        self._joined = {id(i.lap): i.phases for i in found if i.joined}
        return rows

    def rows(self) -> list[LapRow]:
        """The displayed rows: a header, then the laps, of each section. With the
        interval-only filter on, only the INTERVALS section is shown."""
        found = self.found_intervals()
        joined = sum(len(i.phases) for i in found if i.joined)
        note = (f"{len(found)} interval{'s' if len(found) != 1 else ''}" + (f" ({joined} adjacent laps joined)" if joined else "")
                if found else "none — m marks a lap; adjacent marked laps make one interval")
        rows = [self._header("intervals", "INTERVALS", note)]
        virtual = {OTHER_DEVICE + r.activity_id for r in self.other_recordings if r.virtual}
        rows += self._interval_rows(found, lambda source, lap: _interval_label(source, lap, source in virtual))
        if not self.show_intervals_only:
            source = SPLIT if self.split_laps is not None else DEVICE
            rows.append(self._header("laps", "LAPS", self.split_name or self.primary_name))
            rows += self._lap_rows("laps", [(source, lap) for lap in self.current_laps], _plain_label)
            for recording in self.other_recordings:
                section = f"laps:{recording.activity_id}"
                rows.append(self._header(section, "LAPS", recording.name))
                rows += self._lap_rows(section, [(OTHER_DEVICE + recording.activity_id, lap) for lap in recording.laps], _plain_label)
            note = {
                "pending": "detecting...", "none": "none found", "no GPS": "no GPS track", "off": "p finds them",
                "found": self._physical_note(),
            }[self.physical_status]
            rows.append(self._header("physical", "PHYSICAL", note))
            rows += self._lap_rows("physical", [(PHYSICAL, lap) for lap in self.physical_laps or []], _plain_label)
            if self.climbs_kind is not None:
                rows.append(self._header("climbs", "CLIMBS", self._climbs_note()))
                rows += self._lap_rows("climbs", [(CLIMB, lap) for lap in self.climb_laps or []], _plain_label)
        self._rows = rows
        return rows

    def _climbs_note(self) -> str:
        if self.climb_laps is None:
            return "finding..." if self.records is None else "no elevation data"
        found = [climb for climb, _ in self.climb_info.values()]
        vams = [stats.vam_m_h for _, stats in self.climb_info.values() if stats and stats.vam_m_h]
        return climbs.summary(sorted(found, key=lambda c: c.number)) + (f" · best VAM {max(vams):.0f} m/h" if vams else "")

    def _find_climbs(self) -> None:
        """Fill the CLIMBS section from the loaded records (cheap: one pass over them)."""
        records = self.records or []
        found = climbs.find(records, self.activity.sport)
        foot = self.climbs_kind == "foot"
        weight = climbs.weight_on(self.activity.start_time_local[:10]) if found else None
        self.climb_laps, self.climb_info = [], {}
        for climb in found:
            part = climbs.stretch(records, climb)
            if len(part) < 2:
                continue
            lap = fit_parser.records_to_lap(part, climb.number, self.utc_offset)
            lap.label = f"{climb.label} {climb.grade * 100:.0f}%"
            self.climb_laps.append(lap)
            self.climb_info[id(lap)] = (climb, climbs.climb_stats(climb, records, weight, foot))
        if not any(r.altitude_m is not None for r in records):
            self.climb_laps = None if records else []

    def _physical_note(self) -> str:
        laps = self.physical_laps or []
        loops = sum(1 for lap in laps if (lap.label or "").isdigit())
        extras = "/".join(lap.label for lap in laps if lap.label in (fit_parser.LEAD_IN_LABEL, fit_parser.WAY_BACK_LABEL))
        note = f"{loops} loop{'s' if loops != 1 else ''}" + (f" + {extras}" if extras else "")
        if self.tpv is not None and laps is self.tpv.laps:
            note = f"{self.tpv.route or 'TPV route'} · {note} (TPV laps)"
        return note

    def copy_tsv(self) -> str:
        """The table as shown (last rows() call) for "copy table", plus columns kept off the
        screen for room: each row's cadence and, on foot, ground contact time — over its
        moving time, from the records. Without records the columns stay empty."""
        try:
            records = self.ensure_records()
        except LapsError:
            records = []
        rows = []
        for row in self._rows:
            extra = ("", "", "")
            if row.lap is not None and records:
                sport = row.lap.sport or self.activity.sport
                stretch = fit_parser.lap_record_slice(records, row.lap, self.utc_offset)
                if len(stretch) > 1:
                    stats = metrics.segment_stats(stretch, foot=sport in fit_parser.FOOT_SPORTS)
                    extra = tuple(f"{stats[key]:.0f}" if stats.get(key) else "" for key in ("cadence", "ground_contact_ms"))
                    extra += (f"{stats['incline_pct']:.1f}" if stats.get("incline_pct") is not None else "",)
            climb, stats = self.climb_info.get(id(row.lap), (None, None)) if row.lap is not None else (None, None)
            extra += _climb_cells(climb, stats)
            rows.append((*row.values, *extra))
        return display.tsv((*self.columns, *COPY_EXTRA_COLUMNS), rows)

    def row(self, row_index: int) -> LapRow | None:
        """A displayed row (as of the last rows() call); None when out of range."""
        return self._rows[row_index] if 0 <= row_index < len(self._rows) else None

    def row_lap(self, row_index: int) -> Lap | None:
        """The lap (or phase split) shown in a displayed row; None for section headers."""
        return self._rows[row_index].lap if 0 <= row_index < len(self._rows) else None

    def take_cursor_hint(self) -> int | None:
        hint, self.cursor_hint = self.cursor_hint, None
        return hint

    # --- operations --------------------------------------------------------------

    def ensure_records(self) -> list[fit_parser.RecordPoint]:
        if self.records is None:
            path = storage.fit_path(self.activity.activity_id)
            if not path.exists():
                raise LapsError("FIT file not found for this activity")
            self.records = fit_parser.load_records(self.activity.activity_id)
            self.utc_offset = fit_parser.load_utc_offset(self.activity.activity_id, self.activity.start_time_local)
            if self.climbs_kind is not None:
                self._find_climbs()
        if not self.records:
            raise LapsError("No record data in this FIT file")
        return self.records

    @staticmethod
    def parse_split(text: str, default: tuple[str, float] | None = None) -> tuple[str, float]:
        text = text.strip()
        if not text and default is not None:
            return default
        try:
            return parse_split_value(text)
        except ValueError:
            raise LapsError(SPLIT_HELP) from None

    def _split_records(self, records: list[fit_parser.RecordPoint], mode: str, value: float) -> list[Lap]:
        if mode == "distance":
            return fit_parser.split_by_distance(records, value, self.utc_offset)
        return fit_parser.split_by_time(records, value, self.utc_offset)

    def _drop_phases(self, source: str) -> None:
        self.interval_splits = {k: v for k, v in self.interval_splits.items() if k[0] != source}

    def split(self, text: str) -> None:
        """Show the whole activity split by the distance/time in `text` in the LAPS section."""
        parsed = self.parse_split(text)
        self.split_laps = self._split_records(self.ensure_records(), *parsed)
        self.split_name = f"split {format_split_value(*parsed)}"
        self._drop_phases(SPLIT)

    def reset(self) -> None:
        """Back to the device's laps in the LAPS section."""
        self.split_laps = None
        self.split_name = ""
        self._drop_phases(SPLIT)

    def toggle_interval(self, row_index: int) -> None:
        if not 0 <= row_index < len(self._rows):
            return
        row = self._rows[row_index]
        if row.kind == "header":
            return
        if row.kind == "phase" and not row.lap.is_interval:
            raise LapsError("Mark the parent lap, not a phase split")
        lap = row.lap
        members = self._joined.get(id(lap))
        if members is not None:  # a joined interval: unmark all its laps
            for member in members:
                member.is_interval = False
        else:  # a lap (or one lap of a joined interval, shown as its phase)
            lap.is_interval = not lap.is_interval
        # Joining or splitting intervals renumbers them: their phase splits no longer fit.
        self._drop_phases(row.source)
        if row.source == DEVICE:
            storage.save_laps(self.activity.activity_id, self.device_laps)
        elif row.source.startswith(OTHER_DEVICE):
            recording = next(r for r in self.other_recordings if OTHER_DEVICE + r.activity_id == row.source)
            storage.save_laps(recording.activity_id, recording.laps)
        # Marking adds a row to (unmarking removes one from) the INTERVALS section above, so
        # follow the lap; a lap unmarked in the INTERVALS section just leaves it.
        if row.section != "intervals":
            new_rows = self.rows()
            self.cursor_hint = next(
                (i for i, r in enumerate(new_rows) if r.section == row.section and r.lap is lap), row_index,
            )

    def split_intervals(self, text: str) -> str:
        """Split every marked lap into phases (default 300 m); returns a status message."""
        found = self.found_intervals()
        if not found:
            raise LapsError("Mark at least one interval (m) before splitting it into phases")
        parsed = self.parse_split(text, default=("distance", DEFAULT_INTERVAL_SPLIT_M))
        records = self.ensure_records()
        self.interval_splits = {}
        for source, lap in ((i.source, i.lap) for i in found):
            lap_records = fit_parser.lap_record_slice(records, lap, self.utc_offset)
            if lap_records:
                phases = self._split_records(lap_records, *parsed)
                for phase in phases:
                    phase.sport = lap.sport
                self.interval_splits[(source, lap.lap_index)] = phases
        return f"Split {len(self.interval_splits)} interval(s) into {format_split_value(*parsed)} phases"

    def toggle_filter(self) -> str:
        """Toggle interval-only; returns a warning when there's nothing to show."""
        self.show_intervals_only = not self.show_intervals_only
        self.cursor_hint = 0
        if self.show_intervals_only and not self.marked_laps():
            return "No intervals marked yet (press m on a lap to mark it)"
        return ""

    def physical_laps_radius(self, text: str) -> float:
        """Validate the loop radius for detect_physical_laps (an optional distance in the
        split input — the escape hatch when GPS drift hides real loops at the default)."""
        self.ensure_records()
        mode, radius = self.parse_split(text, default=("distance", fit_parser.DEFAULT_CLOSE_RADIUS_M))
        if mode != "distance":
            raise LapsError("Loop radius must be a distance in metres, e.g. 100")
        return radius

    def detect_physical_laps(self, radius: float = fit_parser.DEFAULT_CLOSE_RADIUS_M) -> list[Lap] | None:
        """Slow (scores every candidate loop anchor) — call it off the UI thread, then
        apply_physical_laps() on it. The laps view runs it once on open at the default
        radius; p re-runs it with the radius typed in the split input."""
        records = self.ensure_records()
        if not any(r.lat is not None for r in records):
            return None
        return fit_parser.detect_physical_laps(records, self.utc_offset, close_radius_m=radius)

    def apply_physical_laps(self, laps: list[Lap] | None, explicit: bool = True) -> str:
        """Show detected loops in the PHYSICAL section. `explicit` (the user asked, with p)
        reports the outcome; the automatic run on open stays quiet."""
        has_gps = self.records is not None and any(r.lat is not None for r in self.records)
        self.physical_laps = laps or None
        self.physical_status = "found" if laps else "none" if has_gps else "no GPS"
        self._drop_phases(PHYSICAL)
        if not explicit:
            return ""
        if not laps:
            raise LapsError("No repeated course laps detected" if has_gps else "No GPS track to find loops in")
        return f"Found {len(laps)} physical laps"

    @property
    def auto_detect(self) -> bool:
        """Whether front ends should run detection when the activity opens."""
        return self.physical_status == "pending"

    def physical_laps_failed(self) -> None:
        """Automatic detection couldn't run (no FIT file or no records)."""
        self.physical_status = "no GPS"
        if self.climb_laps is None:
            self.climb_laps = []

    def histogram_phases(self) -> list[Lap]:
        """Interval phase-splits when present (the finer view), else the marked laps (each
        lap of a joined interval on its own), else the LAPS section."""
        phases = (
            [p for phases in self.interval_splits.values() for p in phases]
            or [lap for _, lap in self._marked()]
            or list(self.current_laps)
        )
        if not phases:
            raise LapsError("No laps to show a histogram for")
        return phases

    def lap_coords(self, lap: Lap | None) -> list[LatLon]:
        """GPS points of one lap (or phase split); records must be loaded."""
        if lap is None or self.records is None:
            return []
        return _gps(fit_parser.lap_record_slice(self.records, lap, self.utc_offset))

    def map_layers(self, metric: str = "speed_mps", selected_lap: Lap | None = None) -> MapLayers | None:
        """Map data for the current view (loads records — slow the first time for a long
        activity, so call it off the UI thread). None when the activity has no GPS track.
        Lap-start markers are those of the LAPS section."""
        records = [r for r in self.ensure_records() if r.lat is not None and r.lon is not None]
        if len(records) < 2:
            return None
        values = [getattr(r, metric) for r in records]
        if metric == "speed_mps" and all(v is None for v in values):
            values = _speed_from_distance(records)
        markers = []
        for lap in self.current_laps:
            coords = self.lap_coords(lap)
            if coords:
                markers.append((*coords[0], str(lap.lap_index)))
        return MapLayers(
            points=_gps(records),
            values=values,
            highlights=[c for c in (self.lap_coords(lap) for lap in self.marked_laps()) if len(c) > 1],
            selected=self.lap_coords(selected_lap),
            markers=markers,
        )

    def advanced_metrics(self) -> metrics.ActivityMetrics:
        """Efficiency factor and aerobic decoupling; records must be loaded."""
        _, stats = storage.load_activity_stats()
        return metrics.activity_metrics(self.activity, stats.get(self.activity.activity_id), self.records or [])

    def pause_stat(self) -> display.Stat | None:
        """Moving time and where the pauses were; records must be loaded."""
        records = self.records or []
        if len(records) < 2:
            return None
        elapsed = (records[-1].timestamp_utc - records[0].timestamp_utc).total_seconds()
        return display.pause_stat(fit_parser.pauses(records), elapsed, self.utc_offset or timedelta())

    def incline_stat(self) -> display.Stat | None:
        """A treadmill run's incline tile; records must be loaded."""
        return display.incline_stat(self.records or [])

    def power_report(self) -> "power.PowerReport | None":
        """The ride's power metrics and, with both sources, the power meter against the
        trainer (lap by lap over the device laps); records must be loaded. None without power,
        and for anything but a ride: running power isn't comparable with the cycling FTP."""
        if training_load.sport_family(self.activity.sport) != "cycling":
            return None
        if self._power is None:
            records = self.records or []
            laps = power.lap_slices(storage.load_laps(self.activity.activity_id), records, self.utc_offset or timedelta())
            self._power = (power.report(records, self.activity.start_time_local[:10], laps),)
        return self._power[0]

    def power_charts(self) -> "list[compare.Chart]":
        """The ride's power sources over the ride and their gap to the power meter
        (compare.power_source_charts); [] with one source. Records must be loaded."""
        return compare.power_source_charts(self.records or [], self.power_report())

    def power_stats(self) -> list[display.Stat]:
        """The headline power tiles (display.power_stats); records must be loaded."""
        return display.power_stats(self.power_report())

    def compare_inputs(self) -> tuple[list[Lap], list[fit_parser.RecordPoint], timedelta]:
        marked = self.marked_laps()
        if len(marked) < 2:
            raise LapsError("Mark at least 2 intervals to compare")
        return marked, self.ensure_records(), self.utc_offset


def _climb_cells(climb: "climbs.Climb | None", stats: "climbs.ClimbStats | None") -> tuple[str, ...]:
    """A climb's grade, steepest grade, VAM and W/kg for "copy table" (empty for other rows)."""
    if climb is None:
        return ("", "", "", "")
    vam = f"{stats.vam_m_h:.0f}" if stats and stats.vam_m_h else ""
    wkg = f"{stats.w_per_kg:.2f}" if stats and stats.w_per_kg else ""
    return (f"{climb.grade * 100:.1f}", f"{climb.max_grade * 100:.1f}", vam, wkg)


def _plain_label(source: str, lap: Lap) -> str:
    return lap.label or str(lap.lap_index)


def _recording_name(activity_id: str) -> str:
    path = storage.fit_path(activity_id)
    try:
        return fit_parser.recording_name(path.read_bytes()) if path.exists() else "device"
    except Exception:  # an unreadable file just goes unnamed
        return "device"


def _other_recordings(activity_id: str) -> list[Recording]:
    """The activity's merged-in duplicate recordings that have laps of their own."""
    out = []
    for secondary_id, primary_id in storage.load_merge_ledger().items():
        laps = storage.load_laps(secondary_id) if primary_id == activity_id else []
        if laps:
            name = _recording_name(secondary_id)
            out.append(Recording(secondary_id, name, laps, virtual="virtual" in name.lower()))
    return out


def _interval_label(source: str, lap: Lap, virtual: bool = False) -> str:
    """A marked lap's label among the intervals: its source's prefix, then its own label
    ("P3", "S2", "V2" for a virtual-ride app's lap; "P:in" for a physical lap's lead-in)."""
    label = _plain_label(source, lap)
    prefix = _prefix(source, virtual)
    return f"{prefix}:{label}" if prefix and not label.isdigit() else f"{prefix}{label}"


def _speed_from_distance(records) -> list[float | None]:
    """Speed from cumulative distance, for devices that record no speed channel."""
    values: list[float | None] = [None]
    for a, b in zip(records, records[1:]):
        seconds = (b.timestamp_utc - a.timestamp_utc).total_seconds()
        if seconds > 0 and a.distance_m is not None and b.distance_m is not None:
            values.append((b.distance_m - a.distance_m) / seconds)
        else:
            values.append(None)
    return values
