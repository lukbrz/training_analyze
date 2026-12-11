"""Power analysis of a ride — pure logic, no UI.

Two power sources can describe one ride: the bike's power meter (pedals / crank / spider)
and the smart trainer. A bike computer records the meter when one is paired and the trainer
otherwise; TrainingPeaks Virtual writes both ("Powermeter Power" / "Trainer Power"); a bike
computer on the meter plus a riding app on the trainer, merged (dedupe.merge_records), give
both as well. RecordPoint.power_meter / power_trainer hold them; 'power' is the meter's
wherever there is one, so all the ride's metrics use the meter.

- report(): the ride's key power metrics — average, max, normalized power, variability
  index, intensity factor, TSS, work, W/kg, peak powers (5 s to 60 min), time above FTP,
  coasting, the power meter's pedalling dynamics (L/R balance, platform centre offset, power
  phase), time out of the saddle and W' balance.
- compare(): both sources side by side when the ride has both — average gap in W and %,
  how it changes with intensity and over the ride (drift), the trainer's lag, peaks per
  source, a linear fit — and plain-language conclusions from it.
- The same power meter recorded twice — by the bike computer and by a riding app that also
  took power from it (RecordPoint.power_meter_app): compare(other="power_meter_app") shows
  how the two recordings differ (gap, dropouts, lag, peaks); same_meter() tells such an app
  recording from a trainer's when the app's file doesn't say which sensor it used.
"""

import math
import statistics
from dataclasses import dataclass, field
from datetime import timedelta

import fit_parser
import metrics
import storage
from models import Lap, RecordPoint

PEAK_DURATIONS = (5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600)
MAX_GAP_S = 5.0  # a longer hole in the records is a stop, not a sample's duration
DEFAULT_WPRIME_J = 20000.0  # W' (anaerobic capacity) when estimating W' balance: Garmin's default
# Coggan power zones as fractions of FTP (lower bounds), for the comparison by intensity.
ZONES = ((0.0, "Z1 recovery"), (0.55, "Z2 endurance"), (0.75, "Z3 tempo"), (0.90, "Z4 threshold"),
         (1.05, "Z5 VO2max"), (1.20, "Z6+ anaerobic"))
WATT_BANDS = ((0, "< 150 W"), (150, "150-200 W"), (200, "200-250 W"), (250, "250-300 W"), (300, "300-400 W"), (400, "400+ W"))
MIN_BAND_S = 60  # an intensity band with less than this much riding isn't compared
AGREE_PCT = 1.5  # power meters and trainers are specified to ±1-2%
DRIVETRAIN_LOSS_PCT = (1.5, 5.0)  # a trainer measuring after the chain reads this much lower
LAG_RANGE_S = 5
SAME_METER_PCT = 1.0  # one meter recorded twice agrees within this (overall, and per 30 s median)
RECORDING_AGREE_PCT = 1.0  # two recordings of one meter differing by more than this: worth a look
DROPOUT_W = metrics.DROPOUT_W  # one recording at 0 W (or none) while the other has more than this: a dropout


def peak_label(seconds: int) -> str:
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min"


@dataclass
class Dynamics:
    """The power meter's pedalling data, over pedalling samples (cadence and power > 0)."""
    balance_left_pct: float | None = None  # dual-sided meters only
    pco_left_mm: float | None = None
    pco_right_mm: float | None = None
    # (start, end) crank angles in degrees, circular means; arc = end - start around the circle
    phase_left: tuple[float, float] | None = None
    phase_right: tuple[float, float] | None = None
    peak_left: tuple[float, float] | None = None
    peak_right: tuple[float, float] | None = None
    single_sided: bool = False  # left-pedal data only: the total is the left leg doubled
    standing_s: float = 0.0
    standing_count: int = 0
    standing_power_w: float | None = None
    seated_power_w: float | None = None
    standing_cadence: float | None = None
    seated_cadence: float | None = None

    @property
    def any(self) -> bool:
        return any(v is not None for v in (self.balance_left_pct, self.pco_left_mm, self.pco_right_mm,
                                           self.phase_left, self.phase_right)) or self.standing_s > 0


