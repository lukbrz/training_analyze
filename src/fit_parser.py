import math
from array import array
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta

import fitparse
import fitparse.base
import fitparse.records

import pool_swim
import storage
from models import POWER_FIELDS, ActivitySummary, Lap, RecordPoint, sport_name


def _tolerate_empty_fields() -> None:
    """Let fitparse read FIT files that define a field 0 bytes long (some TrainingPeaks
    Virtual recordings do, in every record): fitparse turns that into a zero-length struct
    format and gives up on the whole file. Such a field now reads as empty (None)."""
    decoder = fitparse.base.FitFileDecoder
    if getattr(decoder, "_ta_empty_fields", False):
        return
    parse_definition, read_struct = decoder._parse_definition_message, decoder._read_struct

    def _parse_definition_message(self, header):
        definition = parse_definition(self, header)
        for field_def in definition.field_defs + definition.dev_field_defs:
            if field_def.size == 0:
                field_def.base_type = fitparse.records.BASE_TYPE_BYTE  # read as an empty byte tuple
        return definition

    def _read_struct(self, fmt, endian="<", data=None, always_tuple=False):
        if data is None and always_tuple and fmt.startswith("0"):
            return ()
        return read_struct(self, fmt, endian=endian, data=data, always_tuple=always_tuple)

    decoder._parse_definition_message = _parse_definition_message
    decoder._read_struct = _read_struct
    decoder._ta_empty_fields = True


_tolerate_empty_fields()

INTERVAL_INTENSITIES = {"interval", "active"}
SEMICIRCLE_TO_DEGREES = 180 / 2**31


def _resolve_speed(msg, distance_m: float | None, duration_s: float | None) -> float | None:
    speed = msg.get_value("avg_speed")
    if speed is not None:
        return speed
    speed = msg.get_value("enhanced_avg_speed")
    if speed is not None:
        return speed
    if distance_m and duration_s:
        return distance_m / duration_s
    return None


def _utc_offset(utc_start: datetime | None, local_start: datetime) -> timedelta:
    if utc_start is None:
        return timedelta(0)
    return local_start - utc_start.replace(tzinfo=None)


def parse(
    fit_bytes: bytes, activity_id: str, name: str, start_time_local: str
) -> tuple[ActivitySummary, list[Lap]]:
    """Parse a downloaded FIT file into an activity summary and its laps.

    `start_time_local` is the activity's local start time as reported by
    Garmin Connect's activity list (already timezone-correct); it's used
    both as the summary's start time and to translate the FIT file's UTC
    lap timestamps into local time via a fixed offset.
    """
    fitfile = fitparse.FitFile(fit_bytes)
    sessions = list(fitfile.get_messages("session"))
    if not sessions:
        raise ValueError(f"FIT file for activity {activity_id} has no session message")
    session = sessions[0]
    session_sport = sport_name(session.get_value("sport")) or "other"

    local_start = datetime.fromisoformat(start_time_local)
    offset = _utc_offset(session.get_value("start_time"), local_start)
    samples = _Samples(fitfile)

    if len(sessions) > 1:
        summary = _multisport_summary(sessions, activity_id, name, start_time_local)
    else:
        duration_s = session.get_value("total_elapsed_time") or 0.0
        distance_m = session.get_value("total_distance") or 0.0
        summary = ActivitySummary(
            activity_id=activity_id,
            name=name,
            sport=session_sport,
            start_time_local=start_time_local,
            duration_s=duration_s,
            distance_m=distance_m,
            avg_speed_mps=_resolve_speed(session, distance_m, duration_s),
            avg_hr=session.get_value("avg_heart_rate"),
            avg_power=session.get_value("avg_power"),
            total_ascent_m=field_value(session, "total_ascent"),
            virtual=session.get_value("sub_sport") == "virtual_activity",
        )
        if summary.avg_hr is None or summary.avg_power is None:
            summary.avg_hr, summary.avg_power = _averages(samples.all(), summary.avg_hr, summary.avg_power)

    raw_laps = []
    for lap_msg in fitfile.get_messages("lap"):
        lap_utc_start = lap_msg.get_value("start_time")
        lap_local_start = (
            (lap_utc_start.replace(tzinfo=None) + offset).isoformat() if lap_utc_start else ""
        )
        lap_duration_s = lap_msg.get_value("total_elapsed_time") or 0.0
        lap_distance_m = lap_msg.get_value("total_distance") or 0.0
        raw_laps.append(
            {
                "utc_start": lap_utc_start,
                "start_time_local": lap_local_start,
                "duration_s": lap_duration_s,
                "distance_m": lap_distance_m,
                "avg_speed_mps": _resolve_speed(lap_msg, lap_distance_m, lap_duration_s),
                "avg_hr": lap_msg.get_value("avg_heart_rate"),
                "avg_power": lap_msg.get_value("avg_power"),
                "total_ascent_m": field_value(lap_msg, "total_ascent"),
                "total_descent_m": field_value(lap_msg, "total_descent"),
                "intensity": lap_msg.get_value("intensity"),
                "sport": sport_name(lap_msg.get_value("sport")) or session_sport,
            }
        )

    _fill_lap_averages(raw_laps, samples)
    if session.get_value("sub_sport") == "treadmill":
        # An incline sensor's own lap ascent (NPE Runn) can be off — lap totals adding up to
        # twice the session's — so each lap climbs what its stretch did at the incline.
        for raw in raw_laps:
            climbed = samples.treadmill_climb(raw["utc_start"], raw["duration_s"]) if raw["utc_start"] else None
            if climbed is not None:
                raw["total_ascent_m"], raw["total_descent_m"] = climbed, 0.0
    raw_laps = _merge_autolap_splits(raw_laps)
    if session.get_value("sub_sport") == "lap_swimming" and len(sessions) == 1:
        raw_laps = _split_pool_laps(raw_laps, fitfile, session.get_value("pool_length"), samples, offset)
    # With no structured workout the watch stamps every lap 'active' (plain runs, races,
    # multisport legs) — that says nothing about which laps were efforts, so only trust the
    # intensity as an interval marker when it actually varies across the activity.
    structured = len({raw["intensity"] for raw in raw_laps}) > 1

    laps = [
        Lap(
            lap_index=lap_index,
            start_time_local=raw["start_time_local"],
            duration_s=raw["duration_s"],
            distance_m=raw["distance_m"],
            avg_speed_mps=raw["avg_speed_mps"],
            avg_hr=raw["avg_hr"],
            avg_power=raw["avg_power"],
            total_ascent_m=raw["total_ascent_m"],
            total_descent_m=raw["total_descent_m"],
            is_interval=structured and raw["intensity"] in INTERVAL_INTENSITIES,
            sport=raw["sport"],
            label=raw.get("label"),
        )
        for lap_index, raw in enumerate(raw_laps, start=1)
    ]

    return summary, laps


