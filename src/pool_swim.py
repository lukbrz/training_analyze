"""Reps and rests inside a pool swim's laps.

A watch only starts a new lap when the swimmer presses the lap button, so a set like
12×50m swum without pressing it is one 600m lap whose time includes every rest at the wall.
The per-length data (FIT `length` messages) still shows the set:

- with Auto Rest the watch records the wall time as an *idle* length — the lap splits there
  for certain;
- otherwise the wall time is added to the next length (it starts at the touch and ends at the
  next turn), so in a set of k-length reps every k-th length — the first after each rest — is
  several seconds longer than the rest of them. That pattern, when it's clear, splits the lap
  into reps of k lengths, the excess time of each long length becoming the rest before it.

Pure functions on plain data; fit_parser turns the result into laps."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median

# Rep distances a hidden-rest set is looked for at (a rep is a whole number of lengths, at least 2).
REP_DISTANCES_M = (50, 75, 100, 150, 200)
MIN_REPS = 4  # a hidden-rest set needs at least 3 rests to show its pattern
# A length counts as holding a rest when it's at least this much longer than the set's
# typical length (seconds, and fraction of that length's time) — a turn or breath varies less.
MIN_REST_S = 4.0
MIN_REST_FRACTION = 0.15
# Of the lengths that would follow a rest, at least this share must be long (a fixed send-off
# leaves less rest as the swimmer tires, so not all of them are)...
MIN_LONG_SHARE = 0.5
# ...and at most one of the other lengths may be — more long lengths elsewhere mean the
# pattern isn't the set's (drills, a different stroke, stops mid-pool, a longer rep).
MAX_STRAY_LENGTHS = 1
# Rests shorter than this aren't worth a row of their own; the rep keeps the time.
MIN_SHOWN_REST_S = 1.0


@dataclass
class Length:
    start: datetime  # UTC
    duration_s: float
    active: bool  # False: an idle length, i.e. rest the watch noticed (Auto Rest)


@dataclass
class Piece:
    """A rep (distance > 0) or a rest (distance 0) within a device lap."""
    start: datetime  # UTC
    duration_s: float
    distance_m: float

    @property
    def rest(self) -> bool:
        return self.distance_m == 0


def split_lap(lap_start: datetime, lap_duration_s: float, lengths: list[Length], pool_length_m: float) -> list[Piece] | None:
    """The lap as reps and rests, or None when it's one continuous swim (or can't be told).
    `lengths` are the lap's own lengths in time order. The pieces cover the lap exactly."""
    if not lengths or pool_length_m <= 0:
        return None
    lap_end = lap_start + timedelta(seconds=lap_duration_s)
    # (start, distance) boundaries: each piece runs until the next one starts.
    marks: list[tuple[datetime, float]] = []
    segment: list[Length] = []

    def close_segment() -> None:
        if segment:
            marks.extend(_segment_marks(segment, pool_length_m))
            segment.clear()

    for length in lengths:
        if length.active:
            segment.append(length)
        else:
            close_segment()
            marks.append((length.start, 0.0))
    close_segment()

    if not marks:
        return None
    marks[0] = (min(marks[0][0], lap_start), marks[0][1])
    pieces = []
    for (start, distance), (end, _) in zip(marks, marks[1:] + [(lap_end, 0.0)]):
        duration = (min(end, lap_end) - max(start, lap_start)).total_seconds()
        if duration <= 0:
            continue
        if pieces and pieces[-1].rest and distance == 0:  # idle lengths back to back
            pieces[-1].duration_s += duration
            continue
        if distance == 0 and duration < MIN_SHOWN_REST_S and pieces:
            pieces[-1].duration_s += duration
            continue
        pieces.append(Piece(max(start, lap_start), duration, distance))
    reps = [p for p in pieces if not p.rest]
    if len(reps) < 2 and len(pieces) < 2:
        return None
    if len(reps) < 2 and not any(p.rest for p in pieces[1:-1]):
        return None  # only a rest at the very start or end: nothing worth splitting
    return pieces


def _segment_marks(lengths: list[Length], pool_length_m: float) -> list[tuple[datetime, float]]:
    """Boundaries of one run of active lengths: a single swim, or reps with hidden rests."""
    k = hidden_rest_period(lengths, pool_length_m)
    if k is None:
        return [(lengths[0].start, len(lengths) * pool_length_m)]
    durations = [length.duration_s for length in lengths]
    base = _typical(durations, k)
    marks = []
    for rep in range(len(lengths) // k):
        first = lengths[rep * k]
        rest = durations[rep * k] - base if rep else 0.0
        if rest >= MIN_SHOWN_REST_S:
            marks.append((first.start, 0.0))
            marks.append((first.start + timedelta(seconds=rest), k * pool_length_m))
        else:
            marks.append((first.start, k * pool_length_m))
    return marks


def hidden_rest_period(lengths: list[Length], pool_length_m: float) -> int | None:
    """k when every k-th length (from the k-th) clearly holds a rest at the wall: the run is
    reps of k lengths. None for a continuous swim or no clear pattern."""
    durations = [length.duration_s for length in lengths]
    n = len(durations)
    best: tuple[float, int] | None = None
    for distance in REP_DISTANCES_M:
        k = round(distance / pool_length_m)
        if k < 2 or abs(k * pool_length_m - distance) > 0.5 or n % k or n // k < MIN_REPS:
            continue
        base = _typical(durations, k)
        threshold = max(MIN_REST_S, MIN_REST_FRACTION * base)
        after_rest = [durations[j] for j in range(k, n, k)]
        others = [durations[j] for j in range(n) if j % k or j == 0]
        long_share = sum(d - base >= threshold for d in after_rest) / len(after_rest)
        strays = sum(d - base >= threshold for d in others)
        if long_share >= MIN_LONG_SHARE and strays <= MAX_STRAY_LENGTHS:
            if best is None or long_share > best[0]:
                best = (long_share, k)
    return best[1] if best else None


def _typical(durations: list[float], k: int) -> float:
    """A length's time without rest: the median of the lengths that can't hold one."""
    return median(d for j, d in enumerate(durations) if j % k or j == 0)
