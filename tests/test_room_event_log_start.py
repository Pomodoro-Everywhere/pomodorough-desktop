"""A room moves from its record log to its own event log without losing state."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from test_room_event_log_scope import (
    NOW_MS,
    ROOM_TASK,
    SECRET,
    _account_log,
    _open_log,
    _task_titles,
    store,
)

from pomodorough.core import task_from_title
from pomodorough.event_log_runtime import _collect_legacy_actions
from pomodorough.storage import Store

__all__ = ["store"]

DURATIONS = {"focus": 1_800_000, "short_break": 300_000, "long_break": 900_000}
TODAY = "2026-08-06"


@pytest.fixture
def room(store: Store) -> Iterator[str]:
    """A room with a task, a plan, settings, a finished focus and a running one."""
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)
    store.queue_duration_operation("focus", DURATIONS["focus"], now_ms=NOW_MS + 4)
    store.set_auto_start_breaks(True)
    store.set_selected_task_id(ROOM_TASK["id"])
    _plan(store, ROOM_TASK["id"], NOW_MS + 5)
    _command(store, "start", NOW_MS + 10)
    _command(store, "finish", NOW_MS + 60_000)
    _command(store, "start", NOW_MS + 70_000)
    with patch("time.time", return_value=(NOW_MS + 80_000) / 1000):
        yield room_id


def _command(store: Store, kind: str, now_ms: int) -> None:
    timer = _projection(store)["canonicalTimer"]
    store.queue_command(kind, timer, "focus", DURATIONS, ROOM_TASK["id"], now_ms=now_ms)


def _plan(store: Store, task_id: str, now_ms: int) -> None:
    store.apply_day_plan_action(
        {"type": "plan", "taskId": task_id, "position": "first", "anchorTaskId": None},
        today=TODAY,
        now_ms=now_ms,
    )


def _projection(store: Store) -> dict[str, Any]:
    return store._projected_local_genesis()


def _shown(store: Store) -> dict[str, Any]:
    """What the room shows. Bookkeeping fields do not count."""
    state = _projection(store)
    timer = state["canonicalTimer"] or {}
    return {
        "timer": [timer.get(key) for key in ("id", "phase", "status", "taskId", "startedAt")],
        "history": [(item["id"], item["status"]) for item in state["history"]],
        "tasks": [(task["id"], task["title"]) for task in state["tasks"]],
        "plans": {
            plan["taskId"]: (plan["day"], plan["rank"], plan["estimate"])
            for plan in store.stored_task_plans()
        },
        "durations": state["durationsMs"],
        "autoStartBreaks": state["autoStartBreaks"],
        "selected": state["selectedTaskId"],
        "settings": store.load()["settings"],
    }


def _pending_dates(store: Store) -> list[int]:
    rows = store.connection.execute("SELECT at_ms FROM event_log_pending ORDER BY origin_seq")
    return [row["at_ms"] for row in rows]


def test_room_shows_the_same_state_on_its_own_log(store: Store, room: str) -> None:
    before = _shown(store)
    assert before["history"] and before["timer"][2] == "running"
    assert before["plans"][ROOM_TASK["id"]][0] == TODAY

    store.start_iroh_room_log()

    assert store.is_event_log_active()
    assert store.event_log_cutover()["roomId"] == room
    assert _shown(store) == before


def test_edits_not_yet_recorded_move_into_the_checkpoint(store: Store, room: str) -> None:
    late = task_from_title("Typed before a crash")
    with patch.object(store._replication_storage, "_capture_iroh_after_mutation"):
        store.queue_task_operation("upsert", late, now_ms=NOW_MS + 79_000)
        _plan(store, late["id"], NOW_MS + 79_001)
    assert _collect_legacy_actions(store.connection)
    before = _shown(store)
    assert late["id"] in before["plans"]

    store.start_iroh_room_log()

    assert _shown(store) == before
    assert _collect_legacy_actions(store.connection) == []
    assert _open_log(store) == []


def test_board_marks_move_into_the_log(store: Store, room: str) -> None:
    mark = {"taskId": ROOM_TASK["id"], "done": True, "editId": "mark-1", "updatedAtMs": NOW_MS + 6}

    store.start_iroh_room_log([mark])

    rows = store.v2_task_completions()
    assert [(row["taskId"], row["done"]) for row in rows] == [(ROOM_TASK["id"], True)]


def test_next_edit_is_dated_after_the_checkpoint(store: Store, room: str) -> None:
    account_log = _account_log(store)
    store.start_iroh_room_log()
    row = store.connection.execute("SELECT snapshot_json FROM event_log_meta").fetchone()
    checkpoint_ms = json.loads(row["snapshot_json"])["compactedAtMs"]

    store.queue_task_operation("upsert", task_from_title("Later"), now_ms=NOW_MS + 80_001)

    [edit_ms] = _pending_dates(store)
    assert edit_ms > checkpoint_ms
    assert _task_titles(store) == {"Account task", "Room task", "Later"}
    assert _account_log(store) == account_log


def test_estimate_of_a_planned_task_is_kept(store: Store, room: str) -> None:
    store.start_iroh_room_log()

    store.apply_day_plan_action(
        {"type": "estimate", "taskId": ROOM_TASK["id"], "estimate": 3},
        today=TODAY,
        now_ms=NOW_MS + 80_001,
    )

    assert _shown(store)["plans"][ROOM_TASK["id"]][2] == 3


@pytest.mark.parametrize("with_records", [True, False])
@pytest.mark.parametrize("reopen", ["select_mode", "activate_joined"])
def test_room_keeps_its_log_when_opened_again(
    store: Store, room: str, reopen: str, with_records: bool
) -> None:
    store.start_iroh_room_log()
    store.queue_task_operation("upsert", task_from_title("Later"), now_ms=NOW_MS + 80_001)
    shown, log = _shown(store), _open_log(store)
    store.set_replication_mode("centralized")
    assert _task_titles(store) == {"Account task"}
    if not with_records:
        with store._immediate_transaction():
            store.connection.execute("DELETE FROM iroh_records")

    if reopen == "select_mode":
        store.set_replication_mode("iroh")
    else:
        store.activate_joined_iroh_room(room)

    assert store.is_event_log_active()
    assert (_shown(store), _open_log(store)) == (shown, log)


def test_second_start_changes_nothing(store: Store, room: str) -> None:
    store.start_iroh_room_log()
    store.queue_task_operation("upsert", task_from_title("Later"), now_ms=NOW_MS + 80_001)
    shown, log = _shown(store), _open_log(store)

    store.start_iroh_room_log()

    assert (_shown(store), _open_log(store)) == (shown, log)


def test_log_ends_a_conflict_between_old_records(store: Store, room: str) -> None:
    with store._immediate_transaction():
        store.connection.execute(
            "UPDATE iroh_rooms SET conflict = ? WHERE room_id = ?", ('{"id":"x"}', room)
        )
    shown = _shown(store)

    store.start_iroh_room_log()

    assert _shown(store) == shown
    assert store.iroh_room(room)["conflict"] is None
    store.set_replication_mode("offline")
    store.set_replication_mode("iroh")
    assert store.active_iroh_room_id == room


def test_start_needs_an_open_room(store: Store) -> None:
    account_log = _account_log(store)

    with pytest.raises(ValueError, match="No Iroh room is active"):
        store.start_iroh_room_log()

    assert _account_log(store) == account_log


def test_log_of_a_room_opened_by_an_older_version_keeps_the_account_log(store: Store) -> None:
    account_log = _account_log(store)
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    store.set_replication_mode("centralized")
    with store._immediate_transaction():
        store._set_meta("activeIrohRoomId", room_id)
        store._set_meta("replicationMode", "iroh")

    store.start_iroh_room_log()

    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)
    room_log = _open_log(store)

    assert len(room_log) == 1
    assert _account_log(store) == account_log
    store.set_replication_mode("centralized")
    assert _open_log(store) == account_log
    assert _task_titles(store) == {"Account task"}
    store.set_replication_mode("iroh")
    assert _open_log(store) == room_log
