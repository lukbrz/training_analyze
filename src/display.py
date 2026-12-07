"""Presentation helpers shared by every front end: they turn models into the exact strings
and values the screens show (table rows, summary lines, histogram bins), so the Textual TUI
and the GUIs render the same content. Plain Python — no UI toolkit imports here."""

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import fit_parser
import notes
import power
import services
import settings
import training_load
from models import (
    SWIM_SPORTS,
    ActivitySummary,
    Lap,
    format_distance,
    format_duration,
    format_duration_tenths,
    format_elevation,
    format_hr,
    format_lap_distance,
    format_power,
    format_speed_or_pace,
)

def tsv(columns, rows) -> str:
    """Rows as tab-separated text (header first), which pastes into a spreadsheet as cells.
    Used by every front end's "copy table"."""
    return "\n".join(["\t".join(columns), *("\t".join(str(v).strip() for v in row) for row in rows)])


# --- Activities -----------------------------------------------------------------

ACTIVITY_COLUMNS = (
    "Date", "Activity", "Sport", "Duration", "Distance", "Pace/Speed", "Avg HR", "Avg Power", "Route"
)
ACTIVITY_DURATION_COLUMN = 3


def activities_status(shown: int, listed: int, hidden: int, period_days: int = 0) -> str:
    """The activity list's status line: shown under the sport filter, of those listed (in
    the period, when one is chosen), plus how many hidden sports' activities settings
    leave out."""
    period = f" in the last {period_days} days" if period_days else ""
    text = f"{shown} activities{period or ' synced'}" if shown == listed else f"{shown} of {listed} activities{period}"
    return text + (f" ({hidden} of hidden sports not listed)" if hidden else "")


def activity_row(activity: ActivitySummary, route_name: str) -> tuple[str, ...]:
    return (
        activity.start_time_local.replace("T", " ")[:16],
        activity.name,
        activity.sport,
        format_duration(activity.duration_s),
        format_distance(activity.distance_m),
        format_speed_or_pace(activity.sport, activity.avg_speed_mps),
        format_hr(activity.avg_hr),
        format_power(activity.avg_power),
        route_name,
    )


LEG_NAMES = {"swimming": "Swim", "cycling": "Bike", "running": "Run", "transition": "Trans"}


def common_sport(laps: list[Lap], fallback: str) -> str:
    """The sport all `laps` share (multisport laps carry their own), else `fallback`."""
    sports = {lap.sport for lap in laps}
    return sports.pop() if len(sports) == 1 and None not in sports else fallback


def legs(laps: list[Lap]) -> list[tuple[str, Lap]]:
    """A multisport activity's legs (Swim, T1, Bike, T2, Run, ...): consecutive device laps of
    the same sport aggregated into one Lap each, labelled for display."""
    groups: list[list[Lap]] = []
    for lap in laps:
        if groups and groups[-1][0].sport == lap.sport:
            groups[-1].append(lap)
        else:
            groups.append([lap])

    def weighted(attr: str, group: list[Lap]) -> float | None:
        samples = [(getattr(l, attr), l.duration_s) for l in group if getattr(l, attr) is not None]
        total = sum(d for _, d in samples)
        return sum(v * d for v, d in samples) / total if total else None

    result = []
    transitions = 0
    for group in groups:
        sport = group[0].sport or "other"
        if sport == "transition":
            transitions += 1
            name = f"T{transitions}"
        else:
            name = LEG_NAMES.get(sport, sport.replace("_", " ").title())
        duration = sum(l.duration_s for l in group)
        distance = sum(l.distance_m for l in group)
        hr = weighted("avg_hr", group)
        ascents = [l.total_ascent_m for l in group if l.total_ascent_m is not None]
        result.append((name, Lap(
            lap_index=group[0].lap_index,
            start_time_local=group[0].start_time_local,
            duration_s=duration,
            distance_m=distance,
            avg_speed_mps=distance / duration if duration else None,
            avg_hr=round(hr) if hr is not None else None,
            avg_power=weighted("avg_power", group),
            total_ascent_m=sum(ascents) if ascents else None,
            sport=sport,
        )))
    return result


def activity_summary_text(activity: ActivitySummary, device_laps: list[Lap]) -> str:
    """The laps screen's header: totals, plus one line per leg for multisport."""
    a = activity
    text = (
        f"{a.name}  |  {a.start_time_local}  |  {a.sport}\n"
        f"Duration: {format_duration(a.duration_s)}   "
        f"Distance: {format_distance(a.distance_m)}   "
        f"Avg: {format_speed_or_pace(a.sport, a.avg_speed_mps)}   "
        f"Avg HR: {format_hr(a.avg_hr)}   Avg Power: {format_power(a.avg_power)}"
    )
    if a.sport == fit_parser.MULTISPORT:
        for name, leg in legs(device_laps):
            distance = (
                format_lap_distance(leg.sport, leg.distance_m) if leg.sport in SWIM_SPORTS
                else format_distance(leg.distance_m)
            )
            text += (
                f"\n  {name:<5} {format_duration(leg.duration_s):>8}  {distance:>9}  "
                f"{format_speed_or_pace(leg.sport, leg.avg_speed_mps):>12}  "
                f"HR {format_hr(leg.avg_hr):>3}  {format_power(leg.avg_power):>6}  "
                f"↑ {format_elevation(leg.total_ascent_m)}"
            )
    return text


# --- Laps -----------------------------------------------------------------------

LAP_COLUMNS = (
    "#", "Start", "Duration", "Total", "Distance", "Pace/Speed", "Avg HR", "Avg Power", "Ascent", "Descent", "Int"
)


def lap_columns(multisport: bool) -> tuple[str, ...]:
    return LAP_COLUMNS[:1] + ("Sport",) + LAP_COLUMNS[1:] if multisport else LAP_COLUMNS


def lap_right_aligned_columns(multisport: bool) -> set[int]:
    columns = lap_columns(multisport)
    return {columns.index("Duration"), columns.index("Total")}


def lap_row(
    lap: Lap, index_label: str, activity_sport: str, multisport: bool, precise: bool, total_s: float
) -> tuple[str, ...]:
    """One laps-table row; `total_s` is the cumulative time at the end of this lap. Interval
    laps and their phase splits (`precise`) get tenths of a second — it's the only way a
    rep's phase durations visibly sum back to the rep's own duration (see
    fit_parser._interpolate_at_distance/_interpolate_at_time)."""
    sport = lap.sport or activity_sport
    fmt = format_duration_tenths if precise else format_duration
    duration, total = fmt(lap.duration_s), fmt(total_s)
    sport_cells = (LEG_NAMES.get(sport, sport),) if multisport else ()
    return (
        index_label,
        *sport_cells,
        lap.start_time_local[11:19] if lap.start_time_local else "–",
        duration,
        total,
        format_lap_distance(sport, lap.distance_m),
        format_speed_or_pace(sport, lap.avg_speed_mps),
        format_hr(lap.avg_hr),
        format_power(lap.avg_power),
        format_elevation(lap.total_ascent_m),
        format_elevation(lap.total_descent_m),
        "✓" if lap.is_interval else "",
    )