class _Samples:
    """The records' (heart rate, power), read once on first use — only files whose session
    or laps lack the averages need them."""

    def __init__(self, fitfile):
        self.fitfile = fitfile
        self._times: list[datetime] | None = None
        self._values: list[tuple] = []
        self._climb: list[tuple] = []  # (distance, incline %, altitude) per record

    def _load(self) -> None:
        if self._times is not None:
            return
        rows = []
        for record in self.fitfile.get_messages("record"):
            timestamp = record.get_value("timestamp")
            if timestamp is not None:
                altitude = record.get_value("enhanced_altitude")
                rows.append((timestamp.replace(tzinfo=None), record.get_value("heart_rate"), record.get_value("power"),
                             record.get_value("distance"), _incline(record), altitude if altitude is not None else record.get_value("altitude")))
        rows.sort(key=lambda row: row[0])
        self._times = [row[0] for row in rows]
        self._values = [row[1:3] for row in rows]
        self._climb = [row[3:] for row in rows]

    def treadmill_climb(self, utc_start: datetime, duration_s: float) -> float | None:
        """Metres climbed at the treadmill's incline (incline x distance, as
        _treadmill_elevation) from `utc_start` for `duration_s` seconds; None when the
        recording has no incline readings, or an altitude of its own."""
        self._load()
        if not any(c[1] is not None for c in self._climb) or any(c[2] is not None for c in self._climb):
            return None
        start = utc_start.replace(tzinfo=None)
        lo = bisect_left(self._times, start)
        hi = bisect_left(self._times, start + timedelta(seconds=duration_s))
        incline = next((c[1] for c in reversed(self._climb[:lo + 1]) if c[1] is not None), 0.0)
        last = next((c[0] for c in reversed(self._climb[:lo]) if c[0] is not None), None)
        climbed = 0.0
        for distance, reading, _ in self._climb[lo:hi]:
            if reading is not None:
                incline = reading
            if distance is not None:
                if last is not None and distance > last:
                    climbed += (distance - last) * incline / 100
                last = distance
        return climbed

    def all(self) -> list[tuple]:
        self._load()
        return self._values

    def between(self, utc_start: datetime, duration_s: float) -> list[tuple]:
        """The samples from `utc_start` for `duration_s` seconds."""
        self._load()
        start = utc_start.replace(tzinfo=None)
        return self._values[bisect_left(self._times, start):bisect_left(self._times, start + timedelta(seconds=duration_s))]


def _fill_lap_averages(raw_laps: list[dict], samples: "_Samples") -> None:
    """Average HR / power per lap from the records when no lap has them — TrainingPeaks
    Virtual writes laps without; a watch leaving one lap blank (a pool rest, a multisport
    leg without a power meter) means there is nothing to average there."""
    missing = [key for key in ("avg_hr", "avg_power") if all(raw[key] is None for raw in raw_laps)]
    if not missing:
        return
    for raw in raw_laps:
        if raw["utc_start"]:
            averages = dict(zip(("avg_hr", "avg_power"), _averages(samples.between(raw["utc_start"], raw["duration_s"]), None, None)))
            for key in missing:
                raw[key] = averages[key]


def _averages(samples: list[tuple], avg_hr, avg_power) -> tuple:
    """Fill a missing average HR / power from the records' samples (TrainingPeaks Virtual's
    session and lap messages carry neither): HR over the samples that have it, power
    including zeros (coasting is part of the average)."""
    if avg_hr is None:
        hr = [heart_rate for heart_rate, _ in samples if heart_rate]
        avg_hr = round(sum(hr) / len(hr)) if hr else None
    if avg_power is None:
        power = [watts for _, watts in samples if watts is not None]
        avg_power = round(sum(power) / len(power)) if any(power) else None  # all zero: no power meter
    return avg_hr, avg_power


MULTISPORT = "multisport"


def _multisport_summary(sessions: list, activity_id: str, name: str, start_time_local: str) -> ActivitySummary:
    """One summary for a multi-session FIT file (triathlon etc.: swim, T1, bike, T2, run each
    recorded as its own session). Duration/distance/ascent are summed and HR is
    time-weighted; average speed and power are left empty since a single figure mixing swim,
    bike and run means nothing — the per-leg values live on the laps (see Lap.sport)."""
    duration_s = sum(s.get_value("total_elapsed_time") or 0.0 for s in sessions)
    distance_m = sum(s.get_value("total_distance") or 0.0 for s in sessions)
    hr_weighted = [
        (s.get_value("avg_heart_rate"), s.get_value("total_elapsed_time") or 0.0)
        for s in sessions
        if s.get_value("avg_heart_rate") is not None
    ]
    hr_time = sum(t for _, t in hr_weighted)
    ascents = [field_value(s, "total_ascent") for s in sessions if field_value(s, "total_ascent") is not None]
    return ActivitySummary(
        activity_id=activity_id,
        name=name,
        sport=MULTISPORT,
        start_time_local=start_time_local,
        duration_s=duration_s,
        distance_m=distance_m,
        avg_hr=round(sum(hr * t for hr, t in hr_weighted) / hr_time) if hr_time else None,
        total_ascent_m=sum(ascents) if ascents else None,
    )


def _weighted_avg(
    a_value: float | None, a_weight: float, b_value: float | None, b_weight: float
) -> float | None:
    if a_value is None:
        return b_value
    if b_value is None:
        return a_value
    total_weight = a_weight + b_weight
    if not total_weight:
        return (a_value + b_value) / 2
    return (a_value * a_weight + b_value * b_weight) / total_weight


def _round_optional(value: float | None) -> int | None:
    return None if value is None else round(value)


def _sum_optional(a: float | None, b: float | None) -> float | None:
    if a is None and b is None:
        return None
    return (a or 0.0) + (b or 0.0)


def _merge_autolap_splits(raw_laps: list[dict]) -> list[dict]:
    """Merges consecutive raw device laps that share the same intensity — but only for
    activities where intensity actually varies (a structured workout was followed), never for
    a plain run/ride where every lap is uniformly 'active' (or uniformly anything else): there,
    each lap boundary is a deliberate Auto Lap-by-distance split the user wants to keep (e.g.
    per-km splits on a marathon), and merging them would collapse the whole activity into one
    lap.

    Garmin's distance-based Auto Lap (most commonly "every 1 km", a very common device default)
    fires purely on elapsed distance, independent of a workout's own structure — so within a
    structured workout it can trigger mid-effort and chop what the device itself still
    considers one continuous phase (e.g. a planned 1800m rep) into multiple separate lap
    entries with no change in intensity between them, unlike a genuinely distinct phase change
    (warmup -> active, active -> rest, ...), which always does show up as an intensity change
    in this device's lap stream. That gives a reliable signal — merge consecutive same-intensity
    laps — without needing to guess the device's exact Auto Lap distance setting (1km, 1 mile,
    ... it varies by user/device configuration). Verified against real recorded activities:
    every legitimate distinct rep in a structured workout is separated by an intensity change;
    only Auto Lap-interrupted phases ever show two consecutive laps of the identical intensity.
    """
    if len({raw["intensity"] for raw in raw_laps}) <= 1:
        return raw_laps

    merged: list[dict] = []
    for raw in raw_laps:
        if merged and merged[-1]["intensity"] == raw["intensity"] and merged[-1]["sport"] == raw["sport"]:
            prev = merged[-1]
            duration_s = prev["duration_s"] + raw["duration_s"]
            distance_m = prev["distance_m"] + raw["distance_m"]
            merged[-1] = {
                "utc_start": prev["utc_start"],
                "start_time_local": prev["start_time_local"],
                "duration_s": duration_s,
                "distance_m": distance_m,
                "avg_speed_mps": distance_m / duration_s if duration_s else None,
                "avg_hr": _round_optional(
                    _weighted_avg(prev["avg_hr"], prev["duration_s"], raw["avg_hr"], raw["duration_s"])
                ),
                "avg_power": _weighted_avg(
                    prev["avg_power"], prev["duration_s"], raw["avg_power"], raw["duration_s"]
                ),
                "total_ascent_m": _sum_optional(prev["total_ascent_m"], raw["total_ascent_m"]),
                "total_descent_m": _sum_optional(prev["total_descent_m"], raw["total_descent_m"]),
                "intensity": raw["intensity"],
                "sport": raw["sport"],
            }
        else:
            merged.append(dict(raw))
    return merged