@dataclass
class PowerSummary:
    """One power channel over a stretch of the ride (moving time only)."""
    avg_w: float
    max_w: float
    np_w: float | None
    moving_s: float
    work_kj: float
    peaks: dict[int, float]  # seconds -> best average watts over that long
    coasting_pct: float  # share of moving time at 0 W
    ftp: float | None = None
    weight_kg: float | None = None
    above_ftp_s: float | None = None

    @property
    def vi(self) -> float | None:
        return self.np_w / self.avg_w if self.np_w and self.avg_w else None

    @property
    def intensity(self) -> float | None:
        return self.np_w / self.ftp if self.np_w and self.ftp else None

    @property
    def tss(self) -> float | None:
        i = self.intensity
        return self.moving_s / 3600 * i * i * 100 if i is not None else None

    def per_kg(self, watts: float | None) -> float | None:
        return watts / self.weight_kg if watts and self.weight_kg else None


@dataclass
class BandRow:
    name: str
    seconds: float
    meter_w: float
    trainer_w: float

    @property
    def diff_pct(self) -> float:
        return (self.trainer_w - self.meter_w) / self.meter_w * 100 if self.meter_w else 0.0


@dataclass
class LapRow:
    label: str
    seconds: float
    meter_w: float
    trainer_w: float

    @property
    def diff_pct(self) -> float:
        return (self.trainer_w - self.meter_w) / self.meter_w * 100 if self.meter_w else 0.0


@dataclass
class Comparison:
    """The power meter against the trainer (kind "trainer"), or the power meter as the bike
    computer recorded it against the same meter as the riding app did (kind "app"), over the
    seconds both recorded while riding. The fields keep the first case's names: "meter" is
    the reference, "trainer" the other channel."""
    seconds: float
    meter: PowerSummary
    trainer: PowerSummary
    meter_avg_w: float  # over the paired seconds only (the summaries are over each one's own)
    trainer_avg_w: float
    lag_s: int  # the trainer's reading trails the meter's by this many seconds
    correlation: float | None
    slope: float | None  # trainer = slope x meter + intercept, on 30 s averages
    intercept: float | None
    thirds_pct: list[float]  # the gap in % over the first, middle and last third
    bands: list[BandRow]
    laps: list[LapRow] = field(default_factory=list)
    identical: bool = False
    conclusions: list[str] = field(default_factory=list)
    kind: str = "trainer"  # or "app"
    # Seconds one recording had no reading (none, or 0 W) while the other had over DROPOUT_W.
    dropouts_ref_s: int = 0
    dropouts_other_s: int = 0

    @property
    def names(self) -> tuple[str, str]:
        """Display names of the reference and the other channel."""
        return ("Garmin", "App") if self.kind == "app" else ("Power meter", "Trainer")

    @property
    def title(self) -> str:
        return "Power meter: Garmin vs app" if self.kind == "app" else "Power meter vs trainer"

    @property
    def diff_w(self) -> float:
        return self.trainer_avg_w - self.meter_avg_w

    @property
    def diff_pct(self) -> float:
        return self.diff_w / self.meter_avg_w * 100 if self.meter_avg_w else 0.0


@dataclass
class PowerReport:
    source: str  # "power meter", "trainer" or "unknown" (see source_of)
    main: PowerSummary
    dynamics: Dynamics
    wbal_min_kj: float | None = None
    wbal_start_kj: float | None = None
    wbal_estimated: bool = False  # computed here (CP = FTP, W' = 20 kJ), not by the bike computer
    comparison: Comparison | None = None  # power meter vs trainer
    recordings: Comparison | None = None  # the power meter: bike computer vs riding app

    @property
    def comparisons(self) -> list[Comparison]:
        return [c for c in (self.recordings, self.comparison) if c is not None]


# --- Helpers --------------------------------------------------------------------------------


def _mean(values) -> float | None:
    values = list(values)
    return statistics.fmean(values) if values else None


def _seconds(records: list[RecordPoint]) -> list[float]:
    """Each record's duration: until the next record, capped at MAX_GAP_S."""
    out = []
    for a, b in zip(records, records[1:]):
        out.append(min(max((b.timestamp_utc - a.timestamp_utc).total_seconds(), 0.0), MAX_GAP_S))
    if records:
        out.append(1.0)
    return out


