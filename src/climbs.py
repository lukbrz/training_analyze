"""Climbs: the uphill stretches of an activity, found on its elevation profile, with what
matters on a climb — gain, length, average and steepest grade, vertical speed (VAM) and
power to weight.

The profile is the record stream's altitude against distance, resampled every STEP_M and
smoothed (barometric altitude steps by a metre or so; GPS and virtual ones are noisier). A
climb runs from a low point to the top that follows it; it may dip on the way (a false flat,
a short descent) as long as the dip stays under DIP_M or DIP_SHARE of what it has climbed so
far — a bigger one ends it at the top before. Flat run-ups and summit plateaus are trimmed
off, and only climbs long, high and steep enough for the sport count (MIN_*): a bump is no
climb on a bike, but can be one on foot."""

from bisect import bisect_left
from dataclasses import dataclass

import metrics
import storage
from models import RecordPoint

STEP_M = 10.0
SMOOTH_M = 60.0  # moving-average window of the profile
DIP_M = 6.0
DIP_SHARE = 0.2
TRIM_M = 2.0  # a climb starts / ends where the profile leaves / reaches its low / top by this much
MAX_GRADE_WINDOW_M = {"cycling": 200.0, "foot": 50.0}  # steepest grade over this distance
# A climb's minimum length, gain and average grade.
MIN_LENGTH_M = {"cycling": 500.0, "foot": 150.0}
MIN_GAIN_M = {"cycling": 20.0, "foot": 10.0}
MIN_GRADE = 0.03
FOOT_SPORTS = ("running", "walking", "hiking", "trail_running")
LABEL_PREFIX = "C"


@dataclass
class Climb:
    number: int
    start_m: float  # distance into the activity
    end_m: float
    gain_m: float
    max_grade: float

    @property
    def length_m(self) -> float:
        return self.end_m - self.start_m

    @property
    def grade(self) -> float:
        return self.gain_m / self.length_m if self.length_m else 0.0

    @property
    def label(self) -> str:
        return f"{LABEL_PREFIX}{self.number}"


def kind(sport: str | None) -> str | None:
    """"cycling" or "foot" — the climb rules that apply — or None (no climbs: swims...)."""
    if sport in FOOT_SPORTS:
        return "foot"
    if sport in ("cycling", "e_biking", "mountain_biking", "gravel_cycling"):
        return "cycling"
    return None


def profile(records: list[RecordPoint]) -> tuple[list[float], list[float]]:
    """(distances, smoothed altitudes) every STEP_M along the activity; empty without
    distance and altitude."""
    points = [(r.distance_m, r.altitude_m) for r in records if r.distance_m is not None and r.altitude_m is not None]
    if len(points) < 2 or points[-1][0] - points[0][0] < STEP_M * 3:
        return [], []
    distances = [p[0] for p in points]
    xs, raw = [], []
    d = points[0][0]
    while d <= points[-1][0]:
        i = bisect_left(distances, d)
        if i == 0:
            alt = points[0][1]
        else:
            (d0, a0), (d1, a1) = points[i - 1], points[min(i, len(points) - 1)]
            alt = a0 if d1 == d0 else a0 + (a1 - a0) * (d - d0) / (d1 - d0)
        xs.append(d)
        raw.append(alt)
        d += STEP_M
    half = max(1, round(SMOOTH_M / STEP_M / 2))
    prefix = [0.0]
    for a in raw:
        prefix.append(prefix[-1] + a)
    smooth = [
        (prefix[min(len(raw), i + half + 1)] - prefix[max(0, i - half)]) / (min(len(raw), i + half + 1) - max(0, i - half))
        for i in range(len(raw))
    ]
    return xs, smooth


def find(records: list[RecordPoint], sport: str | None) -> list[Climb]:
    """The activity's climbs, in order (see the module docstring)."""
    rules = kind(sport)
    if rules is None:
        return []
    xs, alt = profile(records)
    if not xs:
        return []
    spans = []
    low = high = 0
    for i in range(1, len(alt)):
        if alt[i] >= alt[high]:
            high = i
        if alt[high] - alt[i] > max(DIP_M, DIP_SHARE * (alt[high] - alt[low])):
            spans.append((low, high))  # dipped too far: the climb (if any) topped out at `high`
            low = high = i
        elif alt[i] < alt[low]:
            low = high = i
    spans.append((low, high))

    climbs = []
    for low, high in spans:
        if high <= low:
            continue
        start = max(j for j in range(low, high + 1) if alt[j] <= alt[low] + TRIM_M)
        end = min(j for j in range(start, high + 1) if alt[j] >= alt[high] - TRIM_M)
        length, gain = xs[end] - xs[start], alt[end] - alt[start]
        if length < MIN_LENGTH_M[rules] or gain < MIN_GAIN_M[rules] or gain / length < MIN_GRADE:
            continue
        climbs.append(Climb(len(climbs) + 1, xs[start], xs[end], gain, _max_grade(xs, alt, start, end, MAX_GRADE_WINDOW_M[rules])))
    return climbs


def _max_grade(xs: list[float], alt: list[float], start: int, end: int, window_m: float) -> float:
    steps = max(1, round(window_m / STEP_M))
    if end - start <= steps:
        return (alt[end] - alt[start]) / (xs[end] - xs[start])
    return max((alt[j + steps] - alt[j]) / (xs[j + steps] - xs[j]) for j in range(start, end - steps + 1))


def stretch(records: list[RecordPoint], climb: Climb) -> list[RecordPoint]:
    """The records from a climb's start to its top."""
    return [r for r in records if r.distance_m is not None and climb.start_m <= r.distance_m <= climb.end_m]


@dataclass
class ClimbStats:
    """What a climb took: over its moving time (pauses left out)."""
    moving_s: float
    vam_m_h: float | None  # metres climbed per hour
    avg_power_w: float | None
    w_per_kg: float | None
    avg_hr: float | None
    cadence: float | None


def climb_stats(climb: Climb, records: list[RecordPoint], weight_kg: float | None, foot: bool) -> ClimbStats | None:
    part = stretch(records, climb)
    if len(part) < 2:
        return None
    stats = metrics.segment_stats(part, foot)
    moving = stats.get("moving_s") or (part[-1].timestamp_utc - part[0].timestamp_utc).total_seconds()
    power = stats.get("avg_power_w")
    return ClimbStats(
        moving, climb.gain_m / moving * 3600 if moving > 0 else None, power,
        power / weight_kg if power and weight_kg else None, stats.get("avg_hr"), stats.get("cadence"),
    )


def summary(climbs: list[Climb]) -> str:
    if not climbs:
        return "none found"
    gain = sum(c.gain_m for c in climbs)
    return f"{len(climbs)} climb{'s' if len(climbs) != 1 else ''}, {gain:.0f} m up"


def weight_on(day: str) -> float | None:
    """The athlete's weight on a day (YYYY-MM-DD): the latest weigh-in up to it."""
    history = (storage.load_athlete().get("history") or {}).get("weight_kg", {})
    dates = [d for d in history if d <= day]
    return history[max(dates)] if dates else None