def interval_summary_text(laps: list[Lap], activity_sport: str) -> str:
    marked = [lap for lap in laps if lap.is_interval]
    if not marked:
        return "No intervals marked (press m on a lap to mark it)"
    total_distance = sum(lap.distance_m for lap in marked)
    total_duration = sum(lap.duration_s for lap in marked)
    avg_speed = total_distance / total_duration if total_duration else None
    sport = common_sport(marked, activity_sport)

    def weighted(attr: str) -> float | None:
        samples = [(getattr(lap, attr), lap.duration_s) for lap in marked if getattr(lap, attr) is not None]
        total = sum(d for _, d in samples)
        return sum(v * d for v, d in samples) / total if total else None

    avg_hr = weighted("avg_hr")
    return (
        f"Intervals: {len(marked)}  |  Distance: {format_lap_distance(sport, total_distance)}  |  "
        f"Duration: {format_duration(total_duration)}  |  "
        f"Avg: {format_speed_or_pace(sport, avg_speed)}  |  "
        f"Avg HR: {format_hr(round(avg_hr) if avg_hr is not None else None)}  |  "
        f"Avg Power: {format_power(weighted('avg_power'))}"
    )


# --- Histograms -----------------------------------------------------------------


def histogram_bins(values: list[float], bin_width: float) -> list[tuple[float, int]]:
    """(bin_start, count) pairs covering every bin from the lowest to the highest occupied
    one, zero-count bins included — so the chart reads as a continuous distribution instead
    of skipping the gaps between whichever bins happen to have a phase in them."""
    if not values:
        return []
    counts = Counter(math.floor(v / bin_width) for v in values)
    lo, hi = min(counts), max(counts)
    return [(i * bin_width, counts.get(i, 0)) for i in range(lo, hi + 1)]


def adaptive_bin_width(values: list[float], base_width: float, max_bins: int) -> float:
    """The narrowest whole multiple of `base_width` (base_width, 2x, 3x, ...) that keeps the
    value range within `max_bins` bins — a widely-spread set of phases (e.g. mixing short and
    long reps) grows from, say, 1s to 2s to 3s bins rather than flooding the histogram with
    dozens of mostly-empty bars."""
    if not values:
        return base_width
    span = max(values) - min(values)
    width = base_width
    while span / width > max_bins:
        width += base_width
    return width


def bin_label(start: float, width: float, base_width: float, edge_fmt) -> str:
    """A bin's x-axis label: just its (formatted) start when the bin is its original,
    unwidened size, or a "start-end" range once `adaptive_bin_width` has widened it —
    a single edge value would otherwise misread as the whole bin's worth of phases having
    that exact value."""
    if width <= base_width:
        return edge_fmt(start)
    return f"{edge_fmt(start)}-{edge_fmt(start + width)}"


MAX_HISTOGRAM_BINS = 12
# Below this many values, every value gets a regular bin (outlier fences need a real spread).
MIN_VALUES_FOR_OUTLIER_BINS = 8


@dataclass
class HistogramBar:
    label: str
    count: int
    outlier: bool = False  # an edge bar collecting values beyond the Tukey fences


def _tukey_fences(values: list[float]) -> tuple[float, float]:
    """The usual box-plot fences, Q1 - 1.5*IQR .. Q3 + 1.5*IQR, clamped to the data. Values
    beyond them — e.g. a 100 m split that includes an aid-station stop — are what stretch a
    histogram until every normal value lands in one or two bars."""
    ordered = sorted(values)
    if len(ordered) < MIN_VALUES_FOR_OUTLIER_BINS:
        return ordered[0], ordered[-1]

    def quantile(q: float) -> float:
        position = q * (len(ordered) - 1)
        low = int(position)
        high = min(low + 1, len(ordered) - 1)
        return ordered[low] + (ordered[high] - ordered[low]) * (position - low)

    q1, q3 = quantile(0.25), quantile(0.75)
    iqr = q3 - q1
    return max(ordered[0], q1 - 1.5 * iqr), min(ordered[-1], q3 + 1.5 * iqr)


def robust_histogram(values: list[float], base_width: float, edge_fmt) -> tuple[float, list[HistogramBar]]:
    """(bin width, bars): up to MAX_HISTOGRAM_BINS regular bars spanning the bulk of the
    values (inside the Tukey fences), plus "<x" / "≥y" edge bars counting the outliers, so a
    few extreme values can't flatten the rest of the distribution. Edge bars are only used
    when the outliers would otherwise force wider bins."""
    if not values:
        return base_width, []
    low, high = _tukey_fences(values)
    width = adaptive_bin_width([low, high], base_width, MAX_HISTOGRAM_BINS)
    if adaptive_bin_width(values, base_width, MAX_HISTOGRAM_BINS) == width:
        # Every value already fits at this resolution: nothing to gain from edge bars, and
        # a genuinely slow rep shouldn't be lumped in with pauses.
        low, high = min(values), max(values)
    first, last = math.floor(low / width), math.floor(high / width)
    counts = Counter(math.floor(v / width) for v in values)
    below = sum(n for i, n in counts.items() if i < first)
    above = sum(n for i, n in counts.items() if i > last)
    bars = [HistogramBar(f"<{edge_fmt(first * width)}", below, True)] if below else []
    bars += [HistogramBar(bin_label(i * width, width, base_width, edge_fmt), counts.get(i, 0)) for i in range(first, last + 1)]
    if above:
        bars.append(HistogramBar(f"≥{edge_fmt((last + 1) * width)}", above, True))
    return width, bars


def histograms_tsv(histograms: dict[str, list[HistogramBar]]) -> str:
    """Histogram data as tab-separated text, for every front end's "copy"."""
    return tsv(("Chart", "Bin", "Phases"), [(title, bar.label, bar.count) for title, bars in histograms.items() for bar in bars])


def count_tick_step(top: int, max_ticks: int = 6) -> int:
    """A "nice" whole-number step (1, 2, 5, 10, 20, 25, 50, 100, ...) giving at most
    `max_ticks` intervals on a count axis: counts are integers, so ticks must be too."""
    magnitude = 1
    while True:
        for factor in (1, 2, 2.5, 5):
            step = factor * magnitude
            if step == int(step) and top / step <= max_ticks:
                return int(step)
        magnitude *= 10