def _split_pool_laps(raw_laps: list[dict], fitfile, pool_length_m: float | None, samples: "_Samples", offset: timedelta) -> list[dict]:
    """A pool swim's laps with the reps and rests inside each one as laps of their own (see
    pool_swim): a 600m lap that was 12×50m becomes 50m, rest, 50m, ... When any lap splits,
    every lap is labelled with its device lap number — "5" — and the pieces of a split one
    "5.1", "5.2", ... with "rest" between them, so they still match Garmin Connect's laps."""
    if not pool_length_m:
        return raw_laps
    lengths = [
        pool_swim.Length(m.get_value("start_time").replace(tzinfo=None), m.get_value("total_elapsed_time") or 0.0, m.get_value("length_type") != "idle")
        for m in fitfile.get_messages("length")
        if m.get_value("start_time") is not None
    ]
    out, split_any = [], False
    for number, raw in enumerate(raw_laps, start=1):
        start = raw["utc_start"].replace(tzinfo=None) if raw["utc_start"] else None
        pieces = None
        if start is not None and raw["distance_m"]:
            end = start + timedelta(seconds=raw["duration_s"])
            own = [length for length in lengths if start - POOL_LENGTH_SLACK <= length.start < end - POOL_LENGTH_SLACK]
            pieces = pool_swim.split_lap(start, raw["duration_s"], own, pool_length_m)
        if not pieces:
            out.append({**raw, "label": str(number)})
            continue
        split_any = True
        rep = 0
        for piece in pieces:
            if not piece.rest:
                rep += 1
            avg_hr, _ = _averages(samples.between(piece.start, piece.duration_s), None, None)
            out.append({
                **raw,
                "utc_start": piece.start,
                "start_time_local": (piece.start + offset).isoformat(),
                "duration_s": piece.duration_s,
                "distance_m": piece.distance_m,
                "avg_speed_mps": piece.distance_m / piece.duration_s if piece.distance_m else None,
                "avg_hr": avg_hr,
                "avg_power": None,
                "total_ascent_m": None,
                "total_descent_m": None,
                "intensity": "rest" if piece.rest and raw["intensity"] is not None else raw["intensity"],
                "label": POOL_REST_LABEL if piece.rest else f"{number}.{rep}",
            })
    if not split_any:
        return [{**raw, "label": None} for raw in raw_laps]
    return out


# Lengths are matched to the lap they started in; their start can be a moment before the lap's.
POOL_LENGTH_SLACK = timedelta(seconds=0.5)
POOL_REST_LABEL = "rest"


def _pool_length_distance_points(fitfile) -> list[tuple[datetime, float]]:
    """(utc_time, cumulative_distance_m) breakpoints built from a pool swim's `length`
    messages — the only place a pool swim stores distance (its `record` messages have none,
    since there's no GPS). Each active length adds one pool length between its start and end;
    idle lengths (rest at the wall) add nothing."""
    session = next(fitfile.get_messages("session"), None)
    pool_length = session.get_value("pool_length") if session is not None else None
    if not pool_length:
        return []
    points: list[tuple[datetime, float]] = []
    distance = 0.0
    for length in fitfile.get_messages("length"):
        start = length.get_value("start_time")
        elapsed = length.get_value("total_elapsed_time")
        if start is None or elapsed is None:
            continue
        start = start.replace(tzinfo=None)
        points.append((start, distance))
        if length.get_value("length_type") == "active":
            distance += pool_length
        points.append((start + timedelta(seconds=elapsed), distance))
    return points


def _distance_at(points: list[tuple[datetime, float]], t: datetime) -> float:
    """Cumulative distance at time `t`, linear within a length (constant speed assumed)."""
    if t <= points[0][0]:
        return points[0][1]
    for (t0, d0), (t1, d1) in zip(points, points[1:]):
        if t <= t1:
            span = (t1 - t0).total_seconds()
            return d1 if span <= 0 else d0 + (d1 - d0) * (t - t0).total_seconds() / span
    return points[-1][1]


def field_value(message, name: str):
    """A field's value, falling back to a developer field of the same name when the native
    one is empty: the NPE Runn's Connect IQ field writes a treadmill lap's and session's
    ascent and descent that way, beside the watch's own (empty) ones."""
    for field in message.fields:
        if field.name == name and field.value is not None:
            return field.value
    return None


def _incline(rec) -> float | None:
    """A treadmill incline sensor's reading in % — a developer field named after it (NPE
    Runn: "inclineRunn"). The native 'grade' field is left out: bike computers record it
    outdoors, where the altitude already says it."""
    for field in rec.fields:
        if "incline" in field.name.lower() and isinstance(field.value, (int, float)):
            return float(field.value)
    return None


def _treadmill_elevation(records: list[RecordPoint]) -> None:
    """An elevation profile climbed at the treadmill's incline (incline x belt distance,
    from 0 m), for a recording with incline readings and no altitude of its own — so a
    treadmill run's ascent, grade-adjusted pace and climbs reflect the incline it was run
    at, like an outdoor run's."""
    if not any(r.incline_pct is not None for r in records) or any(r.altitude_m is not None for r in records):
        return
    altitude, incline, last_distance = 0.0, 0.0, None
    for rec in records:
        if rec.incline_pct is not None:
            incline = rec.incline_pct
        if rec.distance_m is not None:
            if last_distance is not None and rec.distance_m > last_distance:
                altitude += (rec.distance_m - last_distance) * incline / 100
            last_distance = rec.distance_m
        rec.altitude_m = altitude


# Device types (FIT device_info) of a bike's power meter and of a smart trainer: ANT+ names
# and numbers (files without the source type give the bare number), and Bluetooth names.
POWER_METER_TYPES = {"bike_power", 11}
TRAINER_TYPES = {"fitness_equipment", 17, "bike_trainer"}


def _power_source(devices: list[dict], app_recording: bool) -> str | None:
    """Where a recording's own 'power' comes from: "meter" when a power meter other than the
    trainer is connected (a bike computer takes power from it), "trainer" when only a smart
    trainer is, or for a virtual-riding app's recording that lists no devices (RideCave);
    None when the file doesn't say (an outdoor ride's power is the meter's anyway)."""
    def kind(d: dict):
        return d.get("antplus_device_type") or d.get("ble_device_type") or d.get("device_type")

    trainer_makers = {d.get("manufacturer") for d in devices if kind(d) in TRAINER_TYPES}
    if any(kind(d) in POWER_METER_TYPES and d.get("manufacturer") not in trainer_makers for d in devices):
        return "meter"
    if trainer_makers or (app_recording and not devices):
        return "trainer"
    return None


def power_source_guessed(fit_bytes: bytes) -> bool:
    """True when the file doesn't say which sensor its power came from: it lists no devices
    at all (RideCave), so parse_records only guessed "trainer" for an app's recording. A
    merge then checks it against the power meter (see dedupe.merge_records)."""
    try:
        return next(fitparse.FitFile(fit_bytes, check_crc=False).get_messages("device_info"), None) is None
    except Exception:
        return False


# Developer fields naming the power's source (lower case, without spaces/underscores).
TRAINER_POWER_FIELDS = {"trainerpower"}
METER_POWER_FIELDS = {"powermeterpower", "pmpower"}


def _dev_power(rec) -> tuple[float | None, float | None]:
    """(power meter, trainer) watts from developer fields that name their source —
    TrainingPeaks Virtual writes "Powermeter Power" and "Trainer Power" beside its 'power'."""
    meter = trainer = None
    for field in rec.fields:
        name = field.name.lower().replace(" ", "").replace("_", "")
        if not isinstance(field.value, (int, float)):
            continue
        if name in TRAINER_POWER_FIELDS:
            trainer = float(field.value)
        elif name in METER_POWER_FIELDS:
            meter = float(field.value)
    return meter, trainer


