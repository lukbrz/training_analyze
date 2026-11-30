"""Marked laps grouped into intervals. Marked laps that follow each other directly (lap 5, 6,
7 and 8 of the same list) are one interval, and its laps are that interval's phases. On a
free run with auto-laps every 300 m or 1 km, a 1.2 km effort is four marked laps but one
interval; a progression of 2 km @ 4:20 + 2 km @ 4:10 is one interval with two phases. The
laps view, the interval summary, compare and the training export all count and show
intervals this way."""

from dataclasses import dataclass

from models import Lap

DASH = "–"


@dataclass
class Interval:
    lap: Lap  # the whole interval: the single marked lap, or its laps combined (combine())
    phases: list[Lap]  # its laps, in order (just the one lap for a single-lap interval)
    source: str = ""  # which list of laps the phases come from (see laps_session)

    @property
    def joined(self) -> bool:
        return len(self.phases) > 1


def group(marked: list[tuple[str, Lap]]) -> list[Interval]:
    """(source, lap) pairs of marked laps, in time order -> intervals: a lap whose number
    follows the previous marked lap's in the same source joins its interval."""
    runs: list[tuple[str, list[Lap]]] = []
    for source, lap in marked:
        if runs and runs[-1][0] == source and lap.lap_index == runs[-1][1][-1].lap_index + 1:
            runs[-1][1].append(lap)
        else:
            runs.append((source, [lap]))
    return [Interval(combine(laps) if len(laps) > 1 else laps[0], laps, source) for source, laps in runs]


def of_laps(laps: list[Lap]) -> list[Interval]:
    """The intervals marked among one list of laps (e.g. an activity's device laps)."""
    return group([("", lap) for lap in sorted((l for l in laps if l.is_interval), key=lambda l: l.start_time_local)])


def label(laps: list[Lap]) -> str:
    """"5" for one lap, "5–8" for laps 5 to 8 (their own labels when they have them)."""
    first, last = (laps[0].label or str(laps[0].lap_index)), (laps[-1].label or str(laps[-1].lap_index))
    return first if len(laps) == 1 else f"{first}{DASH}{last}"


def combine(laps: list[Lap]) -> Lap:
    """Consecutive laps as one: times, distances and climbs added up, speed over the moving
    time, HR and power averaged by duration. Numbered like its first lap and labelled
    "5–8"; marked."""
    duration = sum(lap.duration_s for lap in laps)
    distance = sum(lap.distance_m for lap in laps)
    moving = sum(
        lap.distance_m / lap.avg_speed_mps if lap.avg_speed_mps else max(lap.duration_s - lap.paused_s, 0.0)
        for lap in laps
    )

    def weighted(attr: str) -> float | None:
        samples = [(getattr(lap, attr), lap.duration_s) for lap in laps if getattr(lap, attr) is not None]
        total = sum(d for _, d in samples)
        return sum(v * d for v, d in samples) / total if total else None

    def total(attr: str) -> float | None:
        values = [getattr(lap, attr) for lap in laps if getattr(lap, attr) is not None]
        return sum(values) if values else None

    hr = weighted("avg_hr")
    sports = {lap.sport for lap in laps}
    return Lap(
        lap_index=laps[0].lap_index,
        start_time_local=laps[0].start_time_local,
        duration_s=duration,
        distance_m=distance,
        avg_speed_mps=distance / moving if moving > 0 and distance else None,
        avg_hr=round(hr) if hr is not None else None,
        avg_power=weighted("avg_power"),
        is_interval=True,
        total_ascent_m=total("total_ascent_m"),
        total_descent_m=total("total_descent_m"),
        sport=sports.pop() if len(sports) == 1 else None,
        paused_s=sum(lap.paused_s for lap in laps),
        label=label(laps),
    )