def _per_second(records: list[RecordPoint], attr: str) -> list[float]:
    """The channel as a 1 Hz series from the first to the last record, holes filled with 0 W
    (stopped) — the basis of peak powers."""
    if not records:
        return []
    start = records[0].timestamp_utc
    n = int((records[-1].timestamp_utc - start).total_seconds()) + 1
    series = [0.0] * n
    for r in records:
        value = getattr(r, attr)
        if value is not None:
            i = int((r.timestamp_utc - start).total_seconds())
            if 0 <= i < n:
                series[i] = float(value)
    return series


def peaks(series: list[float], durations=PEAK_DURATIONS) -> dict[int, float]:
    """Best average power over each duration (sliding window over the 1 Hz series)."""
    out = {}
    prefix = [0.0]
    for v in series:
        prefix.append(prefix[-1] + v)
    for d in durations:
        if d > len(series):
            break
        out[d] = max(prefix[i + d] - prefix[i] for i in range(len(series) - d + 1)) / d
    return out


def _np(records: list[RecordPoint], attr: str) -> float | None:
    if attr == "power":
        return metrics.normalized_power(records)
    return metrics.normalized_power([RecordPoint(r.timestamp_utc, None, power=getattr(r, attr)) for r in records])


def summarize(records: list[RecordPoint], attr: str = "power", ftp: float | None = None,
              weight_kg: float | None = None) -> PowerSummary | None:
    """A channel over a stretch of records, pauses left out (records already moving-only
    are fine too). None without power."""
    moving = metrics.moving(records)
    rows = [(r, s) for r, s in zip(moving, _seconds(moving)) if getattr(r, attr) is not None]
    if not rows:
        return None
    total_s = sum(s for _, s in rows)
    watts = [getattr(r, attr) for r, _ in rows]
    if not any(watts):
        return None
    work = sum(getattr(r, attr) * s for r, s in rows)
    above = sum(s for r, s in rows if getattr(r, attr) > ftp) if ftp else None
    coasting = sum(s for r, s in rows if getattr(r, attr) == 0)
    return PowerSummary(
        avg_w=work / total_s if total_s else statistics.fmean(watts), max_w=max(watts),
        np_w=_np(moving, attr), moving_s=total_s, work_kj=work / 1000,
        peaks=peaks(_per_second(moving, attr)), coasting_pct=coasting / total_s * 100 if total_s else 0.0,
        ftp=ftp, weight_kg=weight_kg, above_ftp_s=above,
    )


def _circular_mean(angles: list[float]) -> float | None:
    if not angles:
        return None
    x = sum(math.cos(math.radians(a)) for a in angles)
    y = sum(math.sin(math.radians(a)) for a in angles)
    return math.degrees(math.atan2(y, x)) % 360 if x or y else None


def arc(span: tuple[float, float] | None) -> float | None:
    """Length of a crank arc from its start to its end angle, in degrees."""
    return (span[1] - span[0]) % 360 if span else None


def _span(records: list[RecordPoint], start: str, end: str) -> tuple[float, float] | None:
    starts = [getattr(r, start) for r in records if getattr(r, start) is not None]
    ends = [getattr(r, end) for r in records if getattr(r, end) is not None]
    a, b = _circular_mean(starts), _circular_mean(ends)
    return (a, b) if a is not None and b is not None else None