def _balance_left(value) -> float | None:
    """FIT left_right_balance -> the left leg's share in %. The top bit says the figure is the
    right pedal's; without it the side is unknown (TrainingPeaks Virtual writes a constant 50
    that way), which is no balance at all."""
    if not isinstance(value, int) or value == 0xFF or not value & 0x80:
        return None
    return 100.0 - (value & 0x7F)


def _angles(value) -> tuple[float | None, float | None]:
    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return value[0], value[1]
    return None, None


def _standing_spans(events: list[tuple[datetime, str]]) -> list[tuple[datetime, datetime]]:
    """Out-of-the-saddle stretches from rider-position events: from the transition to
    standing until the transition back (or 'seated'), counted only when the computer saw the
    rider actually standing in between — like its own time-standing total."""
    spans, start, stood = [], None, False
    for ts, position in events:
        if position in ("transition_to_standing", "standing") and start is None:
            start, stood = ts, position == "standing"
        elif position == "standing":
            stood = True
        elif position in ("transition_to_seated", "seated") and start is not None:
            if stood:
                spans.append((start, ts))
            start, stood = None, False
    return spans


def _apply_standing(records: list[RecordPoint], spans: list[tuple[datetime, datetime]]) -> None:
    if not spans:
        return
    i = 0
    for rec in records:
        while i < len(spans) and spans[i][1] <= rec.timestamp_utc:
            i += 1
        rec.standing = 1.0 if i < len(spans) and spans[i][0] <= rec.timestamp_utc else 0.0


def parse_records(fit_bytes: bytes) -> list[RecordPoint]:
    """Extract the per-record (typically per-second) raw data stream from a FIT file.

    Pool swims get a synthesized `distance_m` from their per-length data, so splitting by
    distance and interval phase-splitting work on them like on any other activity. Power is
    also filed under its source (power meter or trainer, see _power_source) with the power
    meter's cycling dynamics, rider position and the bike computer's W' balance.
    """
    fitfile = fitparse.FitFile(fit_bytes)
    session_sport = sport_name(next((m.get_value("sport") for m in fitfile.get_messages("session")), None))
    records = []
    devices: list[dict] = []
    positions: list[tuple[datetime, str]] = []
    for rec in fitfile.get_messages(("record", "device_info", "event")):
        if rec.name == "device_info":
            devices.append({f.name: f.value for f in rec.fields})
            continue
        if rec.name == "event":
            if rec.get_value("event") == "rider_position_change" and rec.get_value("timestamp") is not None:
                positions.append((rec.get_value("timestamp").replace(tzinfo=None), rec.get_value("rider_position")))
            continue
        timestamp = rec.get_value("timestamp")
        if timestamp is None:
            continue
        speed = rec.get_value("speed")
        if speed is None:
            speed = rec.get_value("enhanced_speed")
        altitude = rec.get_value("enhanced_altitude")
        if altitude is None:
            altitude = rec.get_value("altitude")
        lat_semicircles = rec.get_value("position_lat")
        lon_semicircles = rec.get_value("position_long")
        cadence = rec.get_value("cadence")
        if cadence is not None:
            cadence += rec.get_value("fractional_cadence") or 0.0
            # FIT running cadence counts one leg (strides/min); steps per minute is double.
            if (rec.get_value("activity_type") or session_sport) in FOOT_SPORTS:
                cadence *= 2
        records.append(
            RecordPoint(
                timestamp_utc=timestamp.replace(tzinfo=None),
                distance_m=rec.get_value("distance"),
                heart_rate=rec.get_value("heart_rate"),
                power=rec.get_value("power"),
                speed_mps=speed,
                lat=lat_semicircles * SEMICIRCLE_TO_DEGREES if lat_semicircles is not None else None,
                lon=lon_semicircles * SEMICIRCLE_TO_DEGREES if lon_semicircles is not None else None,
                altitude_m=altitude,
                cadence=cadence,
                stance_time_ms=rec.get_value("stance_time"),
                vertical_oscillation_mm=rec.get_value("vertical_oscillation"),
                vertical_ratio_pct=rec.get_value("vertical_ratio"),
                step_length_mm=rec.get_value("step_length"),
                incline_pct=_incline(rec),
            )
        )
        point = records[-1]
        point.power_meter, point.power_trainer = _dev_power(rec)
        point.balance_left_pct = _balance_left(rec.get_value("left_right_balance"))
        point.pco_left_mm, point.pco_right_mm = rec.get_value("left_pco"), rec.get_value("right_pco")
        point.phase_left_start, point.phase_left_end = _angles(rec.get_value("left_power_phase"))
        point.phase_right_start, point.phase_right_end = _angles(rec.get_value("right_power_phase"))
        point.peak_left_start, point.peak_left_end = _angles(rec.get_value("left_power_phase_peak"))
        point.peak_right_start, point.peak_right_end = _angles(rec.get_value("right_power_phase_peak"))
        wbal = field_value(rec, "wprime_bal")
        point.wbal_kj = float(wbal) if isinstance(wbal, (int, float)) else None
    if records and records[0].wbal_kj == 0:
        records[0].wbal_kj = None  # (written before the computer has a figure)
    _treadmill_elevation(records)
    _apply_standing(records, _standing_spans(positions))
    virtual = any(m.get_value("sub_sport") == "virtual_activity" for m in fitfile.get_messages(("sport", "session")))
    source = _power_source(devices, virtual)
    paired = [p for p in records if p.power_meter is not None and p.power_trainer is not None]
    same = paired and sum(p.power_meter == p.power_trainer for p in paired) >= 0.95 * len(paired)
    if same or (source == "trainer" and not paired):
        # TrainingPeaks Virtual's "Powermeter Power" is whatever it paired as the power meter —
        # the trainer's own power broadcast when no other meter is connected (same reading).
        # When its "Trainer Power" beside it differs, the two are a real meter and trainer.
        for point in records:
            point.power_meter = None
    if source is not None:
        channel = "power_meter" if source == "meter" else "power_trainer"
        for point in records:
            if getattr(point, channel) is None and point.power is not None:
                setattr(point, channel, float(point.power))
    for point in records:  # the power meter is the reference wherever it recorded (see power.py)
        if point.power_meter is not None:
            point.power = point.power_meter

    if records and all(r.distance_m is None for r in records):
        points = _pool_length_distance_points(fitfile)
        if points:
            for rec in records:
                rec.distance_m = _distance_at(points, rec.timestamp_utc)
    return records


# Bump whenever parse_records() output changes, so stale caches are rebuilt rather than reused.
RECORDS_CACHE_VERSION = 5
_CACHED_FIELDS = (
    "distance_m", "heart_rate", "power", "speed_mps", "lat", "lon", "altitude_m",
    "cadence", "stance_time_ms", "vertical_oscillation_mm", "vertical_ratio_pct", "step_length_mm", "incline_pct",
    *POWER_FIELDS,
)
FOOT_SPORTS = ("running", "walking", "hiking", "trail_running")
_EPOCH = datetime(1970, 1, 1)


def _records_cache_key(activity_id: str) -> str:
    """Identifies the exact inputs a cached stream was built from: the FIT file (size and
    modification time), the merged-duplicates stream if there is one, and the cache format."""
    fit = storage.fit_path(activity_id)
    merged = storage.MERGED_RECORDS_DIR / f"{activity_id}.json"
    parts = [str(RECORDS_CACHE_VERSION)]
    for path in (fit, merged):
        stat = path.stat() if path.exists() else None
        parts.append(f"{stat.st_size}:{stat.st_mtime_ns}" if stat else "-")
    return "|".join(parts)


def records_cache_key(activity_id: str) -> str:
    """What an activity's record stream is built from (see _records_cache_key) — for caches
    of results derived from that stream."""
    return _records_cache_key(activity_id)


