"""R55-D10: when a stored checkpoint may stand in for folded rows.

Shared Core keeps a checkpoint projection equal to the full replay only under
its premises (P) and (P2). ``ProjectionCheckpoint.reduce`` must refuse every
request outside them, so the caller replays the full queue instead.
"""

from __future__ import annotations

from typing import Any

from pomodorough.projection_checkpoint import (
    FOLD_CHUNK,
    ProjectionCheckpoint,
    empty_queues,
    oldest_chunk,
)

SOURCE = {"canonicalTimer": None, "history": [], "tasks": [], "autoStartBreaks": False,
          "selectedTaskId": None, "durationsMs": {"focus": 1_500_000}}
CHECKPOINT_TIMER = {"id": "timer-b", "status": "paused"}
CHECKPOINT = {**SOURCE, "canonicalTimer": CHECKPOINT_TIMER,
              "history": [{"id": "history-a", "timerId": "timer-a"}]}


def _command(index: int, timer: str, *, second: int | None = None) -> dict[str, Any]:
    at = index if second is None else second
    return {"id": f"command-{index:02d}", "timerId": timer, "type": "start",
            "occurredAt": f"2026-11-24T10:00:{at:02d}.000Z",
            "hlcWallMs": 1_000 + index, "hlcCounter": 0, "deviceId": "device-a"}


def _queues(commands: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    return {**empty_queues(), "commands": commands, "durationOperations": []}


FOLDED = [_command(1, "timer-a"), _command(2, "timer-a"), _command(3, "timer-b")]


def _checkpoint(kept: list[dict[str, Any]] | None = None) -> ProjectionCheckpoint:
    return ProjectionCheckpoint(
        source=SOURCE, base=CHECKPOINT,
        folded={**empty_queues(), "commands": list(FOLDED)},
        kept={**empty_queues(), "commands": kept or []})


def _request(later: list[dict[str, Any]], **base: Any) -> dict[str, Any]:
    return {"base": {**SOURCE, "durationsMs": {"focus": 1_800_000}, **base},
            "pending": _queues([*FOLDED, *later]), "now": "2026-11-24T11:00:00.000Z"}


def test_covered_request_replays_only_later_rows() -> None:
    later = [_command(4, "timer-b"), _command(5, "timer-c")]
    duration = {"id": "duration-1", "phase": "focus"}
    request = _request(later)
    request["pending"]["durationOperations"] = [duration]
    reduced = _checkpoint().reduce(request)
    assert reduced is not None
    assert reduced["pending"]["commands"] == later
    assert reduced["pending"]["durationOperations"] == [duration]
    assert reduced["base"]["canonicalTimer"] == CHECKPOINT_TIMER
    assert reduced["base"]["durationsMs"] == {"focus": 1_800_000}
    assert reduced["now"] == request["now"]


def test_moved_source_is_not_covered() -> None:
    assert _checkpoint().reduce(_request([], tasks=[{"id": "task-1"}])) is None
    assert _checkpoint().reduce(_request([], selectedTaskId="task-1")) is None


def test_row_ordered_before_a_folded_row_is_not_covered() -> None:
    early = {**_command(4, "timer-b"), "hlcWallMs": 1_002}
    assert _checkpoint().reduce(_request([early])) is None
    tied = {**_command(4, "timer-b"), "hlcWallMs": 1_003, "id": "command-00"}
    assert _checkpoint().reduce(_request([tied])) is None


def test_row_that_happened_before_a_folded_row_is_not_covered() -> None:
    assert _checkpoint().reduce(_request([_command(4, "timer-b", second=2)])) is None
    assert _checkpoint().reduce(_request([_command(4, "timer-b", second=3)])) is not None


def test_command_for_a_folded_finished_timer_is_not_covered() -> None:
    assert _checkpoint().reduce(_request([_command(4, "timer-a")])) is None


def test_kept_row_is_exempt_from_the_timer_rule() -> None:
    kept = _command(4, "timer-a")
    reduced = _checkpoint(kept=[kept]).reduce(_request([kept]))
    assert reduced is not None
    assert reduced["pending"]["commands"] == [kept]


def test_changed_missing_or_duplicated_rows_are_not_covered() -> None:
    changed = _request([])
    changed["pending"]["commands"][1] = {**FOLDED[1], "occurredAt": "2026-11-24T10:00:09.000Z"}
    assert _checkpoint().reduce(changed) is None
    missing = _request([])
    del missing["pending"]["commands"][0]
    assert _checkpoint().reduce(missing) is None
    duplicated = _request([dict(FOLDED[2])])
    assert _checkpoint().reduce(duplicated) is None


def test_malformed_time_is_not_covered() -> None:
    naive = {**_command(4, "timer-b"), "occurredAt": "2026-11-24T10:00:09"}
    assert _checkpoint().reduce(_request([naive])) is None


def test_oldest_chunk_takes_kept_rows_then_oldest_by_clock() -> None:
    commands = [_command(index, "timer-z") for index in range(FOLD_CHUNK + 10, 0, -1)]
    kept = commands[0]
    chunk = oldest_chunk(_queues(commands), {**empty_queues(), "commands": [kept]})
    chosen = chunk["commands"]
    assert len(chosen) == FOLD_CHUNK
    assert chosen[0] == kept
    assert {item["id"] for item in chosen[1:]} == {
        f"command-{index:02d}" for index in range(1, FOLD_CHUNK)}
    assert chosen == [item for item in commands if item in chosen]
