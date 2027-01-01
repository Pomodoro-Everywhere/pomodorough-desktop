"""A device joins a room by taking its peer's copy of the room's event log."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from test_room_event_log_scope import NOW_MS, ROOM_TASK, SECRET, _task_titles, store
from test_ui import MemorySecretStore

from pomodorough.core import task_from_title
from pomodorough.event_log_sync import EventLogSyncStore
from pomodorough.shared_core import SharedCore, SharedCoreError
from pomodorough.storage import Store
from pomodorough.terminal import LocalTimer

__all__ = ["store"]

JOINER_TASK = task_from_title("Joiner's own task")


@pytest.fixture
def joiner(tmp_path: Path) -> Iterator[Store]:
    opened = Store(
        tmp_path / "joiner.sqlite3",
        shared_core=SharedCore(),
        iroh_secret_store=MemorySecretStore(),
    )
    try:
        opened.queue_task_operation("upsert", JOINER_TASK, now_ms=NOW_MS + 1)
        yield opened
    finally:
        opened.close()


@pytest.fixture
def room(store: Store) -> Iterator[str]:
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    with patch("time.time", return_value=(NOW_MS + 60_000) / 1000):
        store.start_iroh_room_log()
        store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 60_000)
        yield room_id


def _log(store: Store) -> EventLogSyncStore:
    return store._event_log_runtime._log_store()


def _own_titles(store: Store) -> list[str]:
    """Titles outside rooms, with the edits that wait for the server."""
    return [task["title"] for task in store._projected_local_genesis()["tasks"]]


def _prepare(joiner: Store, room_id: str) -> None:
    joiner.prepare_iroh_join(room_id, SECRET, None, "peer-a", "endpointa", now_ms=NOW_MS + 3)


def _send(sender: Store, receiver: Store, room_id: str) -> dict[str, Any]:
    hello = _log(receiver).build_iroh_hello(room_id, key_epoch=1)
    return _log(sender).build_iroh_delta(room_id, hello, key_epoch=1)


def _full_copy(sender: Store, room_id: str) -> dict[str, Any]:
    hello = {
        "type": "event_log_hello", "roomId": room_id, "deviceId": "new-device",
        "vectorClock": {}, "compactedClock": {},
    }
    return _log(sender).build_iroh_delta(room_id, hello, key_epoch=1)


def test_joined_room_shows_the_peers_state(store: Store, joiner: Store, room: str) -> None:
    _prepare(joiner, room)

    joiner.join_iroh_room_log(room, _full_copy(store, room))

    assert joiner.active_iroh_room_id == room
    assert joiner.is_event_log_active()
    assert _task_titles(joiner) == _task_titles(store)
    assert JOINER_TASK["title"] not in _task_titles(joiner)


def test_edits_in_a_joined_room_reach_the_peer(store: Store, joiner: Store, room: str) -> None:
    _prepare(joiner, room)
    joiner.join_iroh_room_log(room, _full_copy(store, room))
    reply = task_from_title("Reply from the joiner")
    joiner.queue_task_operation("upsert", reply, now_ms=NOW_MS + 60_001)

    assert _log(store).apply_iroh_delta(_send(joiner, store, room), NOW_MS + 60_002) == 1
    store._event_log_runtime.install_current_projection()

    assert reply["title"] in _task_titles(store)


def test_failed_join_changes_nothing(store: Store, joiner: Store, room: str) -> None:
    _prepare(joiner, room)
    broken = _full_copy(store, room)
    broken["events"] = [{**event, "originSeq": 0} for event in broken["events"]]
    assert broken["events"]

    with pytest.raises(SharedCoreError):
        joiner.join_iroh_room_log(room, broken)

    assert joiner.active_iroh_room_id is None
    assert joiner.replication_mode != "iroh"
    assert not joiner.is_event_log_active()
    assert _own_titles(joiner) == [JOINER_TASK["title"]]


def test_copy_of_another_room_is_refused(store: Store, joiner: Store, room: str) -> None:
    _prepare(joiner, room)

    with pytest.raises(ValueError, match="another room"):
        joiner.join_iroh_room_log(room, {**_full_copy(store, room), "roomId": "x"})

    assert joiner.active_iroh_room_id is None


def test_leaving_and_joining_again_keeps_edits_in_order(
    store: Store, joiner: Store, room: str
) -> None:
    """A device that deleted a room must not reuse its old event numbers."""
    _prepare(joiner, room)
    joiner.join_iroh_room_log(room, _full_copy(store, room))
    first = task_from_title("Before leaving")
    joiner.queue_task_operation("upsert", first, now_ms=NOW_MS + 60_001)
    _log(store).apply_iroh_delta(_send(joiner, store, room), NOW_MS + 60_002)
    joiner.leave_iroh_room()
    joiner.discard_inactive_iroh_room(room)
    assert _own_titles(joiner) == [JOINER_TASK["title"]]

    _prepare(joiner, room)
    joiner.join_iroh_room_log(room, _full_copy(store, room))
    second = task_from_title("After joining again")
    joiner.queue_task_operation("upsert", second, now_ms=NOW_MS + 60_003)
    _log(store).apply_iroh_delta(_send(joiner, store, room), NOW_MS + 60_004)
    store._event_log_runtime.install_current_projection()

    assert {first["title"], second["title"]} <= set(_task_titles(store))


def test_saved_record_room_keeps_its_records(store: Store, joiner: Store, room: str) -> None:
    joiner.create_iroh_room(SECRET, now_ms=NOW_MS + 4)
    joiner.leave_iroh_room()
    _prepare(joiner, room)

    joiner.join_iroh_room_log(room, _full_copy(store, room))

    assert {JOINER_TASK["title"], ROOM_TASK["title"]} <= set(_task_titles(joiner))


def test_new_snapshot_without_events_counts_as_a_change(
    store: Store, joiner: Store, room: str
) -> None:
    """The room is redrawn only after a change."""
    seeded = {**_full_copy(store, room), "events": []}
    assert seeded["snapshot"] is not None

    memory = sqlite3.connect(":memory:", isolation_level=None)
    fresh = EventLogSyncStore(memory, "fresh-device", joiner._event_log_runtime._core_call)

    assert fresh.apply_iroh_delta(seeded, NOW_MS + 60_000) == 1
    assert fresh.apply_iroh_delta(seeded, NOW_MS + 60_001) == 0


def _let_a_focus_run_out(store: Store) -> LocalTimer:
    started_ms = NOW_MS + 61_000
    ended_ms = started_ms + 40 * 60_000
    with patch("time.time", return_value=started_ms / 1000):
        timer = LocalTimer(store)
        timer.issue("start", now_ms=started_ms)
    with patch("time.time", return_value=ended_ms / 1000):
        timer.state(now_ms=ended_ms, auto_finish=True)
    return timer


def test_focus_that_runs_out_in_a_joined_room_is_finished(
    store: Store, joiner: Store, room: str
) -> None:
    _prepare(joiner, room)
    joiner.join_iroh_room_log(room, _full_copy(store, room))

    timer = _let_a_focus_run_out(joiner)

    assert [(row["phase"], row["status"]) for row in timer.history] == [("focus", "completed")]
    assert timer.selected_phase == "short_break"
    assert _task_titles(joiner) == _task_titles(store)


def test_focus_that_runs_out_keeps_a_room_once_held_as_records(
    store: Store, joiner: Store, room: str
) -> None:
    joiner.create_iroh_room(SECRET, now_ms=NOW_MS + 4)
    joiner.leave_iroh_room()
    _prepare(joiner, room)
    joiner.join_iroh_room_log(room, _full_copy(store, room))
    titles = _task_titles(joiner)
    assert ROOM_TASK["title"] in titles

    timer = _let_a_focus_run_out(joiner)

    assert [(row["phase"], row["status"]) for row in timer.history] == [("focus", "completed")]
    assert timer.selected_phase == "short_break"
    assert _task_titles(joiner) == titles


def test_a_task_deleted_by_the_peer_is_no_longer_selected(
    store: Store, joiner: Store, room: str
) -> None:
    _prepare(joiner, room)
    joiner.join_iroh_room_log(room, _full_copy(store, room))
    joiner.set_selected_task_id(ROOM_TASK["id"], now_ms=NOW_MS + 60_001)
    assert joiner.load()["settings"]["selectedTaskId"] == ROOM_TASK["id"]
    store.queue_task_operation("delete", ROOM_TASK, now_ms=NOW_MS + 60_002)

    _log(joiner).apply_iroh_delta(_send(store, joiner, room), NOW_MS + 60_003)
    joiner._event_log_runtime.install_current_projection()

    assert ROOM_TASK["title"] not in _task_titles(joiner)
    assert joiner.load()["settings"]["selectedTaskId"] is None


def test_a_refused_peer_edit_changes_nothing(store: Store, joiner: Store, room: str) -> None:
    _prepare(joiner, room)
    joiner.join_iroh_room_log(room, _full_copy(store, room))
    store.queue_task_operation("delete", ROOM_TASK, now_ms=NOW_MS + 60_002)
    delta = _send(store, joiner, room)
    before = list(joiner.connection.iterdump())

    with (
        patch.object(SharedCore, "dispatch", side_effect=SharedCoreError("injected")),
        pytest.raises(SharedCoreError, match="injected"),
    ):
        _log(joiner).apply_iroh_delta(delta, NOW_MS + 60_003)

    assert list(joiner.connection.iterdump()) == before
    assert ROOM_TASK["title"] in _task_titles(joiner)
