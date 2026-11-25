"""The athlete's own notes on training sessions — how it felt, why a workout was cut short
or missed — written in the laps view or the calendar (n) and passed on in the training
export as each session's 'athlete_note', for the coach (or agent) reading it.

A note belongs to an activity (its id), or to a planned workout that has none yet — a
missed or upcoming one (its Garmin calendar item, else its workout and day). Notes are
stored in data/activity_notes.json as {key: {"text": ..., "updated": ISO time}}."""

from datetime import datetime

import storage
import training_load as tl

MAX_LENGTH = 4000


def activity_key(activity_id: str) -> str:
    return activity_id


def plan_key(item: tl.WeekItem) -> str | None:
    if item.schedule_id is not None:
        return f"plan:{item.schedule_id}"
    if item.workout_id is not None:
        return f"plan:{item.workout_id}:{item.day.isoformat()}"
    return None


def item_key(item: tl.WeekItem) -> str | None:
    """Where a calendar row's note goes: its activity when it has one, else its plan."""
    return activity_key(item.activity_id) if item.activity_id else plan_key(item)


def get(key: str | None) -> str:
    if not key:
        return ""
    return (storage.load_notes().get(key) or {}).get("text", "")


def item_note(item: tl.WeekItem) -> str:
    """A calendar row's note: its activity's, and its plan's when that was written before
    the activity came (a note on the then-upcoming workout), both if both."""
    texts = [get(activity_key(item.activity_id)) if item.activity_id else "", get(plan_key(item))]
    return "\n".join(t for t in texts if t)


def save(key: str, text: str) -> None:
    """Set a note (empty text deletes it)."""
    text = (text or "").strip()[:MAX_LENGTH]
    notes = storage.load_notes()
    if text:
        notes[key] = {"text": text, "updated": datetime.now().isoformat(timespec="seconds")}
    else:
        notes.pop(key, None)
    storage.save_notes(notes)


def marker(text: str) -> str:
    """A calendar row's sign that it has a note."""
    return "  ✎" if text else ""


EDIT_PROMPT = "Note for this session (how it felt, what went wrong…) — goes to the training export for your coach. Empty deletes it."