def _encode_stream(records: list[RecordPoint], session_start_utc: datetime | None) -> dict:
    """Column-wise arrays of doubles (NaN = no value): ~10x smaller and far faster to load
    than per-record objects."""
    nan = float("nan")
    columns = {"timestamp": array("d", ((r.timestamp_utc - _EPOCH).total_seconds() for r in records)).tobytes()}
    for name in _CACHED_FIELDS:
        # A column with no value at all (most of them, on most activities) isn't stored.
        if name == "heart_rate" or any(getattr(r, name) is not None for r in records):
            columns[name] = array("d", (nan if (v := getattr(r, name)) is None else float(v) for r in records)).tobytes()
    return {"session_start_utc": session_start_utc, "columns": columns}


def _decode_stream(payload: dict) -> list[RecordPoint]:
    columns = {}
    for name, raw in payload["columns"].items():
        values = array("d")
        values.frombytes(raw)
        columns[name] = values
    heart_rates = [None if math.isnan(v) else int(v) for v in columns["heart_rate"]]
    other = {name: [None if math.isnan(v) else v for v in columns[name]] for name in _CACHED_FIELDS if name != "heart_rate" and name in columns}
    return [
        RecordPoint(
            timestamp_utc=_EPOCH + timedelta(seconds=ts),
            heart_rate=heart_rates[i],
            **{name: other[name][i] for name in other},
        )
        for i, ts in enumerate(columns["timestamp"])
    ]


def _session_start(fit_bytes: bytes) -> datetime | None:
    session = next(fitparse.FitFile(fit_bytes).get_messages("session"), None)
    start = session.get_value("start_time") if session is not None else None
    return start.replace(tzinfo=None) if start else None


def _load_stream(activity_id: str, fit_bytes: bytes | None = None) -> tuple[list[RecordPoint], datetime | None]:
    key = _records_cache_key(activity_id)
    cached = storage.load_records_cache(activity_id)
    if cached is not None and cached.get("key") == key:
        return _decode_stream(cached["stream"]), cached["stream"]["session_start_utc"]
    if fit_bytes is None:
        fit_bytes = storage.fit_path(activity_id).read_bytes()
    merged = storage.load_merged_records(activity_id)
    records = merged if merged is not None else parse_records(fit_bytes)
    session_start = _session_start(fit_bytes)
    storage.save_records_cache(activity_id, {"key": key, "stream": _encode_stream(records, session_start)})
    return records, session_start


def load_records(activity_id: str, fit_bytes: bytes | None = None) -> list[RecordPoint]:
    """The best available record stream for an activity: a persisted merged stream (see
    dedupe.py — combining a duplicate-device recording of the same session) if one exists,
    else parsed from its own FIT file. Parsing a long activity takes seconds (fitparse is
    pure Python), so the result is cached on disk (storage.RECORDS_CACHE_DIR) and reused until
    the FIT file, the merged stream or the parser changes — sync and reprocess fill the cache
    as a side effect (route matching loads every activity's records)."""
    return _load_stream(activity_id, fit_bytes)[0]


def load_utc_offset(activity_id: str, start_time_local: str) -> timedelta:
    """The FIT session's UTC->local offset (for translating record timestamps to the local
    lap times), from the records cache rather than a full re-parse of the FIT file."""
    start = _load_stream(activity_id)[1]
    return _utc_offset(start, datetime.fromisoformat(start_time_local))


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


ELEVATION_HYSTERESIS_M = 1.0


def _ascent_descent(bucket: list[RecordPoint]) -> tuple[float | None, float | None]:
    """Total climb and drop over a record bucket. Raw per-second altitude jitters by tens of
    centimetres, so summing every change roughly triples the true climb; a change only
    counts once altitude has moved ELEVATION_HYSTERESIS_M from the last counted point. 1 m
    was calibrated against the watch's own per-lap totals on real activities (it lands within
    a few metres of them, e.g. 38 vs 36 m and 159 vs 147 m over a marathon)."""
    up = down = 0.0
    ref = None
    for rec in bucket:
        if rec.altitude_m is None:
            continue
        if ref is None:
            ref = rec.altitude_m
            continue
        change = rec.altitude_m - ref
        if abs(change) >= ELEVATION_HYSTERESIS_M:
            if change > 0:
                up += change
            else:
                down -= change
            ref = rec.altitude_m
    if ref is None:
        return None, None
    return up, down


# A pause: the athlete stopped (distance not advancing, no power, no cadence) for at least
# this long, or the recording itself has a gap this long (auto-pause, a stopped timer).
MIN_PAUSE_S = 10.0
STOPPED_SPEED_MPS = 0.3


def _stopped(a: RecordPoint, b: RecordPoint) -> bool:
    if a.distance_m is None or b.distance_m is None:
        return False  # no distance stream (strength...): nothing to tell a stop by
    seconds = max((b.timestamp_utc - a.timestamp_utc).total_seconds(), 1.0)
    return b.distance_m - a.distance_m < STOPPED_SPEED_MPS * seconds and not b.power and not b.cadence


def sub_sport(fit_bytes: bytes) -> str | None:
    """A FIT file's sub-sport (e.g. "indoor_cycling", "virtual_activity", "treadmill") from
    its sport message, which Garmin devices write near the start; None without one."""
    sport = next(fitparse.FitFile(fit_bytes).get_messages("sport"), None)
    return sport.get_value("sub_sport") if sport is not None else None


VIRTUAL_APP_NAME = "Virtual app"


def _posing_as_garmin(fit_bytes: bytes) -> bool:
    """Whether a file says Garmin made it but no Garmin device did: real ones write a
    file_creator (and device_info) message before their first record; an app that signs its
    files as an Edge 1030 for Garmin Connect to accept them (RideCave) writes neither."""
    for message in fitparse.FitFile(fit_bytes, check_crc=False).get_messages():
        if message.name in ("file_creator", "device_info"):
            return False
        if message.name == "record":
            return True
    return False


def recording_name(fit_bytes: bytes) -> str:
    """What recorded a FIT file, for telling one recording of a session from another:
    "Edge 1040", "TrainingPeaks Virtual"... (from its file_id message, the first one);
    VIRTUAL_APP_NAME for an app's file posing as a Garmin device's."""
    file_id = next(fitparse.FitFile(fit_bytes).get_messages("file_id"), None)
    if file_id is None:
        return "recording"
    if file_id.get_value("manufacturer") == "garmin" and _posing_as_garmin(fit_bytes):
        return VIRTUAL_APP_NAME
    name = file_id.get_value("product_name") or file_id.get_value("garmin_product") or file_id.get_value("manufacturer")
    if isinstance(name, str):
        return name if any(c.isupper() for c in name) else name.replace("_", " ").title()
    return "recording"


def virtual_software(fit_bytes: bytes) -> bool:
    """Whether a FIT file was written by software (TrainingPeaks Virtual, Zwift...) rather
    than a Garmin device — of two recordings flagged virtual, the program's has the virtual
    course's distance (a bike computer's is its trainer estimate)."""
    file_id = next(fitparse.FitFile(fit_bytes, check_crc=False).get_messages("file_id"), None)
    maker = file_id.get_value("manufacturer") if file_id is not None else None
    return maker is not None and (maker != "garmin" or _posing_as_garmin(fit_bytes))


def pause_mask(records: list[RecordPoint]) -> list[bool]:
    """For each record, whether the time since the previous one was paused: part of a stop
    of at least MIN_PAUSE_S, or a recording gap that long. The first record is never
    paused."""
    mask = [False] * len(records)
    run: list[int] = []
    run_s = 0.0

    def close_run() -> None:
        if run_s >= MIN_PAUSE_S:
            for i in run:
                mask[i] = True

    for i in range(1, len(records)):
        a, b = records[i - 1], records[i]
        gap = (b.timestamp_utc - a.timestamp_utc).total_seconds()
        if gap >= MIN_PAUSE_S:
            mask[i] = True
        if _stopped(a, b):
            run.append(i)
            run_s += gap
        else:
            close_run()
            run, run_s = [], 0.0
    close_run()
    return mask