def phase_histograms(phases: list[Lap], activity_sport: str) -> list[tuple[str, list[HistogramBar]]]:
    """The three phase histograms (duration, pace/speed, power) as (title, bars)."""
    sport = common_sport(phases, activity_sport)

    def build(values, base_width, edge_fmt, unit_suffix, title):
        width, bars = robust_histogram(values, base_width, edge_fmt)
        outliers = sum(b.count for b in bars if b.outlier)
        note = f", {outliers} outlier{'s' if outliers != 1 else ''} in edge bars" if outliers else ""
        return f"{title} ({int(width)}{unit_suffix} bins{note})", bars

    out = [build([p.duration_s for p in phases], 1.0, lambda v: f"{int(round(v))}s", "s", "Duration histogram")]
    if sport in SWIM_SPORTS:
        out.append(build([100 / p.avg_speed_mps for p in phases if p.avg_speed_mps], 5.0, format_duration, "s/100m", "Pace histogram"))
    elif sport in ("running", "walking", "hiking"):
        out.append(build([1000 / p.avg_speed_mps for p in phases if p.avg_speed_mps], 5.0, format_duration, "s/km", "Pace histogram"))
    else:
        out.append(build([p.avg_speed_mps * 3.6 for p in phases if p.avg_speed_mps], 1.0, lambda v: f"{v:.0f} km/h", " km/h", "Speed histogram"))
    out.append(build([p.avg_power for p in phases if p.avg_power is not None], 5.0, lambda v: f"{int(round(v))}W", "W", "Power histogram"))
    return out


# --- Training week --------------------------------------------------------------


# TSS values are estimates, so they're shown rounded to this step; CTL/ATL/TSB move by about
# a point a day, so they're shown as whole numbers (coarser rounding would hide the trend).
TSS_ROUNDING = 5


def round_tss(value: float) -> int:
    return int(round(value / TSS_ROUNDING) * TSS_ROUNDING)


def format_pmc_point(label: str, point) -> str:
    if point is None:
        return f"{label}: –"
    return f"{label}: CTL {round(point.ctl)}  ATL {round(point.atl)}  TSB {round(point.tsb):+d}"


def tss_how(item: training_load.WeekItem) -> str:
    """The "How estimated" column: the method for completed activities, the plan's estimate
    for planned workouts."""
    parts = [item.method] if item.method else []
    if item.planned_tss is not None:
        plan = f"≈ plan {round_tss(item.planned_tss)}"
        if item.plan_assumed:
            plan += " (lap-button steps assumed)"
        parts.append(plan)
    return "; ".join(parts)


def format_thresholds(th: training_load.Thresholds) -> str:
    parts = []
    if th.ftp_cycling_w:
        parts.append(f"FTP {th.ftp_cycling_w:.0f} W")
    if th.ftp_running_w:
        parts.append(f"run threshold {th.ftp_running_w:.0f} W")
    if th.lthr_running or th.lthr_cycling:
        parts.append(
            f"LTHR run {format_hr(th.lthr_running and round(th.lthr_running))} / "
            f"bike {format_hr(th.lthr_cycling and round(th.lthr_cycling))}"
        )
    if th.threshold_speed_running_mps:
        parts.append(f"threshold pace {format_speed_or_pace('running', th.threshold_speed_running_mps)}")
    return "Thresholds: " + (" · ".join(parts) if parts else "none yet (press r)")


# status -> (label shown, colour name understood by both Rich and the GUIs' palettes)
WEEK_STATUS_STYLES = {
    "done (planned)": ("✓ done", "green"),
    "unplanned": ("✓ extra", "cyan"),
    "planned": ("planned", ""),
    "missed": ("✗ missed", "red"),
}
WEEK_COLUMNS = ("Day", "Date", "Status", "Sport", "Workout", "Duration", "Distance", "TSS", "How estimated")


def week_item_cells(item: training_load.WeekItem, today: date) -> tuple[tuple[str, ...], str]:
    """One week-view row as display values, plus its colour ("" for default) — today's rows
    are additionally bold in the TUI."""
    status, color = WEEK_STATUS_STYLES.get(item.status, (item.status, ""))
    return (
        item.day.strftime("%a"),
        item.day.strftime("%d.%m"),
        status,
        item.sport,
        week_item_title(item) + notes.marker(notes.item_note(item)),
        format_duration(item.duration_s) if item.duration_s else "–",
        format_lap_distance(item.sport, item.distance_m) if item.distance_m else "–",
        str(round_tss(item.tss)),
        tss_how(item),
    ), color


def week_item_title(item: training_load.WeekItem) -> str:
    """The Workout column; a row pairing a plan with an activity also names the plan when
    that adds something — the activity's name doesn't already contain it (Garmin names an
    activity after its workout, prefixed with the place), or it was planned for another day."""
    same_day = item.plan_day is None or item.plan_day == item.day
    if not item.plan_title or item.plan_title.casefold() in item.title.casefold() and same_day:
        return item.title
    day = f" ({item.plan_day:%a})" if item.plan_day and item.plan_day != item.day else ""
    return f"{item.title}  ← {item.plan_title}{day}"


def week_item_choice(item: training_load.WeekItem) -> str:
    """One line describing a week row, for pick-one dialogs (link to...)."""
    status = WEEK_STATUS_STYLES.get(item.status, (item.status, ""))[0]
    duration = f" · {format_duration(item.duration_s)}" if item.duration_s else ""
    return f"{item.day:%a %d.%m} · {status} · {item.sport} · {item.title}{duration}"


def week_day_choice(day: date, items: list[training_load.WeekItem]) -> str:
    """One move-to target: the day and what's already on it."""
    on_day = [i.title for i in items if i.day == day]
    return f"{day:%a %d.%m}" + (f"  —  {', '.join(on_day)}" if on_day else "")


def week_title(start: date) -> str:
    end = start + timedelta(days=6)
    return f"Week {start.isocalendar().week}: {start:%d.%m} – {end:%d.%m.%Y}"


def week_summary_text(view: services.TrainingWeekView) -> str:
    w = view.week
    projected = view.week_end_point and view.week_end_point.day > date.today()
    done, remaining = round_tss(w.done_tss), round_tss(w.remaining_tss)
    return (
        f"TSS  done {done}  ·  remaining {remaining}  ·  missed {round_tss(w.missed_tss)}  ·  "
        f"week total {done + remaining}\n"
        f"{format_pmc_point('Today', view.today_point)}\n"
        f"{format_pmc_point('Week end (projected)' if projected else 'Week end', view.week_end_point)}\n"
        f"{week_metrics_text(view.load_metrics)}\n"
        f"{format_thresholds(view.thresholds)}"
    )


# --- Strength sets ----------------------------------------------------------------

SET_COLUMNS = ("#", "Exercise", "Reps", "Weight", "Volume", "Time", "Rest after")


def exercise_name(s: dict) -> str:
    name = s.get("exercise") or s.get("category") or "unknown"
    return name.replace("_", " ").capitalize()


def _kg(value: float | None) -> str:
    return f"{value:g} kg" if value else "–"