def dynamics(records: list[RecordPoint]) -> Dynamics:
    pedalling = [r for r in records if r.cadence and r.power]
    out = Dynamics(
        balance_left_pct=_mean(r.balance_left_pct for r in pedalling if r.balance_left_pct is not None),
        pco_left_mm=_mean(r.pco_left_mm for r in pedalling if r.pco_left_mm is not None),
        pco_right_mm=_mean(r.pco_right_mm for r in pedalling if r.pco_right_mm is not None),
        phase_left=_span(pedalling, "phase_left_start", "phase_left_end"),
        phase_right=_span(pedalling, "phase_right_start", "phase_right_end"),
        peak_left=_span(pedalling, "peak_left_start", "peak_left_end"),
        peak_right=_span(pedalling, "peak_right_start", "peak_right_end"),
    )
    out.single_sided = (out.balance_left_pct is None and out.pco_right_mm is None and out.phase_right is None
                        and (out.pco_left_mm is not None or out.phase_left is not None))
    rows = list(zip(records, _seconds(records)))
    standing = [(r, s) for r, s in rows if r.standing == 1]
    seated = [(r, s) for r, s in rows if r.standing == 0]
    out.standing_s = sum(s for _, s in standing)
    out.standing_count = sum(1 for a, b in zip(records, records[1:]) if b.standing == 1 and a.standing != 1)
    if standing:
        out.standing_power_w = _mean(r.power for r, _ in standing if r.power is not None)
        out.seated_power_w = _mean(r.power for r, _ in seated if r.power is not None and r.cadence)
        out.standing_cadence = _mean(r.cadence for r, _ in standing if r.cadence)
        out.seated_cadence = _mean(r.cadence for r, _ in seated if r.cadence)
    return out


def wprime_balance(records: list[RecordPoint], cp: float, wprime_j: float = DEFAULT_WPRIME_J) -> list[float]:
    """W' balance in kJ after each record (Skiba's differential model: drained by power above
    CP, recovering below it in proportion to how far below and how empty it is)."""
    bal, out = wprime_j, []
    for r, s in zip(records, _seconds(records)):
        p = r.power or 0.0
        if p > cp:
            bal -= (p - cp) * s
        else:
            bal += (wprime_j - bal) * (cp - p) / wprime_j * s
        bal = min(bal, wprime_j)
        out.append(bal / 1000)
    return out


# --- Athlete figures on the day -------------------------------------------------------------


def _history_on(name: str, day: str) -> float | None:
    history = (storage.load_athlete().get("history") or {}).get(name, {})
    dates = [d for d in history if d <= day]
    return history[max(dates)] if dates else None


def ftp_on(day: str) -> float | None:
    """Cycling FTP on a day (YYYY-MM-DD): Garmin's value then, else the current threshold."""
    ftp = _history_on("ftp_cycling_w", day)
    if ftp:
        return ftp
    import services  # (services imports this module's users; kept local)
    return services.load_thresholds().ftp_cycling_w


def weight_on(day: str) -> float | None:
    return _history_on("weight_kg", day)


# --- The two sources compared -----------------------------------------------------------------


def _lag(meter: list[float], trainer: list[float]) -> tuple[int, float | None]:
    """The shift (s) of the trainer series that best matches the meter's, and the correlation
    there (1 Hz series of equal length)."""
    best, best_r = 0, None
    for lag in range(-LAG_RANGE_S, LAG_RANGE_S + 1):
        a = meter[: len(meter) - lag] if lag >= 0 else meter[-lag:]
        b = trainer[lag:] if lag >= 0 else trainer[: len(trainer) + lag]
        if len(a) < 60:
            continue
        try:
            r = statistics.correlation(a, b)
        except statistics.StatisticsError:
            continue
        if best_r is None or r > best_r:
            best, best_r = lag, r
    return best, best_r


def _pairs(records: list[RecordPoint], lag: int, other: str = "power_trainer") -> list[tuple[RecordPoint, float, float]]:
    """(record, meter W, the other channel's W at lag seconds later) over moving records
    with both."""
    other_at = {r.timestamp_utc.replace(microsecond=0): getattr(r, other) for r in records if getattr(r, other) is not None}
    out = []
    for r in records:
        if r.power_meter is None:
            continue
        t = other_at.get(r.timestamp_utc.replace(microsecond=0) + timedelta(seconds=lag))
        if t is not None and (r.power_meter or t):
            out.append((r, float(r.power_meter), float(t)))
    return out