def pauses(records: list[RecordPoint]) -> list[tuple[datetime, float]]:
    """(UTC start, seconds) of every pause in a record stream."""
    mask = pause_mask(records)
    out: list[tuple[datetime, float]] = []
    for i in range(1, len(records)):
        if not mask[i]:
            continue
        seconds = (records[i].timestamp_utc - records[i - 1].timestamp_utc).total_seconds()
        if mask[i - 1] and out:
            out[-1] = (out[-1][0], out[-1][1] + seconds)
        else:
            out.append((records[i - 1].timestamp_utc, seconds))
    return out


def records_to_lap(records: list[RecordPoint], lap_index: int, offset: timedelta) -> Lap:
    """One lap spanning a whole stretch of records (see _bucket_to_lap)."""
    return _bucket_to_lap(records, lap_index, offset)


def _bucket_to_lap(bucket: list[RecordPoint], lap_index: int, offset: timedelta) -> Lap:
    """A lap over a stretch of records: elapsed duration, and speed / HR / power over its
    moving time (pauses — see pause_mask — left out)."""
    start = bucket[0]
    end = bucket[-1]
    duration_s = (end.timestamp_utc - start.timestamp_utc).total_seconds()
    distance_m = (
        end.distance_m - start.distance_m
        if start.distance_m is not None and end.distance_m is not None
        else 0.0
    )
    paused = pause_mask(bucket)
    paused_s = sum(
        (b.timestamp_utc - a.timestamp_utc).total_seconds()
        for a, b, p in zip(bucket, bucket[1:], paused[1:]) if p
    )
    moving = [r for r, p in zip(bucket, paused) if not p]
    moving_s = duration_s - paused_s
    hr_values = [r.heart_rate for r in moving if r.heart_rate is not None]
    power_values = [r.power for r in moving if r.power is not None]
    ascent, descent = _ascent_descent(bucket)
    return Lap(
        lap_index=lap_index,
        start_time_local=(start.timestamp_utc + offset).isoformat(),
        duration_s=duration_s,
        distance_m=distance_m,
        avg_speed_mps=distance_m / moving_s if moving_s > 0 else None,
        avg_hr=round(_mean(hr_values)) if hr_values else None,
        avg_power=_mean(power_values),
        is_interval=False,
        total_ascent_m=ascent,
        total_descent_m=descent,
        paused_s=paused_s,
    )


def _lerp_record(prev: RecordPoint, nxt: RecordPoint, frac: float) -> RecordPoint:
    """A synthetic record linearly interpolated between two real samples, `frac` of the way
    (by time) from `prev` to `nxt`. Every field — not just the one a caller cares about — is
    interpolated so the point behaves like a real sample anywhere it's used (bucketed into a
    lap average, sliced into a chart series, etc)."""
    frac = min(max(frac, 0.0), 1.0)

    def lerp(a: float | None, b: float | None) -> float | None:
        return a + frac * (b - a) if a is not None and b is not None else None

    return RecordPoint(
        timestamp_utc=prev.timestamp_utc + (nxt.timestamp_utc - prev.timestamp_utc) * frac,
        distance_m=lerp(prev.distance_m, nxt.distance_m),
        heart_rate=lerp(prev.heart_rate, nxt.heart_rate),
        power=lerp(prev.power, nxt.power),
        speed_mps=lerp(prev.speed_mps, nxt.speed_mps),
        lat=lerp(prev.lat, nxt.lat),
        lon=lerp(prev.lon, nxt.lon),
        altitude_m=lerp(prev.altitude_m, nxt.altitude_m),
        incline_pct=lerp(prev.incline_pct, nxt.incline_pct),
        power_meter=lerp(prev.power_meter, nxt.power_meter),
        power_trainer=lerp(prev.power_trainer, nxt.power_trainer),
        power_meter_app=lerp(prev.power_meter_app, nxt.power_meter_app),
        wbal_kj=lerp(prev.wbal_kj, nxt.wbal_kj),
    )


def _interpolate_at_distance(prev: RecordPoint, nxt: RecordPoint, target_distance: float) -> RecordPoint:
    """A synthetic record at exactly `target_distance`, interpolated between the two real
    samples straddling it.

    Records are only ever a handful of meters and a second or more apart (more under Smart
    Recording's multi-second gaps), so snapping a distance-based split boundary to whichever
    real sample first reaches the target — as a naive bucketing pass would — silently drops up
    to one full sample interval of duration at every split point: the record that closes one
    bucket can't also open the next. That's small per split but adds up, and it means several
    splits of one lap never sum back to that lap's own (sub-second-precision, per the FIT spec)
    duration — which is exactly the "2 seconds missing" a user will notice comparing a
    300m-split interval against its marked parent lap. Interpolating a shared boundary point
    that belongs to both buckets fixes that: it's still an estimate (pace is assumed constant
    between the two straddling samples), but it's the closest available estimate of when the
    target distance was actually reached.
    """
    prev_distance, next_distance = prev.distance_m, nxt.distance_m
    if prev_distance is None or next_distance is None or next_distance <= prev_distance:
        frac = 0.0
    else:
        frac = (target_distance - prev_distance) / (next_distance - prev_distance)
    point = _lerp_record(prev, nxt, frac)
    point.distance_m = target_distance  # exact, rather than whatever the frac lerp rounds to
    return point


def _interpolate_at_time(prev: RecordPoint, nxt: RecordPoint, target_time: datetime) -> RecordPoint:
    """A synthetic record at exactly `target_time`, interpolated between the two real samples
    straddling it — the time-axis counterpart of `_interpolate_at_distance`, used by
    `lap_record_slice` so a lap's record slice reconstructs its full FIT-reported duration
    instead of silently truncating up to one sample interval at each edge."""
    total = (nxt.timestamp_utc - prev.timestamp_utc).total_seconds()
    frac = (target_time - prev.timestamp_utc).total_seconds() / total if total else 0.0
    point = _lerp_record(prev, nxt, frac)
    point.timestamp_utc = target_time
    return point


def _fold_negligible_tail(
    segments: list[list[RecordPoint]], min_tail: float, by: str = "distance"
) -> None:
    """Mutates `segments` in place, folding a final segment shorter than `min_tail` (metres,
    or seconds when `by="time"`) into the one before it.

    Without this, a segmenting pass's very last segment can end up a near-zero sliver with no
    real signal in it — e.g. `split_by_distance` interpolates a boundary at exactly the target
    distance, and when a lap's total distance happens to be an (near-)exact multiple of the
    split size, that boundary lands right on the lap's last real record, leaving a trailing
    "segment" that's just [boundary, that same record] a fraction of a meter/second apart.
    """
    if len(segments) < 2:
        return
    tail = segments[-1]
    if by == "time":
        tail_size = (tail[-1].timestamp_utc - tail[0].timestamp_utc).total_seconds()
    else:
        tail_size = (tail[-1].distance_m or 0.0) - (tail[0].distance_m or 0.0)
    if tail_size < min_tail:
        segments[-2] = segments[-2] + tail
        segments.pop()


