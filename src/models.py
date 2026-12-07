import re
from dataclasses import dataclass
from datetime import datetime

PACE_SPORTS = {"running", "walking", "hiking"}
SWIM_SPORTS = {"swimming"}


UNKNOWN_SPORT = "other"


def sport_name(value) -> str | None:
    """A FIT sport as text: fitparse gives a sport code its profile doesn't name (newer
    sports, e.g. Garmin's Stopwatch = 52) as a bare number — that becomes "other"."""
    if value is None or isinstance(value, str):
        return value
    return UNKNOWN_SPORT


@dataclass
class ActivitySummary:
    activity_id: str
    name: str
    sport: str
    start_time_local: str
    duration_s: float
    distance_m: float
    avg_speed_mps: float | None = None
    avg_hr: int | None = None
    avg_power: float | None = None
    total_ascent_m: float | None = None
    route_id: str | None = None
    # Recorded by virtual-riding software (TrainingPeaks Virtual, Zwift... — FIT sub_sport
    # 'virtual_activity'): its distance, speed and elevation describe the virtual course, which
    # beats a trainer-estimated distance when the same ride is also recorded on a bike computer.
    virtual: bool = False


@dataclass
class Lap:
    lap_index: int
    start_time_local: str
    duration_s: float
    distance_m: float
    avg_speed_mps: float | None = None
    avg_hr: int | None = None
    avg_power: float | None = None
    is_interval: bool = False
    total_ascent_m: float | None = None
    total_descent_m: float | None = None
    # The lap's own sport, for multisport activities where it differs per leg; None on laps
    # saved before this existed and on custom splits, which fall back to the activity's sport.
    sport: str | None = None
    # Seconds within the lap spent paused (stopped, or not recording) — computed laps only;
    # their speed, HR and power are over the moving rest.
    paused_s: float = 0.0
    # How the lap is shown instead of its number, e.g. physical laps' "in"/"out" for the
    # lead-in and way back around the numbered loops; None shows lap_index.
    label: str | None = None


@dataclass
class RecordPoint:
    timestamp_utc: datetime
    distance_m: float | None
    heart_rate: int | None = None
    power: float | None = None
    speed_mps: float | None = None
    lat: float | None = None
    lon: float | None = None
    altitude_m: float | None = None
    # Cadence: steps per minute on foot (both legs), revolutions per minute on the bike.
    cadence: float | None = None
    # Running dynamics (HRM-Pro / watch): ground contact time, vertical oscillation, vertical
    # ratio (oscillation / step length) and step length.
    stance_time_ms: float | None = None
    vertical_oscillation_mm: float | None = None
    vertical_ratio_pct: float | None = None
    step_length_mm: float | None = None
    # Treadmill incline in % from an incline sensor's Connect IQ field (NPE Runn's
    # "inclineRunn"); None elsewhere.
    incline_pct: float | None = None
    # Power by source, when the recording says where its power came from (see power.py):
    # the bike's own power meter (pedals / crank / spider) and the smart trainer. `power` is
    # the activity's main channel, which is one of the two (the meter, when there is one).
    power_meter: float | None = None
    power_trainer: float | None = None
    # The same power meter as a second recording read it — the riding app's, when both the
    # bike computer and the app took power from the meter (merged rides; see dedupe).
    power_meter_app: float | None = None
    # Cycling dynamics from the power meter: left leg's share of the total in % (dual-sided
    # meters only), platform centre offset per pedal in mm, and the power phase (the crank arc
    # producing positive power) and its peak, as start / end crank angles in degrees.
    balance_left_pct: float | None = None
    pco_left_mm: float | None = None
    pco_right_mm: float | None = None
    phase_left_start: float | None = None
    phase_left_end: float | None = None
    phase_right_start: float | None = None
    phase_right_end: float | None = None
    peak_left_start: float | None = None
    peak_left_end: float | None = None
    peak_right_start: float | None = None
    peak_right_end: float | None = None
    # 1 while riding out of the saddle (the Edge's rider-position events), 0 seated.
    standing: float | None = None
    # W' balance in kJ as the bike computer computed it (Garmin Edge's 'wprime_bal').
    wbal_kj: float | None = None


