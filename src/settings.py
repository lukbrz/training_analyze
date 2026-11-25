"""User settings (data/settings.json), edited on the settings screen of every front end.
The fields are described here once, as plain data, so the TUI, Qt and web screens can each
render the same form generically."""

import re
from dataclasses import dataclass

import storage
import training_load as tl
from models import parse_split_value

# What a "sport" means for hiding: groups of FIT / Garmin sport names (see
# training_load.SPORT_FAMILIES), so hiding "strength" hides both a planned
# strength_training workout and a recorded 'training' activity.
SPORT_GROUPS = ("running", "cycling", "swimming", "strength", "hiking", "multisport", "other")


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    # "bool", "sports" (a subset of SPORT_GROUPS), "choice" (one of `options`) or "split" (a
    # split size as text — parse_split — or "" for none)
    kind: str
    default: object
    help: str = ""
    options: tuple = ()  # for "choice": (value, label) pairs


# How far back the activity list reaches: (days, label); 0 = everything.
PERIOD_CHOICES = ((0, "All activities"), (7, "Last 7 days"), (14, "Last 14 days"), (28, "Last 4 weeks"))

FIELDS = (
    Field(
        "hidden_sports", "Hidden sports", "sports", [],
        "Not listed among activities nor as calendar rows. Their training load still counts.",
    ),
    Field(
        "activity_period_days", "Activity list shows", "choice", 0,
        "How far back the main screen's activity list reaches (also changed by its period filter).",
        PERIOD_CHOICES,
    ),
    Field(
        "auto_archive_workouts", "Archive past workouts", "bool", True,
        "Move week plans and workout files whose dates have all passed into workouts/archive/.",
    ),
    Field(
        "show_archived_workouts", "Show archived workouts", "bool", False,
        "List workouts/archive/ on the Workouts screen too.",
    ),
    Field(
        "auto_detect_physical_laps", "Find physical laps automatically", "bool", True,
        "Look for repeated loops when an activity opens (takes a second or two on long rides); p always works.",
    ),
    Field(
        "export_split_running", "Week export: running splits", "split", "300m",
        "Each lap of a run is also exported cut into splits of this size: a distance "
        "(300m, 1km) or a time (30s, 2min, 1:30). Empty: laps only.",
    ),
    Field(
        "export_split_cycling", "Week export: cycling splits", "split", "1km",
        "The same for rides, e.g. 1km, 5km or 1min.",
    ),
    Field(
        "export_split_swimming", "Week export: swimming splits", "split", "",
        "The same for swims, e.g. 25m (each length of a 25 m pool), 50m or 100m. Empty: laps only.",
    ),
)
_BY_KEY = {f.key: f for f in FIELDS}

# Week export splits, per sport family: the setting holding each one's split size.
EXPORT_SPLIT_KEYS = {"running": "export_split_running", "cycling": "export_split_cycling", "swimming": "export_split_swimming"}


def parse_split(text: str) -> tuple[str, float] | None:
    """A "split" setting as ("distance", metres) / ("time", seconds), or None when empty.
    Like the laps view's split input (models.parse_split_value), except that a number
    followed by a lone "m" is metres here ("300m"); minutes are "min" ("5min", "1:30")."""
    text = (text or "").strip().lower().replace(" ", "")
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?m", text):
        meters = float(text[:-1])
        if meters <= 0:
            raise ValueError(f"can't parse split size {text!r}")
        return "distance", meters
    return parse_split_value(text)


def export_split(sport_family: str, values: dict | None = None) -> tuple[str, float] | None:
    """The week export's split size for a sport family (None: no splits)."""
    key = EXPORT_SPLIT_KEYS.get(sport_family)
    return parse_split((values or load())[key]) if key else None


def _valid(field: Field, value) -> bool:
    if field.kind == "bool":
        return isinstance(value, bool)
    if field.kind == "choice":
        return value in [v for v, _ in field.options]
    if field.kind == "split":
        try:
            return isinstance(value, str) and (parse_split(value) is not None or not value.strip())
        except ValueError:
            return False
    return isinstance(value, list) and all(v in SPORT_GROUPS for v in value)


def load() -> dict:
    """Every setting: the saved value when valid, else its default."""
    saved = storage.load_settings()
    return {
        f.key: saved[f.key] if f.key in saved and _valid(f, saved[f.key]) else f.default
        for f in FIELDS
    }


def save(values: dict) -> None:
    unknown = [k for k in values if k not in _BY_KEY]
    invalid = [k for k, v in values.items() if k in _BY_KEY and not _valid(_BY_KEY[k], v)]
    if unknown or invalid:
        labels = [_BY_KEY[k].label if k in _BY_KEY else k for k in unknown + invalid]
        raise ValueError(f"Not saved — check: {', '.join(labels)}")
    storage.save_settings({**load(), **values})


def get(key: str):
    return load()[key]


def sport_group(sport: str | None) -> str:
    family = tl.sport_family(sport)
    return family if family in SPORT_GROUPS else "other"


def is_hidden(sport: str | None, values: dict | None = None) -> bool:
    return sport_group(sport) in (values or load())["hidden_sports"]
