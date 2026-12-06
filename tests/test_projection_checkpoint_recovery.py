"""R55-D10 rework: folding always makes progress and a stale checkpoint fails closed.

Core folds only up to a boundary it accepts. A long session with a task
rename leaves the oldest rows without one, so a fixed oldest window folded
nothing forever and the queue grew without bound. A stored base that Core no
longer accepts made every projection and mutation raise. These tests pin
the fixes: the window grows until Core folds or until it holds every
retained row, one mutation makes a bounded number of Core calls, and a stale
base is reported, ignored and replaced while the full queue replays and no
pending row changes.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from test_projection_checkpoint import (
    RETAINED_BOUND,
    _change,
    _changes,
    _checkpoint_row,
    _full_replay,
    _now,
    _open,
    _pending_rows,
    _retained_rows,
    _row_count,
    _visible,
)

import pomodorough.projection_checkpoint_record as checkpoint_record
import pomodorough.storage as storage_module
import pomodorough.storage_projection_checkpoint as checkpoint_storage
from pomodorough.core import task_from_title
from pomodorough.projection_checkpoint import (
    FOLD_CHUNK,
    FOLD_THRESHOLD,
    ProjectionCheckpoint,
)
from pomodorough.shared_core import ProjectionCheckpointV1, SharedCoreOperationError
from pomodorough.storage import Store
from pomodorough.storage_projection_checkpoint import StaleProjectionCheckpoint


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    opened = _open(tmp_path / "profile.sqlite3")
    yield opened
    opened.close()


def _renamed_session(store: Store, step: int, toggles: int) -> int:
    """A task, a focus session renamed while it runs, many pauses, a clear.

    Core accepts no boundary inside this session, because a folded rename
    must come before the session start. A second task stays listed for
    ``_change`` to select. Returns the next free step.
    """
    store.queue_task_operation("upsert", task_from_title(f"Keep {step}"), now_ms=_now(step))
    store.queue_task_operation("upsert", task_from_title(f"Write {step}"), now_ms=_now(step))
    durations = store.load()["settings"]["durationsMs"]
    store.queue_command("start", None, "focus", durations, None, now_ms=_now(step + 1))
    task = store.projected_state(now_ms=_now(step + 2)).tasks[-1]
    store.queue_task_rename(task, task_from_title(f"Write more {step}"), now_ms=_now(step + 2))
    step += 3
    for _ in range(toggles):
        timer = store.projected_state(now_ms=_now(step)).canonical_timer
        command = "pause" if timer["status"] == "running" else "resume"
        store.queue_command(command, timer, "focus", durations, None, now_ms=_now(step))
        step += 1
    timer = store.projected_state(now_ms=_now(step)).canonical_timer
    store.queue_cancel_and_clear(timer, "focus", durations, None, now_ms=_now(step))
    return step + 1


def _retained_per_projection(store: Store, step: int) -> list[int]:
    """Retained rows of every Core projection in one change at ``step``."""
    seen: list[int] = []
    original = storage_module.apply_projection_v2

    def recording(core: Any, request: dict[str, Any]) -> Any:
        seen.append(_retained_rows(request))
        return original(core, request)

    with patch.object(storage_module, "apply_projection_v2", recording):
        _change(store, step)
        store.projected_state(now_ms=_now(step + 1))
    return seen


def _fold_calls(store: Store, step: int, result: Any = None) -> list[int]:
    """Chunk sizes of every fold call in one change at ``step``.

    ``result`` replaces Core's answer when given; it receives the input.
    """
    sizes: list[int] = []
    original = checkpoint_storage.checkpoint_projection_v1

    def recording(core: Any, request: dict[str, Any]) -> Any:
        sizes.append(_retained_rows(request))
        return original(core, request) if result is None else result(request)

    with patch.object(checkpoint_storage, "checkpoint_projection_v1", recording):
        _change(store, step)
    return sizes


def _no_fold(request: dict[str, Any]) -> ProjectionCheckpointV1:
    return ProjectionCheckpointV1(
        checkpoint=request["base"], folded={domain: [] for domain in request["pending"]})


def _account_backlog(store: Store, sessions: int) -> int:
    """Pending rows queued while signed in, where nothing folds, so signing
    out leaves them as an upgraded profile would. Returns the next step."""
    store.set_user({"id": "user-1"})
    step = 0
    for _ in range(sessions):
        step = _renamed_session(store, step, 12)
        _changes(store, step, step + 20)
        step += 20
    store.set_user(None)
    assert _checkpoint_row(store) is None
    return step


def test_renamed_session_does_not_stall_folding(store: Store) -> None:
    store.set_replication_mode("offline")
    step = _renamed_session(store, 0, 40)
    _changes(store, step, step + 110)
    seen = _retained_per_projection(store, step + 110)
    assert _row_count(store) > 150
    assert seen and max(seen) <= RETAINED_BOUND, seen
    assert _visible(store.projected_state(now_ms=_now(step + 112))) == _visible(
        _full_replay(store, _now(step + 112)))


def test_existing_backlog_folds_below_bound(store: Store) -> None:
    store.set_replication_mode("offline")
    step = _account_backlog(store, 12)
    assert _row_count(store) >= 339
    _change(store, step)
    seen = _retained_per_projection(store, step + 1)
    assert seen and max(seen) <= RETAINED_BOUND, seen
    assert _visible(store.projected_state(now_ms=_now(step + 3))) == _visible(
        _full_replay(store, _now(step + 3)))


def _foldable_rows(store: Store) -> int:
    return sum(len(rows) for table, rows in _pending_rows(store).items()
               if table != "pending_duration_operations")


def _folded_count(store: Store) -> int:
    row = store.connection.execute("SELECT item_ids FROM projection_checkpoint").fetchone()
    return 0 if row is None else sum(map(len, json.loads(row[0])["folded"].values()))


def test_zero_fold_grows_window_to_whole_queue_then_backs_off(store: Store) -> None:
    store.set_replication_mode("offline")
    step = _account_backlog(store, 3)
    sizes = _fold_calls(store, step, _no_fold)
    assert sizes[0] == FOLD_CHUNK
    assert all(later == min(2 * earlier, sizes[-1])
               for earlier, later in zip(sizes, sizes[1:], strict=False)), sizes
    assert sizes[-1] == _foldable_rows(store) > 2 * FOLD_CHUNK
    assert _checkpoint_row(store) is None
    # Backed off: no call until FOLD_THRESHOLD more rows are queued, then
    # the window starts small again.
    for offset in range(1, FOLD_THRESHOLD):
        assert _fold_calls(store, step + offset, _no_fold) == []
    assert _fold_calls(store, step + FOLD_THRESHOLD, _no_fold)[0] == FOLD_CHUNK


def test_uncovering_fold_result_ends_fold_without_a_row(store: Store) -> None:
    store.set_replication_mode("offline")
    step = _account_backlog(store, 3)
    # Core folds rows, but the candidate checkpoint does not cover the
    # request: it counts as no fold, and the window grows to the queue.
    with patch.object(ProjectionCheckpoint, "reduce", return_value=None):
        sizes = _fold_calls(store, step)
    assert 1 < len(sizes) <= checkpoint_storage.FOLDS_PER_MUTATION
    assert sizes[-1] == _foldable_rows(store)
    assert _checkpoint_row(store) is None
    assert _visible(store.projected_state(now_ms=_now(step + 1))) == _visible(
        _full_replay(store, _now(step + 1)))


def test_one_mutation_makes_bounded_fold_calls(store: Store) -> None:
    store.set_replication_mode("offline")
    step = _account_backlog(store, 6)
    with patch.object(checkpoint_storage, "FOLDS_PER_MUTATION", 2):
        assert len(_fold_calls(store, step)) == 2
    # The bound cut the drain short; the next mutation continues it.
    assert _foldable_rows(store) - _folded_count(store) > RETAINED_BOUND
    _change(store, step + 1)
    assert _foldable_rows(store) - _folded_count(store) <= RETAINED_BOUND


def _plain_backlog(store: Store, changes: int) -> int:
    """Pending rows queued while signed in, with no rename, so Core folds
    most windows once the profile signs out. Returns the next step."""
    store.set_user({"id": "user-1"})
    _changes(store, 0, changes)
    store.set_user(None)
    return changes


def test_commit_resets_the_window(store: Store) -> None:
    store.set_replication_mode("offline")
    step = _plain_backlog(store, 150)
    original = checkpoint_storage.checkpoint_projection_v1
    sizes: list[int] = []

    def first_folds_nothing(core: Any, request: dict[str, Any]) -> Any:
        sizes.append(_retained_rows(request))
        return _no_fold(request) if len(sizes) == 1 else original(core, request)

    with patch.object(checkpoint_storage, "checkpoint_projection_v1", first_folds_nothing):
        _change(store, step)
    # The empty first call doubled the window; the fold that followed
    # committed rows, so the next call starts small again.
    assert sizes[:3] == [FOLD_CHUNK, 2 * FOLD_CHUNK, FOLD_CHUNK], sizes


def test_one_mutation_makes_at_most_64_fold_calls(store: Store) -> None:
    store.set_replication_mode("offline")
    step = _plain_backlog(store, 200)
    # Two-row windows make the drain need more calls than the bound allows.
    with patch.object(checkpoint_storage, "FOLD_CHUNK", 2):
        assert len(_fold_calls(store, step)) == 64
        assert len(_fold_calls(store, step + 1)) > 0


def _stored_base(store: Store) -> dict[str, Any]:
    return json.loads(store.connection.execute(
        "SELECT checkpoint_base FROM projection_checkpoint").fetchone()[0])


def _retitled_task(base: dict[str, Any]) -> dict[str, Any]:
    """Shape-valid, so it decodes, but Core rejects a task whose ID does not
    derive from its title."""
    first, *rest = base["tasks"]
    return {**base, "tasks": [{**first, "title": f"{first['title']} edited"}, *rest]}


MALFORMED_BASES = {
    "empty": lambda base: {},
    "unknown field": lambda base: {**base, "futureField": 1},
    "timer missing fields": lambda base: {**base, "canonicalTimer": {"id": "x"}},
}
STALE_BASES = {**MALFORMED_BASES, "rejected by Core": _retitled_task}


def _store_base(store: Store, base: dict[str, Any]) -> None:
    with store.connection:
        store.connection.execute(
            "UPDATE projection_checkpoint SET checkpoint_base = ?", (json.dumps(base),))


def _assert_pending_kept(
    before: dict[str, list[tuple[Any, ...]]], after: dict[str, list[tuple[Any, ...]]]
) -> None:
    for table, rows in before.items():
        assert after[table][: len(rows)] == rows, table


def _stale_reports(captured: Any) -> list[StaleProjectionCheckpoint]:
    return [call.args[0] for call in captured.call_args_list
            if isinstance(call.args[0], StaleProjectionCheckpoint)]


@pytest.mark.parametrize("edit", MALFORMED_BASES.values(), ids=MALFORMED_BASES.keys())
def test_malformed_base_does_not_decode(store: Store, edit: Any) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 40)
    _store_base(store, edit(_stored_base(store)))
    row = checkpoint_record.ProjectionCheckpointRow(*store.connection.execute(
        "SELECT source_base, checkpoint_base, item_ids, items_sha256 "
        "FROM projection_checkpoint").fetchone())
    pending = store._projected_state_request(_now(40))["pending"]
    with pytest.raises(ValueError, match="base is malformed"):
        checkpoint_record.decode(row, pending)


@pytest.mark.parametrize("edit", STALE_BASES.values(), ids=STALE_BASES.keys())
def test_stale_base_fails_closed(tmp_path: Path, edit: Any) -> None:
    store = _open(tmp_path / "profile.sqlite3")
    store.set_replication_mode("offline")
    _changes(store, 0, 40)
    bad = edit(_stored_base(store))
    _store_base(store, bad)
    store.close()
    # A fresh process has no decoded cache, as after an upgrade or a crash.
    store = _open(tmp_path / "profile.sqlite3")
    try:
        before = _pending_rows(store)
        with patch.object(checkpoint_storage, "capture_exception") as captured:
            shown = store.projected_state(now_ms=_now(40))
            assert _visible(shown) == _visible(_full_replay(store, _now(40)))
            store.projected_state(now_ms=_now(40))
            _changes(store, 40, 45)
        reports = _stale_reports(captured)
        assert len(reports) == 1 and reports[0].__cause__ is not None
        _assert_pending_kept(before, _pending_rows(store))
        assert _row_count(store) == sum(map(len, before.values())) + 5
        if _checkpoint_row(store) is not None:
            assert _stored_base(store) != bad
        assert _visible(store.projected_state(now_ms=_now(46))) == _visible(
            _full_replay(store, _now(46)))
    finally:
        store.close()


def test_core_rejecting_a_fold_from_a_stored_checkpoint_discards_it(store: Store) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 40)
    assert _checkpoint_row(store) is not None
    before = _pending_rows(store)
    error = SharedCoreOperationError("projection.checkpoint.v1", "rejected base")
    step = 40
    with (
        patch.object(checkpoint_storage, "checkpoint_projection_v1", side_effect=error) as fold,
        patch.object(checkpoint_storage, "capture_exception") as captured,
    ):
        while fold.call_count == 0:
            _change(store, step)
            step += 1
    captured.assert_called_once_with(error)
    assert _checkpoint_row(store) is None
    _assert_pending_kept(before, _pending_rows(store))
    assert _visible(store.projected_state(now_ms=_now(step))) == _visible(
        _full_replay(store, _now(step)))