# The power-meter fields above, in order (merged, cached and interpolated like the rest).
POWER_FIELDS = (
    "power_meter", "power_trainer", "power_meter_app", "balance_left_pct", "pco_left_mm", "pco_right_mm",
    "phase_left_start", "phase_left_end", "phase_right_start", "phase_right_end",
    "peak_left_start", "peak_left_end", "peak_right_start", "peak_right_end", "standing", "wbal_kj",
)


@dataclass
class ZoneTime:
    zone_number: int
    low_boundary: float | None
    high_boundary: float | None
    seconds: float


@dataclass
class RouteSignature:
    points: list[list[float]]  # resampled [lat, lon] pairs (lists, not tuples — JSON round-trip)
    distance_m: float


@dataclass
class Route:
    route_id: str
    name: str
    sport: str
    signature: RouteSignature
    place: str | None = None


_NUMBER = r"\d+(?:\.\d+)?"
_TIME_UNIT_SECONDS = {"h": 3600, "min": 60, "m": 60, "sec": 1, "s": 1}


def parse_split_value(text: str) -> tuple[str, float]:
    """Parse a split-size input into ("distance", metres) or ("time", seconds).

    A bare number is metres ("300"); "km" is also distance ("1.5km"). Anything with a time
    unit or a colon is time: "60s", "90sec", "1m"/"1min" (m means minutes here, not metres),
    "1m30s", "1h", "1:30", "1:02:00". Raises ValueError for anything else or a non-positive
    size.
    """
    t = text.strip().lower().replace(" ", "")
    if re.fullmatch(_NUMBER, t):
        mode, value = "distance", float(t)
    elif re.fullmatch(rf"{_NUMBER}km", t):
        mode, value = "distance", float(t[:-2]) * 1000
    elif re.fullmatch(rf"{_NUMBER}(:{_NUMBER}){{1,2}}", t):
        value = 0.0
        for part in t.split(":"):
            value = value * 60 + float(part)
        mode = "time"
    elif re.fullmatch(rf"({_NUMBER}(h|min|m|sec|s))+", t):
        mode = "time"
        value = sum(
            float(amount) * _TIME_UNIT_SECONDS[unit]
            for amount, unit in re.findall(rf"({_NUMBER})(h|min|m|sec|s)", t)
        )
    else:
        raise ValueError(f"can't parse split size {text!r}")
    if value <= 0:
        raise ValueError("split size must be positive")
    return mode, value


def format_split_value(mode: str, value: float) -> str:
    return f"{value:g}m" if mode == "distance" else format_duration(value)


def format_duration(seconds: float) -> str:
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_duration_tenths(seconds: float) -> str:
    """Like format_duration, but keeping one decimal place — for interval laps and their
    phase splits, where FIT's native sub-second precision (and, for phase splits, distance
    interpolation — see fit_parser._interpolate_at_distance) actually means something: it's
    what lets a rep's phase durations visibly sum back to the rep's own duration instead of
    silently rounding away a second or two."""
    total_tenths = int(round(seconds * 10))
    whole_secs, tenths = divmod(total_tenths, 10)
    hours, rem = divmod(whole_secs, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}.{tenths}"
    return f"{minutes}:{secs:02d}.{tenths}"


def format_distance(meters: float) -> str:
    return f"{meters / 1000:.2f} km"


def format_distance_m(meters: float) -> str:
    return f"{meters:.0f} m"


def format_lap_distance(sport: str, meters: float) -> str:
    return format_distance_m(meters) if sport in PACE_SPORTS | SWIM_SPORTS else format_distance(meters)


def format_speed_or_pace(sport: str, avg_speed_mps: float | None) -> str:
    if not avg_speed_mps:
        return "–"
    if sport in SWIM_SPORTS:
        minutes, secs = divmod(int(round(100 / avg_speed_mps)), 60)
        return f"{minutes}:{secs:02d} /100m"
    if sport in PACE_SPORTS:
        pace_s_per_km = 1000 / avg_speed_mps
        minutes, secs = divmod(int(round(pace_s_per_km)), 60)
        return f"{minutes}:{secs:02d} /km"
    return f"{avg_speed_mps * 3.6:.1f} km/h"


def format_hr(hr: int | None) -> str:
    return str(hr) if hr else "–"


def format_elevation(meters: float | None) -> str:
    return "–" if meters is None else f"{meters:.0f} m"


def format_power(watts: float | None) -> str:
    return f"{watts:.0f} W" if watts else "–"
