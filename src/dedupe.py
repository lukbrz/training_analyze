import dataclasses
from datetime import datetime

import dataclasses

import power
from models import POWER_FIELDS, ActivitySummary, RecordPoint

START_TIME_TOLERANCE_S = 180.0
DISTANCE_TOLERANCE = 0.2
DURATION_TOLERANCE = 0.2


def is_duplicate(a: ActivitySummary, b: ActivitySummary) -> bool:
    """Two activities are the same physical session recorded by separate devices if
    they're the same sport, start within START_TIME_TOLERANCE_S of each other, and their
    distance and duration each agree within tolerance (different devices commonly disagree
    slightly on GPS-derived distance and on exactly when recording started/stopped).

    Distance isn't compared when exactly one of them is a virtual ride: a bike computer's
    trainer-estimated distance and the virtual course's distance routinely differ by 20%+."""
    if a.sport != b.sport:
        return False
    try:
        ta = datetime.fromisoformat(a.start_time_local)
        tb = datetime.fromisoformat(b.start_time_local)
    except ValueError:
        return False
    if abs((ta - tb).total_seconds()) > START_TIME_TOLERANCE_S:
        return False
    if a.virtual == b.virtual and not _within_tolerance(a.distance_m, b.distance_m, DISTANCE_TOLERANCE):
        return False
    if not _within_tolerance(a.duration_s, b.duration_s, DURATION_TOLERANCE):
        return False
    return True


def _within_tolerance(x: float, y: float, tolerance: float) -> bool:
    longer = max(x, y)
    return longer == 0 or abs(x - y) / longer <= tolerance


def find_duplicate_pairs(
    activities: list[ActivitySummary],
) -> list[tuple[ActivitySummary, ActivitySummary]]:
    """All pairs of activities that look like the same physical session recorded twice."""
    pairs = []
    for i, a in enumerate(activities):
        for b in activities[i + 1 :]:
            if is_duplicate(a, b):
                pairs.append((a, b))
    return pairs


def choose_primary(a: ActivitySummary, b: ActivitySummary) -> tuple[ActivitySummary, ActivitySummary]:
    """Pick which of two duplicate activities to treat as primary: the one with more
    optional fields populated wins (richer sensor data), tie-broken by longer duration.
    Against a virtual ride the real device always wins — its laps follow the structured
    workout and its name is the workout's; the virtual ride still supplies distance and
    elevation (see merge_summary/merge_records)."""
    if a.virtual != b.virtual:
        return (b, a) if a.virtual else (a, b)

    def completeness(s: ActivitySummary) -> tuple[int, float]:
        fields = (s.avg_hr, s.avg_power, s.total_ascent_m, s.avg_speed_mps)
        return (sum(f is not None for f in fields), s.duration_s)

    return (a, b) if completeness(a) >= completeness(b) else (b, a)


def merge_summary(
    primary: ActivitySummary, secondaries: list[ActivitySummary], virtual: ActivitySummary | None = None,
) -> ActivitySummary:
    """A copy of `primary` with any null optional field filled from the first secondary
    that has it. Distance/duration/sport/name/start_time stay primary's own — they're
    already a full, self-consistent session measurement from its own device — except that
    the virtual-ride secondary's distance, speed and ascent replace the primary's (its
    trainer-estimated figures): `virtual`, the one whose stream is the merge's geo source,
    else the first virtual secondary when the primary isn't virtual itself."""
    merged = dataclasses.replace(primary)
    if virtual is None and not primary.virtual:
        virtual = next((s for s in secondaries if s.virtual), None)
    if virtual is not None:
        merged.distance_m = virtual.distance_m
        merged.avg_speed_mps = virtual.avg_speed_mps
        merged.total_ascent_m = virtual.total_ascent_m
    for field in ("avg_hr", "avg_power", "total_ascent_m", "avg_speed_mps"):
        if getattr(merged, field) is not None:
            continue
        for secondary in secondaries:
            value = getattr(secondary, field)
            if value is not None:
                setattr(merged, field, value)
                break
    return merged


GEO_FIELDS = ("distance_m", "speed_mps", "lat", "lon", "altitude_m")


# Fields merged like HR/power: the primary's value, else the first other stream's.
EXTRA_FIELDS = ("cadence", "stance_time_ms", "vertical_oscillation_mm", "vertical_ratio_pct", "step_length_mm", "incline_pct",
                *POWER_FIELDS)