def split_by_distance(
    records: list[RecordPoint], meters: float, offset: timedelta, min_tail_fraction: float = 0.05,
) -> list[Lap]:
    segments: list[list[RecordPoint]] = []
    bucket: list[RecordPoint] = []
    bucket_start_distance = None
    for rec in records:
        if not bucket:
            bucket_start_distance = rec.distance_m
        elif (
            bucket_start_distance is not None
            and rec.distance_m is not None
            and rec.distance_m - bucket_start_distance >= meters
        ):
            boundary = _interpolate_at_distance(bucket[-1], rec, bucket_start_distance + meters)
            bucket.append(boundary)
            segments.append(bucket)
            bucket = [boundary]
            bucket_start_distance = boundary.distance_m
        bucket.append(rec)
    if len(bucket) > 1:
        segments.append(bucket)

    # A genuine final partial split (the lap's distance doesn't divide evenly by `meters`) is
    # usually close to a full split and should stand on its own — only fold away a sliver that
    # couldn't be a meaningful phase on its own.
    _fold_negligible_tail(segments, min_tail=max(1.0, meters * min_tail_fraction))

    return [_bucket_to_lap(segment, i, offset) for i, segment in enumerate(segments, start=1)]


def split_by_time(records: list[RecordPoint], seconds: float, offset: timedelta, min_tail_fraction: float = 0.05) -> list[Lap]:
    segments: list[list[RecordPoint]] = []
    bucket: list[RecordPoint] = []
    bucket_start_time = None
    for rec in records:
        if not bucket:
            bucket_start_time = rec.timestamp_utc
        elif (rec.timestamp_utc - bucket_start_time).total_seconds() >= seconds:
            # Same shared interpolated boundary as split_by_distance, so time splits of an
            # interval also sum exactly to the interval's own duration.
            boundary = _interpolate_at_time(bucket[-1], rec, bucket_start_time + timedelta(seconds=seconds))
            bucket.append(boundary)
            segments.append(bucket)
            bucket = [boundary]
            bucket_start_time = boundary.timestamp_utc
        bucket.append(rec)
    if len(bucket) > 1:
        segments.append(bucket)

    _fold_negligible_tail(segments, min_tail=max(1.0, seconds * min_tail_fraction), by="time")

    return [_bucket_to_lap(segment, i, offset) for i, segment in enumerate(segments, start=1)]


DEFAULT_CLOSE_RADIUS_M = 75.0
DEFAULT_MIN_LAP_DISTANCE_M = 150.0
MAX_ANCHOR_CANDIDATES = 400
# A lap counts as a loop when its distance is within this fraction of the loop length.
LOOP_LENGTH_TOLERANCE = 0.15
# Once the loop length is known, two lap boundaries must be at least this fraction of it
# apart — which ignores a second pass near the anchor within the same lap.
MIN_LOOP_GAP_FRACTION = 0.7
ENDPOINT_RADIUS_FRACTION = 0.025
# Relative width of the window in which return distances are counted as "the same".
LOOP_LENGTH_WINDOW = 0.06
LEAD_IN_LABEL, WAY_BACK_LABEL, OTHER_LABEL = "in", "out", "other"

_TrackPoint = tuple[int, float, float, float]  # (record index, x m, y m, cumulative distance m)


def _track_points(records: list[RecordPoint]) -> list[_TrackPoint]:
    """GPS records projected to local metres (equirectangular — plenty accurate over one
    activity, and far cheaper than haversine in the anchor search's inner loop), with a
    cumulative distance that carries forward over records missing one."""
    first = next(r for r in records if r.lat is not None and r.lon is not None)
    metres_per_deg = 6371000.0 * math.pi / 180.0
    lon_scale = math.cos(math.radians(first.lat)) * metres_per_deg
    points = []
    distance = records[0].distance_m or 0.0
    for i, r in enumerate(records):
        if r.distance_m is not None:
            distance = r.distance_m
        if r.lat is not None and r.lon is not None:
            points.append((i, (r.lon - first.lon) * lon_scale, (r.lat - first.lat) * metres_per_deg, distance))
    return points


def _anchor_visits(
    points: list[_TrackPoint], anchor: _TrackPoint, radius_m: float, first_gap_m: float, gap_m: float,
) -> list[tuple[int, float]]:
    """(record index, distance) of each time the track enters `radius_m` of `anchor` — each
    at least `first_gap_m` (by distance) after the start for the first visit, and `gap_m`
    after the previous visit for the rest. Only entering counts, so lingering near the anchor
    doesn't create extra visits."""
    _, ax, ay, _ = anchor
    r2 = radius_m * radius_m
    visits: list[tuple[int, float]] = []
    last_distance = points[0][3]
    inside = False
    for i, x, y, distance in points:
        if (x - ax) * (x - ax) + (y - ay) * (y - ay) <= r2:
            if not inside:
                inside = True
                if distance - last_distance >= (gap_m if visits else first_gap_m):
                    visits.append((i, distance))
                    last_distance = distance
        else:
            inside = False
    return visits