def strength_rows(sets: list[dict]) -> list[tuple[str, ...]]:
    """One row per active set, with the rest that follows it."""
    rows = []
    for i, s in enumerate(sets):
        if s.get("type") != "active":
            continue
        rest = sets[i + 1] if i + 1 < len(sets) and sets[i + 1].get("type") == "rest" else None
        reps, kg = s.get("reps"), s.get("weight_kg")
        rows.append((
            str(len(rows) + 1),
            exercise_name(s),
            str(reps) if reps else "–",
            _kg(kg),
            _kg(reps * kg) if reps and kg else "–",
            format_duration(s.get("duration_s") or 0),
            format_duration(rest["duration_s"]) if rest and rest.get("duration_s") else "–",
        ))
    return rows


def strength_summary(sets: list[dict]) -> str:
    """Totals and one line per exercise ("3 x 10 @ 16 kg"), in the order first done."""
    active = [s for s in sets if s.get("type") == "active"]
    if not active:
        return "No sets recorded for this activity"
    reps = sum(s.get("reps") or 0 for s in active)
    volume = sum((s.get("reps") or 0) * (s.get("weight_kg") or 0) for s in active)
    work = sum(s.get("duration_s") or 0 for s in active)
    rest = sum(s.get("duration_s") or 0 for s in sets if s.get("type") == "rest")
    lines = [
        f"Sets: {len(active)}  |  Reps: {reps}  |  Volume: {volume:g} kg  |  "
        f"Work: {format_duration(work)}  |  Rest: {format_duration(rest)}"
    ]
    by_exercise: dict[str, list[dict]] = {}
    for s in active:
        by_exercise.setdefault(exercise_name(s), []).append(s)
    for name, group in by_exercise.items():
        parts = [
            f"{s['reps']}" + (f" @ {s['weight_kg']:g} kg" if s.get("weight_kg") else "") if s.get("reps")
            else format_duration(s.get("duration_s") or 0)
            for s in group
        ]
        lines.append(f"  {name}: " + ", ".join(parts))
    return "\n".join(lines)


# --- Zones, routes ------------------------------------------------

ZONE_COLUMNS = ("#", "Range", "Time", "%")


def zone_rows(zones) -> list[tuple[str, ...]]:
    if not zones:
        return [("–", "Couldn't parse zone data", "–", "–")]
    total = sum(zone.seconds for zone in zones) or 1.0
    rows = []
    for zone in sorted(zones, key=lambda z: z.zone_number):
        if zone.low_boundary is not None and zone.high_boundary is not None:
            zone_range = f"{zone.low_boundary:.0f}–{zone.high_boundary:.0f}"
        elif zone.low_boundary is not None:
            zone_range = f"{zone.low_boundary:.0f}+"
        else:
            zone_range = "–"
        rows.append((str(zone.zone_number), zone_range, format_duration(zone.seconds), f"{zone.seconds / total * 100:.0f}%"))
    return rows


ROUTE_COLUMNS = ("Name", "Sport", "Region", "Activities", "Distance")
ALL_ROUTES = "__all__"
PLATFORM_PREFIX = "platform:"


def grouped_routes(routes, activities: list[ActivitySummary]) -> list[tuple]:
    """[(route, activity count)] for routes with 2+ activities (a route done once isn't worth
    tracking yet), most-used first."""
    counts: dict[str, int] = {}
    for activity in activities:
        if activity.route_id:
            counts[activity.route_id] = counts.get(activity.route_id, 0) + 1
    grouped = [r for r in routes if counts.get(r.route_id, 0) >= 2]
    return [(r, counts[r.route_id]) for r in sorted(grouped, key=lambda r: (-counts[r.route_id], r.name))]


def route_row(route, count: int, region: str = "") -> tuple[str, ...]:
    return (route.name, route.sport, region or route.place or "–", str(count), format_distance(route.signature.distance_m))


def route_discipline(route) -> str:
    return settings.sport_group(route.sport)