def merge_records(streams: list[list[RecordPoint]], geo_source: int | None = None,
                  guessed: frozenset[int] = frozenset()) -> list[RecordPoint]:
    """Combine multiple record streams for the same physical session into one, keyed by
    wall-clock second (FIT timestamps are UTC regardless of device, so streams line up
    without any offset conversion). `streams[0]` is primary: at each shared timestamp its
    own field values win, with any null field filled from a later stream that has data
    there; a timestamp missing from the primary stream entirely (a recording gap) is
    filled in wholesale from whichever other stream has it.

    Power: when any recording has the bike's power meter (see RecordPoint.power_meter), its
    reading is the merged 'power' wherever it has one, whichever recording it came from — a
    bike computer on the meter and a riding app on the trainer give two channels, and the
    meter is the reference. When two recordings both took power from the meter (the bike
    computer, and an app paired with the meter too), the first one's is the meter and the
    other's becomes power_meter_app, to compare the two recordings (power.compare). `guessed`:
    indices of streams whose source is only guessed — an app's file that names no sensor,
    labelled "trainer" (fit_parser.power_source_guessed); such a stream that matches the
    meter (power.same_meter) is taken as the meter recorded twice.

    Known limitation: `distance_m` is each device's own cumulative-distance measurement,
    so switching source at a gap can introduce a small jump rather than a perfectly smooth
    curve. Acceptable for a personal tool — the point is filling missing HR/power/GPS
    coverage, not producing a metrologically perfect distance trace.

    `geo_source` (an index into `streams`, used for a virtual ride) makes that stream the
    only source of GEO_FIELDS — mixing a virtual course's distance with a trainer's
    estimate would make cumulative distance jump back and forth. Where that stream has no
    sample, distance/position/altitude hold its nearest earlier value (its first value
    before it starts) and speed is left empty.
    """
    if not streams:
        return []
    streams = _second_meter_recordings(streams, guessed)
    by_ts = [{r.timestamp_utc.replace(microsecond=0): r for r in stream} for stream in streams]
    all_ts = sorted(set().union(*by_ts))

    geo = by_ts[geo_source] if geo_source is not None else None
    # Last value seen per geo field, seeded with the stream's first so leading gaps hold it too.
    held = {f: _first_non_null(streams[geo_source], f) for f in GEO_FIELDS} if geo is not None else {}

    merged = []
    for ts in all_ts:
        candidates = [d[ts] for d in by_ts if ts in d]
        point = RecordPoint(
            timestamp_utc=ts,
            distance_m=_first_non_null(candidates, "distance_m"),
            heart_rate=_first_non_null(candidates, "heart_rate"),
            power=_first_non_null(candidates, "power"),
            speed_mps=_first_non_null(candidates, "speed_mps"),
            lat=_first_non_null(candidates, "lat"),
            lon=_first_non_null(candidates, "lon"),
            altitude_m=_first_non_null(candidates, "altitude_m"),
            **{f: _first_non_null(candidates, f) for f in EXTRA_FIELDS},
        )
        if point.power_meter is not None:
            point.power = point.power_meter
        if geo is not None:
            source = geo.get(ts)
            for field in GEO_FIELDS:
                value = getattr(source, field) if source is not None else None
                if value is not None:
                    held[field] = value
                elif field != "speed_mps":
                    value = held[field]
                setattr(point, field, value)
        merged.append(point)
    return merged


def _second_meter_recordings(streams: list[list[RecordPoint]], guessed: frozenset[int]) -> list[list[RecordPoint]]:
    """The streams with every recording of the power meter after the first one moved to
    power_meter_app (copies; the parsed records may be cached)."""
    def has(stream, attr):
        return any(getattr(p, attr) is not None for p in stream)

    reference = next((i for i, stream in enumerate(streams) if has(stream, "power_meter")), None)
    if reference is None:
        return streams
    out = list(streams)
    for i, stream in enumerate(streams):
        if i == reference:
            continue
        if has(stream, "power_meter"):
            attr = "power_meter"
        elif i in guessed and has(stream, "power_trainer") and power.same_meter(
                streams[reference], "power_meter", stream, "power_trainer"):
            attr = "power_trainer"
        else:
            continue
        out[i] = [dataclasses.replace(p, power_meter_app=getattr(p, attr), **{attr: None}) for p in stream]
    return out


def _first_non_null(records: list[RecordPoint], attr: str):
    for r in records:
        value = getattr(r, attr)
        if value is not None:
            return value
    return None