def _loop_length(points: list[_TrackPoint], anchors: list[_TrackPoint], radius_m: float, min_lap_distance_m: float) -> float | None:
    """The course's loop length: the distance after which the track most often comes back
    to where it was. Every point on a loop returns after one loop length (and multiples),
    while a spot the course merely passes twice per lap — a junction, a hairpin, the far
    straight of a running track — only adds returns at a few anchors, so the loop length
    is the most frequent return distance over all anchors."""
    gaps = []
    for anchor in anchors:
        visits = _anchor_visits(points, anchor, radius_m, 0.0, min_lap_distance_m)
        distances = [d for _, d in visits]  # entry to entry, so the radius cancels out
        gaps += [b - a for k, a in enumerate(distances) for b in distances[k + 1:] if b - a >= min_lap_distance_m]
    if not gaps:
        return None
    gaps.sort()
    best_count, best_window = 0, (0, 0)
    for k, gap in enumerate(gaps):
        end = bisect_right(gaps, gap * (1 + LOOP_LENGTH_WINDOW))
        if end - k > best_count:
            best_count, best_window = end - k, (k, end)
    window = gaps[best_window[0]:best_window[1]]
    return window[len(window) // 2] if best_count >= 2 else None


# Loops of one course are this close in length (GPS noise); laps further apart than this
# aren't the same loop, however near the estimated loop length both are.
SAME_LOOP_TOLERANCE = 0.03


def _matching_loops(distances: list[float]) -> list[float]:
    """The largest group of laps whose lengths all lie within SAME_LOOP_TOLERANCE of
    each other."""
    best: list[float] = []
    ordered = sorted(distances)
    for i, low in enumerate(ordered):
        group = [d for d in ordered[i:] if d <= low * (1 + SAME_LOOP_TOLERANCE)]
        if len(group) > len(best):
            best = group
    return best


def detect_physical_laps(
    records: list[RecordPoint],
    offset: timedelta,
    close_radius_m: float = DEFAULT_CLOSE_RADIUS_M,
    min_lap_distance_m: float = DEFAULT_MIN_LAP_DISTANCE_M,
) -> list[Lap] | None:
    """Detect repeated physical loops (e.g. laps around a park) from GPS position alone,
    independent of the device's own lap markers.

    Two passes over candidate anchor points (subsampled across the whole track —
    `MAX_ANCHOR_CANDIDATES` — since a real workout commonly has a non-looping lead-in and
    way back, e.g. running from home to a park and back):

    1. The loop length L is the most frequent distance after which the track returns within
       `close_radius_m` of where it was (see `_loop_length`).
    2. For each anchor, the lap boundaries are the track's visits to it, at least
       `MIN_LOOP_GAP_FRACTION` x L apart — so a spot the course passes twice per lap (where a
       lead-in joins the loop and the loop passes again 150 m later, a hairpin, the far
       straight of a track) can't split a lap in two. The anchor yielding the most laps of
       length L (within `LOOP_LENGTH_TOLERANCE`), then the least deviation from L, wins:
       typically the junction where the lead-in meets the loop, which makes every pass a
       complete loop.

    A loop must start and end at the anchor, so the part before the first visit (after the
    last) only counts as one when the recording starts (ends) there. Laps are numbered from
    1 by `label` among the loops; the part before the first loop is
    labelled "in" and the part after the last "out" (when they aren't loops themselves), any
    other irregular part "other". `lap_index` just counts all parts from 1. Returns None
    when nothing repeats (an out-and-back or point-to-point course).

    `close_radius_m` defaults generously (75 m) because consumer GPS accuracy commonly runs
    20-50 m under tree cover or in urban canyons; the UI lets the user retry with another
    radius. Known limitation: only one loop course per activity is found (whichever recurs
    most).
    """
    if sum(1 for r in records if r.lat is not None and r.lon is not None) < 20:
        return None
    points = _track_points(records)
    step = max(1, len(points) // MAX_ANCHOR_CANDIDATES)
    anchors = points[::step]
    loop_m = _loop_length(points, anchors, close_radius_m, min_lap_distance_m)
    if loop_m is None:
        return None

    def is_loop(distance: float) -> bool:
        return abs(distance - loop_m) <= loop_m * LOOP_LENGTH_TOLERANCE

    # A recording's start / finish counts as at the anchor a little further out than a pass
    # does: a race's start and finish lines are often apart (Bydgoszcz: ~390 m on 19.4 km).
    endpoint_radius = max(close_radius_m, loop_m * ENDPOINT_RADIUS_FRACTION)

    def near_anchor(point: _TrackPoint, anchor: _TrackPoint) -> bool:
        return math.hypot(point[1] - anchor[1], point[2] - anchor[2]) <= endpoint_radius

    best_score, best_visits, best_anchor = None, [], None
    gap = max(min_lap_distance_m, loop_m * MIN_LOOP_GAP_FRACTION)
    for anchor in anchors:
        visits = _anchor_visits(points, anchor, close_radius_m, min_lap_distance_m, gap)
        laps = [b - a for (_, a), (_, b) in zip(visits, visits[1:])]
        # Starting / finishing at the anchor opens / closes a loop too.
        if visits and near_anchor(points[0], anchor):
            laps.insert(0, visits[0][1] - points[0][3])
        if visits and near_anchor(points[-1], anchor):
            laps.append(points[-1][3] - visits[-1][1])
        loops = _matching_loops([d for d in laps if is_loop(d)])
        # Most loops of (nearly) the same length; then the most equal; then the least
        # deviation from the loop length. Counting any lap near the loop length instead lets
        # a course that passes near its lap line before reaching it (a parallel road, a
        # hairpin) win with one loop cut short and the next one long.
        spread = (max(loops) - min(loops)) / loop_m if len(loops) > 1 else 0.0
        score = (len(loops), -round(spread, 3), -sum(abs(d - loop_m) for d in laps))
        if best_score is None or score > best_score:
            best_score, best_visits, best_anchor = score, visits, anchor
    if best_score[0] < 2:
        return None

    boundaries = [0] + [i for i, _ in best_visits]
    segments = [records[a:b] for a, b in zip(boundaries, boundaries[1:] + [len(records)]) if b - a > 1]
    # A run that finishes near where it started would otherwise end in a sliver of a "lap".
    _fold_negligible_tail(segments, min_tail=min_lap_distance_m)

    laps = [_bucket_to_lap(segment, i, offset) for i, segment in enumerate(segments, start=1)]
    # A loop starts and ends at the anchor: the part before the first visit only counts as
    # one when the recording starts there, the part after the last only when it ends there
    # (otherwise e.g. part of a loop plus the way home could pass for a loop by its length).
    loops = [is_loop(lap.distance_m) for lap in laps]
    loops[0] = loops[0] and near_anchor(points[0], best_anchor)
    loops[-1] = loops[-1] and near_anchor(points[-1], best_anchor)
    number = 0
    for k, lap in enumerate(laps):
        if loops[k]:
            number += 1
            lap.label = str(number)
        elif not any(loops[:k]):
            lap.label = LEAD_IN_LABEL
        elif not any(loops[k + 1:]):
            lap.label = WAY_BACK_LABEL
        else:
            lap.label = OTHER_LABEL
    return laps


def lap_record_slice(records: list[RecordPoint], lap: Lap, offset: timedelta) -> list[RecordPoint]:
    """The subset of a full activity's record stream falling inside one lap's time window,
    with the exact start/end instants included as interpolated records (see
    `_interpolate_at_time`) when they fall between two real samples rather than on one."""
    if not lap.start_time_local:
        return []
    utc_start = datetime.fromisoformat(lap.start_time_local) - offset
    utc_end = utc_start + timedelta(seconds=lap.duration_s)

    # Records are in time order: binary search the window (the map slices every lap on each
    # change, so a linear scan per lap gets slow on long activities).
    start_idx = bisect_left(records, utc_start, key=lambda r: r.timestamp_utc)
    end_idx = bisect_right(records, utc_end, key=lambda r: r.timestamp_utc) - 1
    if start_idx >= len(records) or end_idx < start_idx:
        return []

    result = list(records[start_idx : end_idx + 1])
    if start_idx > 0 and result[0].timestamp_utc > utc_start:
        result.insert(0, _interpolate_at_time(records[start_idx - 1], result[0], utc_start))
    if end_idx + 1 < len(records) and result[-1].timestamp_utc < utc_end:
        result.append(_interpolate_at_time(result[-1], records[end_idx + 1], utc_end))
    return result


def restate_lap_geo(laps: list[Lap], records: list[RecordPoint], offset: timedelta) -> None:
    """Mutates `laps` in place, recomputing each lap's distance, speed, ascent and descent
    from `records` over the lap's own time window — for device laps whose FIT-reported
    distance is worse than the record stream's (a trainer-estimated distance on a bike
    computer, once merged with a virtual-ride recording of the same session; see
    dedupe.merge_records). Duration, HR, power and interval marks are left as they are."""
    for lap in laps:
        bucket = lap_record_slice(records, lap, offset)
        if len(bucket) < 2 or bucket[0].distance_m is None or bucket[-1].distance_m is None:
            continue
        lap.distance_m = bucket[-1].distance_m - bucket[0].distance_m
        lap.avg_speed_mps = lap.distance_m / lap.duration_s if lap.duration_s else None
        lap.total_ascent_m, lap.total_descent_m = _ascent_descent(bucket)


def lap_x_values(lap_records: list[RecordPoint], lap: Lap, mode: str) -> list[float]:
    """X-axis values for one lap's records, aligned to a common origin per `mode`:
    "time" (seconds since the lap's first record), "distance" (meters since its
    first record's cumulative distance), or "percent" (time elapsed as a % of
    the lap's total duration)."""
    if not lap_records:
        return []
    if mode == "time":
        t0 = lap_records[0].timestamp_utc
        return [(r.timestamp_utc - t0).total_seconds() for r in lap_records]
    if mode == "distance":
        d0 = lap_records[0].distance_m or 0.0
        return [(r.distance_m or d0) - d0 for r in lap_records]
    if mode == "percent":
        t0 = lap_records[0].timestamp_utc
        total = lap.duration_s or 1.0
        return [(r.timestamp_utc - t0).total_seconds() / total * 100 for r in lap_records]
    raise ValueError(f"unknown x-axis mode: {mode}")


def metric_series(
    lap_records: list[RecordPoint], x_values: list[float], attr: str
) -> tuple[list[float], list[float]]:
    """(x, y) pairs for one metric attribute, dropping points where it's None."""
    xs, ys = [], []
    for x, rec in zip(x_values, lap_records):
        y = getattr(rec, attr)
        if y is not None:
            xs.append(x)
            ys.append(y)
    return xs, ys