def same_meter(reference: list[RecordPoint], ref_attr: str, candidate: list[RecordPoint], attr: str) -> bool:
    """Whether `candidate`'s power (`attr`) is the reference's power meter recorded a second
    time rather than a trainer: over the seconds both have power (dropouts left out) it agrees
    within SAME_METER_PCT on average and in the median 30 s block. Two recordings of one meter
    agree to a few tenths of a percent; a trainer reads 1.5-5% under the meter (drivetrain
    loss) — one within 1% of it would be taken for the meter. A few minutes together needed."""
    start = max(reference[0].timestamp_utc, candidate[0].timestamp_utc) if reference and candidate else None
    end = min(reference[-1].timestamp_utc, candidate[-1].timestamp_utc) if start else None
    if start is None or (end - start).total_seconds() < 180:
        return False
    n = int((end - start).total_seconds()) + 1

    def series(records, name):
        out = [None] * n
        for r in records:
            value = getattr(r, name)
            i = int((r.timestamp_utc - start).total_seconds())
            if value is not None and 0 <= i < n:
                out[i] = float(value)
        return out

    a, b = series(reference, ref_attr), series(candidate, attr)
    lag, _ = _lag([x or 0.0 for x in a], [x or 0.0 for x in b])
    pairs = [(x, b[i + lag]) for i, x in enumerate(a) if 0 <= i + lag < n and x and b[i + lag]]
    if len(pairs) < 180:
        return False
    total_a = sum(x for x, _ in pairs)
    if abs(sum(y for _, y in pairs) / total_a - 1) * 100 > SAME_METER_PCT:
        return False
    blocks = [pairs[i: i + 30] for i in range(0, len(pairs) - 29, 30)]
    gaps = [abs(sum(y for _, y in blk) / sum(x for x, _ in blk) - 1) * 100 for blk in blocks if sum(x for x, _ in blk)]
    return bool(gaps) and statistics.median(gaps) <= SAME_METER_PCT


def _without_dropouts(pairs: list[tuple[RecordPoint, float, float]]) -> list[tuple[RecordPoint, float, float]]:
    return [(r, m, t) for r, m, t in pairs if not ((not m and t > DROPOUT_W) or (not t and m > DROPOUT_W))]


def _dropouts(records: list[RecordPoint], lag: int, other: str) -> tuple[int, int]:
    """Seconds over the stretch both recorded where the reference had no reading (none or 0 W)
    while the other had over DROPOUT_W, and the other way round."""
    ref = {r.timestamp_utc.replace(microsecond=0): r.power_meter for r in records}
    oth = {r.timestamp_utc.replace(microsecond=0) - timedelta(seconds=lag): getattr(r, other) for r in records}
    ref_times = [t for t, v in ref.items() if v is not None]
    oth_times = [t for t, v in oth.items() if v is not None]
    if not ref_times or not oth_times:
        return 0, 0
    start, end = max(min(ref_times), min(oth_times)), min(max(ref_times), max(oth_times))
    ref_missing = other_missing = 0
    for t in set(ref) | set(oth):
        if not start <= t <= end:
            continue
        m, o = ref.get(t) or 0, oth.get(t) or 0
        if not m and o > DROPOUT_W:
            ref_missing += 1
        elif not o and m > DROPOUT_W:
            other_missing += 1
    return ref_missing, other_missing


def _fit(xs: list[float], ys: list[float]) -> tuple[float | None, float | None]:
    try:
        slope, intercept = statistics.linear_regression(xs, ys)
        return slope, intercept
    except (statistics.StatisticsError, ValueError):
        return None, None


