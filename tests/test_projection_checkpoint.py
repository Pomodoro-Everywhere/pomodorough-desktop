"""R55-D10: signed-out and on-device profiles fold settled rows.

A profile that nothing syncs yet keeps every pending row, so before R55-D10
each projection replayed the whole queue through Shared Core and every change
cost more than the last. Shared Core's ``projection.checkpoint.v1`` folds
settled rows into a base; Desktop stores which rows it folded and replays only
the rest. These tests pin the four promises: folding happens only where
nothing will sync the rows, a later sign-in or Iroh room sees every row with
the same result as the no-checkpoint path, a failed or interrupted fold never
loses or half-writes anything, and pending rows keep their order and UUIDs.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import pomodorough.projection_checkpoint_record as checkpoint_record
import pomodorough.storage as storage_module
from pomodorough.core import task_from_title
from pomodorough.shared_core import SharedCore, SharedCoreOperationError, apply_projection_v2
from pomodorough.storage import Store
from room_records import room_operations

BASE_MS = 1_795_000_000_000
PENDING_TABLES = (
    "pending_commands",
    "pending_task_operations",
    "pending_duration_operations",
    "pending_auto_start_operations",
    "pending_selected_task_operations",
)
FOLDABLE = ("commands", "taskOperations", "autoStartOperations", "selectedTaskOperations")
# FOLD_THRESHOLD is 8; Core may keep a few rows it cannot fold yet.
RETAINED_BOUND = 24


class MemorySecretStore:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def load(self, key: str) -> bytes | None:
        return self.values.get(key)

    def save(self, key: str, value: bytes) -> None:
        self.values[key] = value

    def delete(self, key: str) -> None:
        self.values.pop(key, None)


class Crash(BaseException):
    """Stands in for the process dying in the middle of a fold."""


def _open(path: Path) -> Store:
    return Store(path, shared_core=SharedCore(), iroh_secret_store=MemorySecretStore())


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    opened = _open(tmp_path / "profile.sqlite3")
    yield opened
    opened.close()


def _now(step: int) -> int:
    return BASE_MS + step * 1_000


def _change(store: Store, step: int) -> None:
    """One local mutation: a timer command, a task, or a selection."""
    if step % 10 == 4:
        store.queue_task_operation("upsert", task_from_title(f"Task {step}"), now_ms=_now(step))
        return
    if step % 10 == 8:
        task_id = store.projected_state(now_ms=_now(step)).tasks[-1]["id"]
        store.set_selected_task_id(task_id, now_ms=_now(step))
        return
    timer = store.projected_state(now_ms=_now(step)).canonical_timer
    status = None if timer is None else timer["status"]
    if status == "running":
        command = "cancel" if step % 3 == 0 else "pause"
    elif status == "paused":
        command = "resume"
    else:
        command = "start"
    durations = store.load()["settings"]["durationsMs"]
    queued = store.queue_command(
        command, None if command == "start" else timer, "focus", durations, now_ms=_now(step))
    assert queued is not None, f"step {step}: {command} was not queued"


def _changes(store: Store, start: int, stop: int) -> None:
    for step in range(start, stop):
        _change(store, step)


def _checkpoint_row(store: Store) -> tuple[Any, ...] | None:
    row = store.connection.execute("SELECT * FROM projection_checkpoint").fetchone()
    return None if row is None else tuple(row)


def _pending_rows(store: Store) -> dict[str, list[tuple[Any, ...]]]:
    return {
        table: [tuple(row) for row in store.connection.execute(
            f"SELECT * FROM {table} ORDER BY rowid")]
        for table in PENDING_TABLES
    }


def _row_count(store: Store) -> int:
    return sum(map(len, _pending_rows(store).values()))


def _visible(projection: Any) -> tuple[Any, ...]:
    """What a projection shows; outcomes and winners cover only replayed rows."""
    return (projection.canonical_timer, projection.history, projection.tasks,
            projection.durations_ms, projection.auto_start_breaks,
            projection.selected_task_id)


def _full_replay(store: Store, now_ms: int) -> Any:
    return apply_projection_v2(store._shared_core, store._projected_state_request(now_ms))


def _retained_rows(request: dict[str, Any]) -> int:
    return sum(len(request["pending"][domain]) for domain in FOLDABLE)


def _twin_without_checkpoint(store: Store, path: Path) -> Store:
    store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copyfile(store.path, path)
    twin = _open(path)
    with twin.connection:
        twin.connection.execute("DELETE FROM projection_checkpoint")
    return twin


def test_offline_projection_cost_stays_bounded(store: Store) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 80)
    seen: list[int] = []
    original = storage_module.apply_projection_v2

    def recording(core: Any, request: dict[str, Any]) -> Any:
        seen.append(_retained_rows(request))
        return original(core, request)

    with patch.object(storage_module, "apply_projection_v2", recording):
        store.projected_state(now_ms=_now(80))
        _change(store, 80)
    pending = sum(len(rows) for rows in _pending_rows(store).values())
    assert pending > 70
    assert seen and max(seen) <= RETAINED_BOUND, seen


@pytest.mark.parametrize("mode", ["offline", "centralized"])
def test_signed_out_fold_matches_full_replay(store: Store, mode: str) -> None:
    store.set_replication_mode(mode)
    for step in range(60):
        _change(store, step)
        now_ms = _now(step) + 500
        assert _visible(store.projected_state(now_ms=now_ms)) == _visible(
            _full_replay(store, now_ms)), step
    assert _checkpoint_row(store) is not None
    # A projection long after the last change lets deadlines pass too.
    later = _now(60) + 3 * 60 * 60_000
    assert _visible(store.projected_state(now_ms=later)) == _visible(
        _full_replay(store, later))


def test_account_profile_never_folds(store: Store) -> None:
    store.set_user({"id": "user-1"})
    _changes(store, 0, 30)
    assert _checkpoint_row(store) is None


def test_iroh_room_never_folds(store: Store) -> None:
    store.create_iroh_room(bytes(range(32)), "Desk", now_ms=_now(0))
    _changes(store, 1, 30)
    assert store.replication_mode == "iroh"
    assert _checkpoint_row(store) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("canonicalHead", {"wallMs": 1, "counter": 0}),
        ("pendingSync", {"requestId": "request-1"}),
        ("pendingResolution", {"requestId": "request-1"}),
        ("accountDeletionCleanup", {"userId": "user-1"}),
        ("replicationMode", "iroh"),
    ],
)
def test_sync_state_makes_profile_ineligible(store: Store, key: str, value: Any) -> None:
    assert store._projection_checkpoint_eligible()
    store.set_meta(key, value)
    assert not store._projection_checkpoint_eligible()


def test_unreadable_metadata_makes_profile_ineligible(store: Store) -> None:
    with store.connection:
        store.connection.execute(
            "INSERT INTO meta(key, value) VALUES ('pendingSync', '{') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value")
    assert not store._projection_checkpoint_eligible()


def test_stored_checkpoint_is_ignored_once_profile_is_ineligible(store: Store) -> None:
    _changes(store, 0, 40)
    assert _checkpoint_row(store) is not None
    store.set_meta("pendingSync", {"requestId": "request-1"})
    request = store._projected_state_request(_now(40))
    assert store._projection_checkpoint.reduce(request) is request


def test_sign_in_uploads_every_row_like_no_checkpoint(store: Store, tmp_path: Path) -> None:
    _changes(store, 0, 45)
    assert _checkpoint_row(store) is not None
    twin = _twin_without_checkpoint(store, tmp_path / "twin.sqlite3")
    try:
        store.set_user({"id": "user-1"})
        twin.set_user({"id": "user-1"})
        assert _checkpoint_row(store) is None
        payload = store.sync_payload()
        assert payload == twin.sync_payload()
        ids = [row[0] for row in _pending_rows(store)["pending_commands"]]
        assert [command["id"] for command in payload["commands"]] == ids
        assert _visible(store.projected_state(now_ms=_now(46))) == _visible(
            twin.projected_state(now_ms=_now(46)))
    finally:
        twin.close()


def test_iroh_room_sees_every_row_like_no_checkpoint(store: Store, tmp_path: Path) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 45)
    assert _checkpoint_row(store) is not None
    before = _pending_rows(store)
    shown = _visible(store.projected_state(now_ms=_now(46)))
    twin = _twin_without_checkpoint(store, tmp_path / "twin.sqlite3")
    try:
        secret = bytes(range(32))
        room = store.create_iroh_room(secret, "Desk", now_ms=_now(46))
        assert twin.create_iroh_room(secret, "Desk", now_ms=_now(46)) == room
        genesis = [{"domain": "genesis", "id": "genesis"}]
        assert room_operations(store, room, genesis) == room_operations(twin, room, genesis)
    finally:
        twin.close()
    store.leave_iroh_room()
    assert _pending_rows(store) == before
    assert _checkpoint_row(store) is None
    assert _visible(store.projected_state(now_ms=_now(46))) == shown


def test_folds_never_change_pending_rows(store: Store) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 12)
    early = _pending_rows(store)
    _changes(store, 12, 60)
    late = _pending_rows(store)
    assert _checkpoint_row(store) is not None
    for table in PENDING_TABLES:
        assert late[table][: len(early[table])] == early[table], table
    payloads = [row[2] for row in late["pending_commands"]]
    assert len(set(row[0] for row in late["pending_commands"])) == len(payloads)


def test_interrupted_fold_rolls_back_with_its_mutation(store: Store, tmp_path: Path) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 8)
    before = _pending_rows(store)
    assert _checkpoint_row(store) is None
    # The ninth row is the first fold; the crash takes its mutation with it.
    with patch("pomodorough.projection_checkpoint_record.encode", side_effect=Crash):
        with pytest.raises(Crash):
            _change(store, 8)
    assert _pending_rows(store) == before
    assert _checkpoint_row(store) is None
    store.close()
    reopened = _open(store.path)
    try:
        assert _pending_rows(reopened) == before
        _change(reopened, 8)
        assert _checkpoint_row(reopened) is not None
        assert _visible(reopened.projected_state(now_ms=_now(10))) == _visible(
            _full_replay(reopened, _now(10)))
    finally:
        reopened.close()


def test_storage_failure_keeps_mutation_and_backs_off(store: Store) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 8)
    before = _row_count(store)
    error = sqlite3.OperationalError("disk I/O error")
    with (
        patch("pomodorough.projection_checkpoint_record.encode", side_effect=error) as encode,
        patch("pomodorough.storage_projection_checkpoint.capture_exception") as captured,
    ):
        _changes(store, 8, 12)
    assert encode.call_count == 1
    captured.assert_called_once_with(error)
    assert _checkpoint_row(store) is None
    # Every one of the four mutations committed.
    assert _row_count(store) >= before + 4
    assert not store.connection.in_transaction


def test_core_failure_keeps_mutation(store: Store) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 8)
    before = _row_count(store)
    error = SharedCoreOperationError("projection.checkpoint.v1", "rejected input")
    with (
        patch("pomodorough.storage_projection_checkpoint.checkpoint_projection_v1",
              side_effect=error),
        patch("pomodorough.storage_projection_checkpoint.capture_exception") as captured,
    ):
        _change(store, 8)
    captured.assert_called_once_with(error)
    assert _checkpoint_row(store) is None
    assert _row_count(store) > before


def _folded_ids(store: Store, domain: str) -> list[str]:
    row = store.connection.execute("SELECT item_ids FROM projection_checkpoint").fetchone()
    return json.loads(row[0])["folded"][domain]


def _rename_folded_task(store: Store) -> str:
    """Edit a folded task row in place, as a stale checkpoint would see it."""
    task_id = _folded_ids(store, "taskOperations")[0]
    payload = json.loads(store.connection.execute(
        "SELECT payload FROM pending_task_operations WHERE id = ?", (task_id,)).fetchone()[0])
    renamed = task_from_title("Renamed outside the checkpoint")
    payload["taskId"], payload["title"] = renamed["id"], renamed["title"]
    with store.connection:
        store.connection.execute(
            "UPDATE pending_task_operations SET payload = ? WHERE id = ?",
            (json.dumps(payload, separators=(",", ":")), task_id))
    return payload["title"]


def test_changed_folded_row_replays_full_queue(store: Store) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 40)
    title = _rename_folded_task(store)
    shown = store.projected_state(now_ms=_now(41))
    assert _visible(shown) == _visible(_full_replay(store, _now(41)))
    assert title in {task["title"] for task in shown.tasks}
    store.close()
    # A fresh process has no decoded cache; the digest alone must catch it.
    reopened = _open(store.path)
    try:
        shown = reopened.projected_state(now_ms=_now(41))
        assert _visible(shown) == _visible(_full_replay(reopened, _now(41)))
        assert title in {task["title"] for task in shown.tasks}
        stale = _checkpoint_row(reopened)
        _change(reopened, 40)
        assert _checkpoint_row(reopened) != stale
        assert _visible(reopened.projected_state(now_ms=_now(42))) == _visible(
            _full_replay(reopened, _now(42)))
    finally:
        reopened.close()


def test_failed_second_fold_rolls_back_the_first(store: Store) -> None:
    store.set_replication_mode("offline")
    # An account profile does not fold, so signing out leaves a long backlog
    # that the next change folds in more than one Core call.
    store.set_user({"id": "user-1"})
    _changes(store, 0, 45)
    store.set_user(None)
    assert _checkpoint_row(store) is None
    error = sqlite3.OperationalError("disk I/O error")
    with (
        patch("pomodorough.projection_checkpoint_record.encode",
              side_effect=_first_then(checkpoint_record.encode, error)) as encode,
        patch("pomodorough.storage_projection_checkpoint.capture_exception") as captured,
    ):
        _change(store, 45)
    assert encode.call_count == 2
    captured.assert_called_once_with(error)
    assert _checkpoint_row(store) is None
    assert _visible(store.projected_state(now_ms=_now(46))) == _visible(
        _full_replay(store, _now(46)))


def _first_then(call: Any, error: BaseException) -> Any:
    calls = iter((call,))

    def side_effect(*args: Any) -> Any:
        real = next(calls, None)
        if real is None:
            raise error
        return real(*args)

    return side_effect


def test_unreadable_checkpoint_is_reported_and_ignored(store: Store) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 40)
    with store.connection:
        store.connection.execute("UPDATE projection_checkpoint SET item_ids = '{'")
    with patch("pomodorough.storage_projection_checkpoint.capture_exception") as captured:
        shown = store.projected_state(now_ms=_now(41))
    assert captured.call_count == 1
    assert _visible(shown) == _visible(_full_replay(store, _now(41)))


def test_account_reset_and_sign_in_drop_checkpoint(store: Store) -> None:
    _changes(store, 0, 40)
    assert _checkpoint_row(store) is not None
    store.set_user({"id": "user-1"})
    assert _checkpoint_row(store) is None
    store.set_user(None)
    _changes(store, 40, 60)
    assert _checkpoint_row(store) is not None
    store.reset_account_data()
    assert _checkpoint_row(store) is None
