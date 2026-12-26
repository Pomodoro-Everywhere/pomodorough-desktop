"""UX round 2 B5: an unfinished run does not read as time spent."""

from __future__ import annotations

import json
from importlib import resources
from string import Formatter

import pytest

from pomodorough.arrival_minutes_wording import arrival_minutes

LOCALES = ["en", "ar-XB"]
UNFINISHED = ["cancelled", "superseded"]


def _arrival(status: str, **changes: object) -> dict[str, object]:
    arrival: dict[str, object] = {
        "id": f"history-{status}",
        "taskId": "task-1",
        "phase": "focus",
        "status": status,
        "plannedDurationMs": 1_500_000,
        "endedAt": "2026-01-01T12:00:00Z",
    }
    arrival.update(changes)
    return arrival


def _catalog(locale: str) -> dict[str, str]:
    name = f"strings.{locale}.json"
    text = resources.files("pomodorough.resources").joinpath(name).read_text("utf-8")
    return json.loads(text)


def _fields(template: str) -> set[str]:
    return {name for _text, name, _spec, _conv in Formatter().parse(template) if name}


@pytest.mark.parametrize("status", UNFINISHED)
def test_unfinished_row_words_its_minutes_as_planned(status: str) -> None:
    wording = arrival_minutes(_arrival(status))
    assert wording.reads_as_planned is True
    assert wording.minutes == 25
    assert wording.status_key == f"arrivals.status.{status}"


def test_completed_row_does_not_read_as_planned() -> None:
    wording = arrival_minutes(_arrival("completed", completedAt="2026-01-01T12:00:00Z"))
    assert wording.reads_as_planned is False
    assert wording.minutes == 25
    assert wording.status_key == "arrivals.status.completed"


@pytest.mark.parametrize("locale", LOCALES)
def test_planned_row_key_is_new_and_keeps_the_row_fields(locale: str) -> None:
    catalog = _catalog(locale)
    assert _fields(catalog["arrivals.row_planned"]) == _fields(catalog["arrivals.row"])
    assert catalog["arrivals.row_planned"] != catalog["arrivals.row"]


def test_existing_row_key_keeps_its_text() -> None:
    assert _catalog("en")["arrivals.row"] == (
        "{phase} · {task} · {status}  {minutes} min\n{when}{pending}"
    )
    assert _catalog("ar-XB")["arrivals.row"] == (
        "⟦‼ {phase} · {task} · {status}  {minutes} mïn\n{when}{pending} ‼⟧"
    )