def compare(records: list[RecordPoint], ftp: float | None = None, weight_kg: float | None = None,
            laps: list[tuple[str, list[RecordPoint]]] = (), other: str = "power_trainer") -> Comparison | None:
    """The power meter against `other` — the trainer ("power_trainer"), or the riding app's
    recording of the same meter ("power_meter_app") — over the ride; None unless it has both
    for at least a few minutes. `laps`: (label, the lap's records) to compare lap by lap."""
    moving = metrics.moving(records)
    both = [r for r in moving if r.power_meter is not None and getattr(r, other) is not None]
    if len(both) < 180:
        return None
    meter_series, trainer_series = _per_second(moving, "power_meter"), _per_second(moving, other)
    lag, correlation = _lag(meter_series, trainer_series)
    pairs = _pairs(moving, lag, other)
    if other == "power_meter_app":  # (a dropout is counted on its own, not as a gap in the readings)
        pairs = _without_dropouts(pairs)
    if not pairs:
        return None
    meter_avg = statistics.fmean(m for _, m, _ in pairs)
    trainer_avg = statistics.fmean(t for _, _, t in pairs)
    identical = sum(m == t for _, m, t in pairs) >= 0.95 * len(pairs)

    # The gap by intensity (the meter's 10 s average puts a second in a band).
    smooth = []
    for i in range(len(pairs)):
        window = pairs[max(0, i - 9): i + 1]
        smooth.append(statistics.fmean(m for _, m, _ in window))
    bands_def = [(f * ftp, name) for f, name in ZONES] if ftp else list(WATT_BANDS)
    bands = []
    for n, (floor, name) in enumerate(bands_def):
        ceiling = bands_def[n + 1][0] if n + 1 < len(bands_def) else math.inf
        rows = [(m, t) for (_, m, t), s in zip(pairs, smooth) if floor <= s < ceiling]
        if len(rows) >= MIN_BAND_S:
            bands.append(BandRow(name, len(rows), statistics.fmean(m for m, _ in rows), statistics.fmean(t for _, t in rows)))

    thirds = []
    for k in range(3):
        part = pairs[k * len(pairs) // 3: (k + 1) * len(pairs) // 3]
        m = statistics.fmean(m for _, m, _ in part) if part else 0
        thirds.append((statistics.fmean(t for _, _, t in part) - m) / m * 100 if m else 0.0)

    blocks = [pairs[i: i + 30] for i in range(0, len(pairs) - 29, 30)]
    xs = [statistics.fmean(m for _, m, _ in b) for b in blocks]
    ys = [statistics.fmean(t for _, _, t in b) for b in blocks]
    slope, intercept = _fit(xs, ys) if len(blocks) >= 5 else (None, None)

    lap_rows = []
    for label, lap_records in laps:
        lap_pairs = _pairs(metrics.moving(lap_records), lag, other)
        if other == "power_meter_app":
            lap_pairs = _without_dropouts(lap_pairs)
        if len(lap_pairs) >= 20:
            lap_rows.append(LapRow(label, len(lap_pairs), statistics.fmean(m for _, m, _ in lap_pairs),
                                   statistics.fmean(t for _, _, t in lap_pairs)))

    out = Comparison(
        seconds=len(pairs),
        meter=summarize(records, "power_meter", ftp, weight_kg),
        trainer=summarize(records, other, ftp, weight_kg),
        meter_avg_w=meter_avg, trainer_avg_w=trainer_avg, lag_s=lag, correlation=correlation,
        slope=slope, intercept=intercept, thirds_pct=thirds, bands=bands, laps=lap_rows, identical=identical,
        kind="app" if other == "power_meter_app" else "trainer",
    )
    out.dropouts_ref_s, out.dropouts_other_s = _dropouts(moving, lag, other)
    out.conclusions = recording_conclusions(out) if out.kind == "app" else conclusions(out, dynamics(records))
    return out


def conclusions(c: Comparison, dyn: Dynamics | None = None) -> list[str]:
    """What the comparison says, in plain language: agreement, the likely cause of a gap,
    whether it's an offset or a scaling error, drift, lag, and which source to trust."""
    if c.identical:
        return ["Both channels are the same reading second for second: both recordings took power from the same "
                "device. To compare, pair the power meter with the bike computer and let the app use the trainer."]
    out = []
    d, dw = c.diff_pct, c.diff_w
    gap = f"{abs(d):.1f}% ({abs(dw):.0f} W at {c.meter_avg_w:.0f} W)"
    low, high = DRIVETRAIN_LOSS_PCT
    if abs(d) <= AGREE_PCT:
        out.append(f"The trainer and the power meter agree: the trainer reads {d:+.1f}% ({dw:+.0f} W) on average — "
                   f"within the ±1–2% accuracy both are specified to.")
    elif d < 0 and -d <= high:
        out.append(f"The trainer reads {gap} lower than the power meter. A trainer measures after the chain, so "
                   f"{low:.0f}–{high:.0f}% lower is the usual drivetrain loss: consistent, nothing to fix.")
    elif d < 0:
        out.append(f"The trainer reads {gap} lower than the power meter — more than drivetrain loss explains "
                   f"({low:.0f}–{high:.0f}%). Calibrate the trainer (spin-down after a 10 min warm-up) and zero-offset the "
                   f"meter before the ride, then compare again.")
    else:
        out.append(f"The trainer reads {gap} higher than the power meter, although it measures after the chain and "
                   f"should read a little lower: the trainer over-reads or the meter under-reads. Zero-offset the meter "
                   f"and spin-down the trainer after warming up.")
    if dyn is not None and dyn.single_sided and abs(d) > AGREE_PCT:
        out.append("The power meter is single-sided (left pedal only): it doubles the left leg, so a leg imbalance "
                   "reads as a gap against the trainer — 1% of imbalance is 2% of total power. Part of the gap may be "
                   "that rather than calibration.")
    if len(c.bands) >= 2:
        first, last = c.bands[0], c.bands[-1]
        spread = last.diff_pct - first.diff_pct
        if abs(spread) > 3:
            out.append(f"The gap changes with intensity — {first.name} {first.diff_pct:+.1f}%, {last.name} "
                       f"{last.diff_pct:+.1f}%: a scaling difference rather than a fixed offset"
                       + (f" (trainer ≈ {c.slope:.2f} × meter {c.intercept:+.0f} W)" if c.slope else "")
                       + ". Calibration fixes an offset; a scaling gap usually means one device's calibration is off — "
                         "compare at your training intensities, not the average.")
        else:
            out.append(f"The gap is about the same at every intensity ({first.name} {first.diff_pct:+.1f}%, "
                       f"{last.name} {last.diff_pct:+.1f}%): a constant offset.")
    drift = c.thirds_pct[-1] - c.thirds_pct[0]
    if abs(drift) > 2:
        out.append(f"The gap drifted from {c.thirds_pct[0]:+.1f}% in the first third of the ride to "
                   f"{c.thirds_pct[-1]:+.1f}% in the last: one of them changes as it warms up (trainers do). Warm up "
                   f"10 min before the trainer's spin-down and the meter's zero-offset.")
    else:
        out.append(f"No drift: the gap stayed within {abs(drift):.1f} percentage points from the start to the end.")
    m5, t5 = c.meter.peaks.get(5) if c.meter else None, c.trainer.peaks.get(5) if c.trainer else None
    if c.lag_s > 0:
        peak = f" (best 5 s: trainer {t5:.0f} W, meter {m5:.0f} W)" if m5 and t5 else ""
        out.append(f"The trainer's reading trails the meter's by about {c.lag_s} s (it smooths what it measures), "
                   f"so sprints and short surges show up later and flattened on the trainer{peak} — judge them on the meter.")
    elif m5 and t5 and abs(t5 - m5) / m5 > 0.05:
        out.append(f"Short peaks differ more than the average: best 5 s {m5:.0f} W on the meter, {t5:.0f} W on the trainer.")
    if c.correlation is not None and c.correlation < 0.9:
        out.append(f"Second by second the two follow each other only loosely (r = {c.correlation:.2f}): check for "
                   f"dropouts or a trainer that smooths heavily (ERG mode).")
    out.append("The ride's metrics (NP, TSS, peaks, W/kg) use the power meter: it measures what goes into the "
               "pedals, and it's the same device indoors and out.")
    return out


def recording_conclusions(c: Comparison) -> list[str]:
    """What the comparison of one power meter's two recordings says: how far apart they are
    and why — dropouts, a lag, peaks averaged differently — and which recording counts."""
    if c.identical:
        return ["Garmin and the app recorded the same readings second for second.",
                "The ride's metrics use Garmin's recording."]
    out = []
    d, dw = round(c.diff_pct, 1) + 0.0, round(c.diff_w) + 0  # (+ 0: no "-0")
    if abs(d) <= RECORDING_AGREE_PCT:
        out.append(f"Garmin and the app recorded the same power meter, and agree: the app's average is {d:+.1f}% "
                   f"({dw:+.0f} W) from Garmin's at {c.meter_avg_w:.0f} W. What difference there is comes from "
                   f"recording — when each one samples the meter, and how it fills a missed reading — not from the meter.")
    else:
        side = "higher" if d > 0 else "lower"
        out.append(f"The app's recording of the power meter reads {abs(d):.1f}% ({abs(dw):.0f} W) {side} than Garmin's, "
                   f"at {c.meter_avg_w:.0f} W — more than recording the same meter twice explains (a few tenths of a "
                   f"percent). Look for dropouts below, or an app that smooths, scales or corrects the power it shows.")
    ref, other = c.dropouts_ref_s, c.dropouts_other_s
    if ref or other:
        parts = []
        if other:
            parts.append(f"the app for {format_seconds(other)}")
        if ref:
            parts.append(f"Garmin for {format_seconds(ref)}")
        out.append(f"Dropouts: no reading (or 0 W) while the other recording had power — {' and '.join(parts)}. "
                   f"Each is a lost connection to the meter (Bluetooth range, or the meter's single Bluetooth "
                   f"connection taken); ANT+ on the bike computer usually holds better.")
    else:
        out.append("No dropouts: both had a reading from the meter all the way.")
    if c.lag_s:
        later, earlier, by = ("The app's", "Garmin's", c.lag_s) if c.lag_s > 0 else ("Garmin's", "the app's", -c.lag_s)
        out.append(f"{later} readings come about {by} s later than {earlier} (recording delay or clocks): "
                   f"compared here after lining them up.")
    m5 = c.meter.peaks.get(5) if c.meter else None
    t5 = c.trainer.peaks.get(5) if c.trainer else None
    if m5 and t5:
        gap = (t5 - m5) / m5 * 100
        if abs(gap) > 3:
            out.append(f"Short peaks differ more than the average: best 5 s {m5:.0f} W on Garmin, {t5:.0f} W on the app "
                       f"({gap:+.0f}%) — the two average the meter's readings differently.")
        else:
            out.append(f"Peaks match: best 5 s {m5:.0f} W on Garmin, {t5:.0f} W on the app.")
    drift = c.thirds_pct[-1] - c.thirds_pct[0]
    if abs(drift) > 1.5:
        out.append(f"The gap moved from {c.thirds_pct[0]:+.1f}% in the first third to {c.thirds_pct[-1]:+.1f}% in "
                   f"the last: one recording lost more readings as the ride went on.")
    out.append("The ride's metrics (NP, TSS, peaks, W/kg) use Garmin's recording.")
    return out


def format_seconds(seconds: float) -> str:
    seconds = round(seconds)
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min {seconds % 60:02d} s"


# --- The whole report ---------------------------------------------------------------------------


def source_of(records: list[RecordPoint]) -> str:
    """"power meter", "trainer" or "unknown" (recorded before sources were told apart, or a
    file that doesn't say)."""
    with_power = [r for r in records if r.power is not None]
    if not with_power:
        return "unknown"
    if sum(r.power_meter is not None for r in with_power) >= len(with_power) / 2:
        return "power meter"
    if sum(r.power_trainer is not None for r in with_power) >= len(with_power) / 2:
        return "trainer"
    return "unknown"


def report(records: list[RecordPoint], day: str, laps: list[tuple[str, list[RecordPoint]]] = ()) -> PowerReport | None:
    """The ride's power report; None when it has no power. `day` (YYYY-MM-DD) picks the FTP and
    weight of the time; `laps` as in compare()."""
    ftp, weight = ftp_on(day), weight_on(day)
    main = summarize(records, "power", ftp, weight)
    if main is None:
        return None
    out = PowerReport(source=source_of(records), main=main, dynamics=dynamics(metrics.moving(records)))
    wbal = [r.wbal_kj for r in records if r.wbal_kj is not None]
    if wbal:
        out.wbal_start_kj, out.wbal_min_kj = max(wbal), min(wbal)
    elif ftp:
        estimated = wprime_balance(metrics.moving(records), ftp)
        out.wbal_start_kj, out.wbal_min_kj, out.wbal_estimated = DEFAULT_WPRIME_J / 1000, min(estimated), True
    out.comparison = compare(records, ftp, weight, laps)
    out.recordings = compare(records, ftp, weight, laps, other="power_meter_app")
    return out


def lap_slices(laps: list[Lap], records: list[RecordPoint], offset: timedelta) -> list[tuple[str, list[RecordPoint]]]:
    """(label, records) per lap, for compare()."""
    return [(lap.label or str(lap.lap_index), fit_parser.lap_record_slice(records, lap, offset)) for lap in laps]