def route_filter_options(listed: list[tuple]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(discipline, region) choices for the Routes screen's filters, as (value, label) with
    how many routes each holds; `listed`: services.listed_routes()."""
    disciplines: dict[str, int] = {}
    regions: dict[str, int] = {}
    platforms: dict[str, int] = {}
    for route, _, region in listed:
        disciplines[route_discipline(route)] = disciplines.get(route_discipline(route), 0) + 1
        regions[region] = regions.get(region, 0) + 1
        platform = region.split(" · ")[0]
        platforms[platform] = platforms.get(platform, 0) + 1
    region_options = []
    for platform in sorted(platforms):
        # A whole platform first ("Zwift · all"), then its worlds / places.
        region_options.append((PLATFORM_PREFIX + platform, f"{platform} · all ({platforms[platform]})"))
        region_options += [(r, f"{r} ({n})") for r, n in sorted(regions.items()) if r.split(" · ")[0] == platform]
    return (
        [(ALL_ROUTES, "All disciplines")] + [(d, f"{d} ({n})") for d, n in sorted(disciplines.items())],
        [(ALL_ROUTES, "All regions")] + region_options,
    )


def filter_routes(listed: list[tuple], discipline: str, region: str) -> list[tuple]:
    return [
        item for item in listed
        if (discipline == ALL_ROUTES or route_discipline(item[0]) == discipline)
        and (region == ALL_ROUTES or item[2] == region
             or (region.startswith(PLATFORM_PREFIX) and item[2].split(" · ")[0] == region[len(PLATFORM_PREFIX):]))
    ]


# --- Structured stats for the graphical front ends (stat tiles) -----------------


@dataclass
class Stat:
    label: str
    value: str
    unit: str = ""
    color: str = ""  # palette name: green, red, yellow, cyan, magenta, accent, orange ("" = default)
    hint: str = ""


def _split_unit(text: str) -> tuple[str, str]:
    """"5:21 /km" -> ("5:21", "/km"), "137" -> ("137", "")."""
    value, _, unit = text.partition(" ")
    return value, unit


def activity_stats(activity: ActivitySummary) -> list[Stat]:
    pace = _split_unit(format_speed_or_pace(activity.sport, activity.avg_speed_mps))
    distance = _split_unit(format_distance(activity.distance_m))
    stats = [
        Stat("Duration", format_duration(activity.duration_s)),
        Stat("Distance", *distance),
        Stat("Pace" if activity.sport in ("running", "walking", "hiking") or activity.sport in SWIM_SPORTS else "Speed", *pace),
        Stat("Avg HR", format_hr(activity.avg_hr), "bpm" if activity.avg_hr else "", "red" if activity.avg_hr else ""),
        Stat("Avg power", *_split_unit(format_power(activity.avg_power)), "magenta" if activity.avg_power else ""),
    ]
    if activity.total_ascent_m:
        stats.append(Stat("Ascent", f"{activity.total_ascent_m:.0f}", "m", "yellow"))
    return stats


def leg_stats(device_laps: list[Lap]) -> list[tuple[str, str, list[Stat]]]:
    """Per-leg stats of a multisport activity: [(leg name, sport, stats)]."""
    out = []
    for name, leg in legs(device_laps):
        distance = format_lap_distance(leg.sport, leg.distance_m) if leg.sport in SWIM_SPORTS else format_distance(leg.distance_m)
        stats = [
            Stat("Time", format_duration(leg.duration_s)),
            Stat("Distance", *_split_unit(distance)),
            Stat("Pace/Speed", *_split_unit(format_speed_or_pace(leg.sport, leg.avg_speed_mps))),
            Stat("HR", format_hr(leg.avg_hr), "bpm" if leg.avg_hr else "", "red" if leg.avg_hr else ""),
        ]
        if leg.avg_power:
            stats.append(Stat("Power", *_split_unit(format_power(leg.avg_power)), "magenta"))
        out.append((name, leg.sport, stats))
    return out


def interval_stats(laps: list[Lap], activity_sport: str) -> list[Stat]:
    marked = [lap for lap in laps if lap.is_interval]
    if not marked:
        return []
    total_distance = sum(lap.distance_m for lap in marked)
    total_duration = sum(lap.duration_s for lap in marked)
    sport = common_sport(marked, activity_sport)

    def weighted(attr: str) -> float | None:
        samples = [(getattr(lap, attr), lap.duration_s) for lap in marked if getattr(lap, attr) is not None]
        total = sum(d for _, d in samples)
        return sum(v * d for v, d in samples) / total if total else None

    hr, power = weighted("avg_hr"), weighted("avg_power")
    return [
        Stat("Intervals", str(len(marked)), "", "accent"),
        Stat("Distance", *_split_unit(format_lap_distance(sport, total_distance))),
        Stat("Time", format_duration(total_duration)),
        Stat("Avg", *_split_unit(format_speed_or_pace(sport, total_distance / total_duration if total_duration else None)), "green"),
        Stat("Avg HR", format_hr(round(hr) if hr is not None else None), "bpm" if hr else "", "red" if hr else ""),
        Stat("Avg power", *_split_unit(format_power(power)), "magenta" if power else ""),
    ]


def form_color(tsb: float) -> tuple[str, str]:
    """(colour, wording) for a TSB value, along the usual Performance Management Chart bands."""
    if tsb > 15:
        return "cyan", "very fresh"
    if tsb > 5:
        return "green", "fresh"
    if tsb >= -10:
        return "", "neutral"
    if tsb >= -30:
        return "yellow", "productive load"
    return "red", "overreaching risk"


def week_load_stats(view: services.TrainingWeekView) -> list[Stat]:
    """CTL / ATL / TSB tiles: today's value, with the week-end projection as a hint."""
    today, end = view.today_point, view.week_end_point
    projected = end is not None and end.day > date.today()
    end_label = "week end (plan)" if projected else "week end"

    def hint(value) -> str:
        return f"→ {round(value):+d} {end_label}" if value is not None else ""

    if today is None:
        return [Stat("Fitness (CTL)", "–"), Stat("Fatigue (ATL)", "–"), Stat("Form (TSB)", "–")]
    color, wording = form_color(today.tsb)
    return [
        Stat("Fitness (CTL)", str(round(today.ctl)), "", "accent", f"→ {round(end.ctl)} {end_label}" if end else ""),
        Stat("Fatigue (ATL)", str(round(today.atl)), "", "magenta", f"→ {round(end.atl)} {end_label}" if end else ""),
        Stat("Form (TSB)", f"{round(today.tsb):+d}", wording, color, hint(end.tsb if end else None)),
    ]


def _metric(value: float | None, fmt: str) -> str:
    return "–" if value is None else format(value, fmt)


def week_metric_stats(m) -> list[Stat]:
    """Ramp rate / ACWR / monotony / strain tiles (see metrics.WeekMetrics), coloured where
    the value is past the usual caution line."""
    acwr_color = "" if m.acwr is None else "red" if m.acwr > 1.5 else "yellow" if m.acwr > 1.3 else "green" if m.acwr >= 0.8 else ""
    return [
        Stat("Ramp rate", _metric(m.ramp_rate, "+.1f"), "CTL/week", "yellow" if (m.ramp_rate or 0) > 8 else "", "≤ 5-8 is sustainable"),
        Stat("ACWR", _metric(m.acwr, ".2f"), "ATL/CTL", acwr_color, "0.8-1.3 sweet spot"),
        Stat("Monotony", _metric(m.monotony, ".1f"), "", "yellow" if (m.monotony or 0) > 2 else "", "> 2: too little variation"),
        Stat("Strain", _metric(m.strain, ".0f"), "", "", "weekly TSS x monotony"),
    ]


def week_metrics_text(m) -> str:
    return "  ·  ".join(f"{s.label} {s.value}{(' ' + s.unit) if s.unit and s.value != '–' else ''}" for s in week_metric_stats(m))


def pause_stat(pauses: list[tuple[datetime, float]], elapsed_s: float, utc_offset) -> Stat | None:
    """Moving time, with the pauses (fit_parser.pauses) as its hint; None without pauses."""
    if not pauses:
        return None
    paused = sum(s for _, s in pauses)
    where = ", ".join(f"{format_duration(s)} at {(t + utc_offset):%H:%M}" for t, s in pauses[:3])
    more = f" +{len(pauses) - 3} more" if len(pauses) > 3 else ""
    return Stat("Moving time", format_duration(elapsed_s - paused), "", "accent", f"paused {where}{more}")


def incline_stat(records) -> Stat | None:
    """A treadmill run's incline (from an incline sensor, see fit_parser._incline): average
    over the moving records, with the range and the climb it adds up to; None without one."""
    inclines = [r.incline_pct for r in records if r.incline_pct is not None]
    if not inclines:
        return None
    altitudes = [r.altitude_m for r in records if r.altitude_m is not None]
    climbed = f" · climbed {altitudes[-1] - altitudes[0]:.0f} m" if altitudes else ""
    return Stat("Incline", f"{sum(inclines) / len(inclines):.1f}", "%", "yellow",
                f"{min(inclines):g}–{max(inclines):g}% on the treadmill{climbed}")


def activity_metric_stats(m, pause: Stat | None = None, incline: Stat | None = None, power: list[Stat] = ()) -> list[Stat]:
    """Moving time (when paused) / treadmill incline / power (power_stats) / efficiency
    factor / aerobic decoupling tiles (see metrics.ActivityMetrics); empty when none applies."""
    stats = [s for s in (pause, incline) if s] + list(power)
    if m.efficiency_factor is not None:
        stats.append(Stat("Efficiency factor", f"{m.efficiency_factor:.2f}", m.ef_basis, "accent", "output per heartbeat"))
    if m.decoupling_pct is not None:
        color = "green" if m.decoupling_pct < 5 else "yellow" if m.decoupling_pct < 10 else "red"
        stats.append(Stat("Aerobic decoupling", f"{m.decoupling_pct:+.1f}", "%", color, "< 5% on steady sessions: good endurance"))
    return stats


def activity_metrics_text(m, pause: Stat | None = None, incline: Stat | None = None, power: list[Stat] = ()) -> str:
    return "  |  ".join(
        f"{s.label}: {s.value} {s.unit}".rstrip() + (f" ({s.hint})" if s is pause or s is incline else "")
        for s in activity_metric_stats(m, pause, incline, power)
    )


# --- Power (see power.py) -------------------------------------------------------------------

POWER_METRIC_COLUMNS = ("Metric", "Value", "Note")
PEAK_COLUMNS = ("Duration", "Power", "W/kg", "% FTP")
# Comparison tables; the two channels' columns are named by the comparison (Comparison.names).
PEAK_COMPARE_COLUMNS = ("Metric", "{0}", "{1}", "Δ W", "Δ %")
BAND_COLUMNS = ("Intensity", "Time", "{0}", "{1}", "Δ W", "Δ %")
LAP_POWER_COLUMNS = ("Lap", "Time", "{0}", "{1}", "Δ W", "Δ %")


def _named(columns: tuple[str, ...], c) -> tuple[str, ...]:
    return tuple(name.format(*c.names) for name in columns)


@dataclass
class Table:
    title: str
    columns: tuple[str, ...]
    rows: list[tuple[str, ...]]


def _w(watts: float | None) -> str:
    return f"{watts:.0f} W" if watts is not None else "–"


def _angle_span(span) -> str:
    return f"{span[0]:.0f}°→{span[1]:.0f}° ({power.arc(span):.0f}°)" if span else "–"


def power_stats(rep) -> list[Stat]:
    """The ride's headline power tiles: NP, TSS, work, W/kg and — with both sources — the
    trainer against the power meter, or the app's recording of the meter against Garmin's."""
    if rep is None:
        return []
    m = rep.main
    stats = []
    if m.np_w:
        parts = [f"IF {m.intensity:.2f}" if m.intensity else "", f"VI {m.vi:.2f}" if m.vi else ""]
        stats.append(Stat("Normalized power", f"{m.np_w:.0f}", "W", "magenta", " · ".join(p for p in parts if p)))
    if m.tss is not None:
        source = f" · {rep.source}" if rep.source != "unknown" else ""
        stats.append(Stat("TSS (power)", f"{m.tss:.0f}", "", "accent", f"FTP {m.ftp:.0f} W{source}"))
    stats.append(Stat("Work", f"{m.work_kj:.0f}", "kJ", "", f"avg {m.avg_w:.0f} W moving"))
    if m.weight_kg:
        stats.append(Stat("W/kg", f"{m.per_kg(m.np_w or m.avg_w):.2f}", "NP" if m.np_w else "avg", "",
                          f"{m.weight_kg:.1f} kg · 20 min {m.per_kg(m.peaks[1200]):.2f}" if 1200 in m.peaks else f"{m.weight_kg:.1f} kg"))
    c = rep.recordings
    if c is not None and not c.identical:
        dropouts = c.dropouts_ref_s + c.dropouts_other_s
        color = "green" if abs(c.diff_pct) <= power.RECORDING_AGREE_PCT and not dropouts else "yellow"
        stats.append(Stat("App vs Garmin", f"{round(c.diff_pct, 1) + 0.0:+.1f}", "%", color,
                          f"{round(c.diff_w) + 0:+d} W · " + (f"dropouts {power.format_seconds(dropouts)}" if dropouts else "no dropouts")))
    c = rep.comparison
    if c is not None and not c.identical:
        color = "green" if abs(c.diff_pct) <= 1.5 or -5 <= c.diff_pct < 0 else "yellow"
        stats.append(Stat("Trainer vs meter", f"{c.diff_pct:+.1f}", "%", color, f"{c.diff_w:+.0f} W · lag {c.lag_s} s"))
    return stats


def power_metric_rows(rep) -> list[tuple[str, str, str]]:
    m, d = rep.main, rep.dynamics
    ftp = f"FTP {m.ftp:.0f} W" if m.ftp else "no FTP known"
    rows = [
        ("Source", rep.source if rep.source != "unknown" else "not recorded",
         "metrics below use the power meter when the ride has one" if rep.source != "unknown"
         else "the recording doesn't say (merged rides from before power sources were told apart: Reprocess)"),
        ("Average power", _w(m.avg_w), f"over {format_duration(m.moving_s)} moving"),
        ("Max power", _w(m.max_w), ""),
        ("Normalized power", _w(m.np_w), "30 s rolling, 4th-power mean: what the effort cost"),
        ("Variability index", f"{m.vi:.2f}" if m.vi else "–", "NP / average: ≤ 1.05 steady, > 1.1 surgy"),
        ("Intensity factor", f"{m.intensity:.2f}" if m.intensity else "–", f"NP / {ftp}"),
        ("TSS", f"{m.tss:.0f}" if m.tss is not None else "–", "hours × IF² × 100"),
        ("Work", f"{m.work_kj:.0f} kJ", "≈ kcal burned (the body is ~20–25% efficient)"),
    ]
    if m.weight_kg:
        rows.append(("W/kg", f"{m.per_kg(m.avg_w):.2f} avg · {m.per_kg(m.np_w):.2f} NP" if m.np_w else f"{m.per_kg(m.avg_w):.2f} avg",
                     f"at {m.weight_kg:.1f} kg"))
    if m.above_ftp_s is not None:
        rows.append(("Time above FTP", format_duration(m.above_ftp_s), f"{m.above_ftp_s / m.moving_s * 100:.0f}% of moving time" if m.moving_s else ""))
    rows.append(("Coasting", f"{m.coasting_pct:.1f}%", "moving time at 0 W"))
    if rep.wbal_min_kj is not None:
        used = (rep.wbal_start_kj or 0) - rep.wbal_min_kj
        note = f"used {used:.1f} kJ ({used / rep.wbal_start_kj * 100:.0f}%) at the hardest point" if rep.wbal_start_kj else ""
        if rep.wbal_estimated:
            note += f" · estimated, CP = FTP, W′ = {power.DEFAULT_WPRIME_J / 1000:.0f} kJ"
        rows.append(("W′ balance, lowest", f"{rep.wbal_min_kj:.1f} kJ", note))
    if d.balance_left_pct is not None:
        rows.append(("L/R balance", f"{d.balance_left_pct:.0f}/{100 - d.balance_left_pct:.0f}", "left / right share of power"))
    elif d.single_sided:
        rows.append(("L/R balance", "–", "single-sided power meter (left pedal): total = left leg × 2"))
    if d.pco_left_mm is not None or d.pco_right_mm is not None:
        sides = " · ".join(f"{side} {v:+.1f} mm" for side, v in (("L", d.pco_left_mm), ("R", d.pco_right_mm)) if v is not None)
        rows.append(("Platform centre offset", sides, "where on the pedal the force goes, from its centre: ideally near 0"))
    for name, left, right in (("Power phase", d.phase_left, d.phase_right), ("Peak power phase", d.peak_left, d.peak_right)):
        if left or right:
            sides = " · ".join(f"{side} {_angle_span(v)}" for side, v in (("L", left), ("R", right)) if v)
            rows.append((name, sides, "crank arc producing power (start→end, length)" if name == "Power phase" else "arc of the highest force"))
    if d.standing_s:
        note = ""
        if d.standing_power_w is not None and d.seated_power_w is not None:
            note = f"standing {d.standing_power_w:.0f} W"
            note += f" @ {d.standing_cadence:.0f} rpm" if d.standing_cadence else ""
            note += f" · seated {d.seated_power_w:.0f} W" + (f" @ {d.seated_cadence:.0f} rpm" if d.seated_cadence else "")
        bouts = f"{d.standing_count} time{'s' if d.standing_count != 1 else ''}"
        rows.append(("Standing", f"{format_duration(d.standing_s)} ({bouts})", note))
    return rows


def power_peak_rows(rep) -> list[tuple[str, ...]]:
    m = rep.main
    return [
        (power.peak_label(s), _w(w), f"{m.per_kg(w):.2f}" if m.weight_kg else "–", f"{w / m.ftp * 100:.0f}%" if m.ftp else "–")
        for s, w in m.peaks.items()
    ]


def _delta(meter: float | None, trainer: float | None) -> tuple[str, str]:
    if meter is None or trainer is None:
        return "–", "–"
    diff = trainer - meter
    return f"{round(diff) + 0:+d}", f"{round(diff / meter * 100, 1) + 0.0:+.1f}" if meter else "–"  # (+ 0: no "-0")


def power_tables(rep) -> list[Table]:
    """The power tab's tables: key metrics, peak powers, and with both sources their
    comparison (overall, by intensity, per lap)."""
    if rep is None:
        return []
    tables = [Table("Power metrics", POWER_METRIC_COLUMNS, power_metric_rows(rep)),
              Table("Peak power", PEAK_COLUMNS, power_peak_rows(rep))]
    for c in rep.comparisons:
        tables += comparison_tables(c)
    return tables


def comparison_tables(c) -> list[Table]:
    """One comparison's tables: overall (averages, NP, peaks, work), by intensity, by lap."""
    tables = []
    rows = [("Average (paired seconds)", _w(c.meter_avg_w), _w(c.trainer_avg_w), *_delta(c.meter_avg_w, c.trainer_avg_w))]
    if c.meter and c.trainer:
        rows.append(("Normalized power", _w(c.meter.np_w), _w(c.trainer.np_w), *_delta(c.meter.np_w, c.trainer.np_w)))
        rows.append(("Max", _w(c.meter.max_w), _w(c.trainer.max_w), *_delta(c.meter.max_w, c.trainer.max_w)))
        for s in power.PEAK_DURATIONS:
            if s in c.meter.peaks and s in c.trainer.peaks:
                rows.append((f"Best {power.peak_label(s)}", _w(c.meter.peaks[s]), _w(c.trainer.peaks[s]),
                             *_delta(c.meter.peaks[s], c.trainer.peaks[s])))
        rows.append(("Work", f"{c.meter.work_kj:.0f} kJ", f"{c.trainer.work_kj:.0f} kJ", *_delta(c.meter.work_kj, c.trainer.work_kj)))
    if c.kind == "app":
        rows.append(("Dropouts", power.format_seconds(c.dropouts_ref_s), power.format_seconds(c.dropouts_other_s), "", ""))
    tables.append(Table(c.title, _named(PEAK_COMPARE_COLUMNS, c), rows))
    if c.bands:
        reference = "Garmin's" if c.kind == "app" else "power meter's"
        tables.append(Table(f"{c.title}: by intensity ({reference} 10 s average)", _named(BAND_COLUMNS, c), [
            (b.name, format_duration(b.seconds), _w(b.meter_w), _w(b.trainer_w), *_delta(b.meter_w, b.trainer_w)) for b in c.bands
        ]))
    if c.laps:
        tables.append(Table(f"{c.title}: by lap", _named(LAP_POWER_COLUMNS, c), [
            (l.label, format_duration(l.seconds), _w(l.meter_w), _w(l.trainer_w), *_delta(l.meter_w, l.trainer_w)) for l in c.laps
        ]))
    return tables


def comparison_facts(c) -> str:
    """One line of the comparison's raw figures: overlap, lag, correlation, fit, drift."""
    ref, other = (name.lower() for name in c.names)
    ref = "Garmin" if c.kind == "app" else ref
    parts = [f"{format_duration(c.seconds)} recorded by both", f"{other} lag {c.lag_s} s"]
    if c.correlation is not None:
        parts.append(f"r = {c.correlation:.3f}")
    if c.slope is not None:
        parts.append(f"{other} ≈ {c.slope:.3f} × {ref} {c.intercept:+.1f} W")
    parts.append("gap by thirds " + " / ".join(f"{t:+.1f}%" for t in c.thirds_pct))
    return " · ".join(parts)


def power_text(rep) -> str:
    """The whole power tab as plain text (terminal UI, copying)."""
    if rep is None:
        return "No power data in this activity."
    out = []
    for c in rep.comparisons:
        out.append(c.title.upper())
        out += [f"• {line}" for line in c.conclusions]
        out.append(comparison_facts(c))
        out.append("")
    for table in power_tables(rep):
        out.append(table.title.upper())
        widths = [max(len(str(x)) for x in col) for col in zip(table.columns, *table.rows)]
        for row in (table.columns, *table.rows):
            out.append("  ".join(str(v).ljust(w) for v, w in zip(row, widths)).rstrip())
        out.append("")
    return "\n".join(out).rstrip()


def week_strip_stats(view: services.TrainingWeekView) -> tuple[list[Stat], list[Stat], str]:
    """The week header's one-line strip: (fitness stats with a short "→ week end" hint
    each, load-metric stats whose hints are explanations, caption for the arrows)."""
    today, end = view.today_point, view.week_end_point
    projected = end is not None and end.day > date.today()
    load = week_load_stats(view)
    if today is not None and end is not None:
        load[0].hint = f"→ {round(end.ctl)}"
        load[1].hint = f"→ {round(end.atl)}"
        load[2].hint = f"→ {round(end.tsb):+d}"
    return load, week_metric_stats(view.load_metrics), "→ week end" + (" (plan)" if projected else "")


def week_tss_caption(view: services.TrainingWeekView) -> str:
    """One caption line for the TSS bar, with the thresholds the estimates use."""
    parts = week_tss_parts(view)
    missed = f" · {parts['missed']} missed" if parts["missed"] else ""
    return (
        f"Week TSS {parts['done']} done + {parts['remaining']} remaining = {parts['done'] + parts['remaining']}{missed}"
        f"   ·   {format_thresholds(view.thresholds)}"
    )


def week_tss_parts(view: services.TrainingWeekView) -> dict[str, int]:
    """Rounded TSS done / remaining / missed, for a stacked progress bar."""
    w = view.week
    return {"done": round_tss(w.done_tss), "remaining": round_tss(w.remaining_tss), "missed": round_tss(w.missed_tss)}


def metric_legend(metric: str, sport: str):
    """(label, value formatter) for a map colouring metric (see laps_session.MAP_METRICS)."""
    if metric == "speed_mps":
        pace = sport in ("running", "walking", "hiking") or sport in SWIM_SPORTS
        return ("Pace" if pace else "Speed"), (lambda v: format_speed_or_pace(sport, v))
    return {
        "heart_rate": ("Heart rate", lambda v: f"{v:.0f} bpm"),
        "power": ("Power", lambda v: f"{v:.0f} W"),
        "altitude_m": ("Elevation", lambda v: f"{v:.0f} m"),
    }[metric]


# --- Context menus (right-click on a row) -------------------------------------------------
# Described once for every front end: each item names a shared action, which a front end
# maps to the same method its key runs, so a menu and its key always do the same thing.


@dataclass
class MenuItem:
    action: str
    label: str
    key: str = ""
    enabled: bool = True

    @property
    def text(self) -> str:
        return f"{self.label}   ({self.key})" if self.key else self.label


# The main screen's Options (x): jobs needed rarely enough to keep out of the key bar.
MAIN_OPTIONS_PROMPT = "Options:"
MAIN_OPTIONS = (
    ("sync_history", "Sync full history — every activity on Garmin Connect, not just new ones"),
    ("import_tpv", "Import files — FIT recordings Garmin Connect doesn't have (RideCave, TrainingPeaks Virtual, other apps) and custom-route GPX files"),
    ("pull_server", "Pull data from the server — make this computer a test copy of the server's data"),
)
# Options the web app leaves out: it is the server.
DESKTOP_ONLY_OPTIONS = {"pull_server"}


def activity_menu(activity: ActivitySummary) -> list[MenuItem]:
    strength = training_load.sport_family(activity.sport) == "strength"
    return [
        MenuItem("open", "Open strength sets" if strength else "Open laps", "enter"),
        MenuItem("zones", "HR & power zones", "z"),
        MenuItem("power", "Power metrics · meter vs trainer", "w"),
        MenuItem("copy", "Copy table", "y"),
    ]


def lap_menu(row) -> list[MenuItem]:
    """`row`: the laps_session.LapRow right-clicked (None: no row)."""
    lap_row = row is not None and row.kind in ("interval", "plain")
    return [
        MenuItem("toggle_interval", "Unmark interval" if row is not None and row.kind == "interval" else "Mark as interval", "m", lap_row),
        MenuItem("split_intervals", "Split intervals into phases", "i"),
        MenuItem("toggle_filter", "Intervals only / all laps", "f"),
        MenuItem("map", "Map", "g"),
        MenuItem("compare", "Compare intervals", "c"),
        MenuItem("phase_metrics", "Phase time / pace / power", "h"),
        MenuItem("physical_laps", "Re-detect loops", "p"),
        MenuItem("leaderboard", "Route leaderboard", "b"),
        MenuItem("rename_route", "Rename route…", "e"),
        MenuItem("note", "Note for the coach…", "n"),
        MenuItem("zones", "HR & power zones", "z"),
        MenuItem("power", "Power metrics · meter vs trainer", "w"),
        MenuItem("copy", "Copy table", "y"),
    ]


def week_menu(item: training_load.WeekItem | None) -> list[MenuItem]:
    """`item`: the calendar row right-clicked (None: no row)."""
    plan = item is not None and item.status in ("planned", "missed") and bool(item.schedule_id)
    done_planned = item is not None and item.status == "done (planned)"
    linkable = plan or (item is not None and item.status == "unplanned")
    return [
        MenuItem("open", "Open activity", "enter", item is not None and bool(item.activity_id)),
        MenuItem("move", "Move workout…", "m", plan),
        MenuItem("cancel", "Cancel workout…", "x", plan),
        MenuItem("link", "Unlink plan and activity" if done_planned else "Link with…", "l", done_planned or linkable),
        MenuItem("note", "Note for the coach…", "n", item is not None and notes.item_key(item) is not None),
        MenuItem("export", "Export weeks…", "e"),
        MenuItem("copy", "Copy table", "y"),
    ]


def workout_menu(key: str | None, is_week: bool) -> list[MenuItem]:
    """`key`: the workouts-list row right-clicked; `is_week` when it's (in) a week plan."""
    return [
        MenuItem("upload", "Upload workout", "u", key is not None and not key.startswith("week:")),
        MenuItem("upload_week", "Upload whole week…", "U", is_week),
        MenuItem("toggle_week", "Expand / collapse week", "x", is_week),
        MenuItem("refresh", "Rescan folder", "r"),
    ]


# --- Route leaderboards -----------------------------------------------------------------

LEADERBOARD_COLUMNS = ("#", "Time", "Pace/Speed", "Avg power", "W/kg", "Avg HR", "Date", "Loop", "Activity")


LEADERBOARD_MARK = "●"


def leaderboard_rows(efforts, sport: str, marked=frozenset()) -> list[tuple[str, ...]]:
    """One row per effort (leaderboard.Effort), fastest first; a time over a pause is
    moving time, marked with *; an effort marked for comparing (its key in `marked`) has
    a dot before its rank."""
    return [
        (
            f"{LEADERBOARD_MARK} {n}" if e.key in marked else str(n),
            format_duration(e.duration_s) + (" *" if e.paused_s >= 10 else ""),
            format_speed_or_pace(sport, e.speed_mps),
            format_power(e.power_w),
            f"{e.w_per_kg:.2f}" if e.w_per_kg else "–",
            format_hr(round(e.hr) if e.hr else None),
            e.date,
            "whole route" if e.loop == "whole" else f"loop {e.loop}",
            e.title,
        )
        for n, e in enumerate(efforts, start=1)
    ]


LEADERBOARD_KINDS = {"loops": "Loops", "routes": "Whole route"}


def leaderboard_status(route_name: str, kind: str, length: float | None, efforts, best_only: bool, other_count: int) -> str:
    """The leaderboard's caption: which board (loops / whole route), how many efforts, and
    the keys switching board and filter."""
    other = "routes" if kind == "loops" else "loops"
    switch = f"w: {LEADERBOARD_KINDS[other].lower()} ({other_count})"
    if not efforts:
        return f"{route_name} — {LEADERBOARD_KINDS[kind].lower()}: none yet · {switch}"
    rides = len({e.activity_id for e in efforts})
    if kind == "loops":
        what = "best loop of each ride" if best_only else f"{len(efforts)} loops from {rides} ride(s)"
    else:
        what = f"{len(efforts)} complete pass(es)"
    distance = f" of {format_distance(length)}" if length else ""
    paused = " · * = paused inside, moving time shown" if any(e.paused_s >= 10 for e in efforts) else ""
    best = " · o: best per ride / all" if kind == "loops" else ""
    return (f"{route_name} — {LEADERBOARD_KINDS[kind]}: {what}{distance}, fastest first (moving time){paused} · {switch}{best}"
            " · m: mark, c: compare with #1")
