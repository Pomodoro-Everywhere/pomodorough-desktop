"""R55-D10 follow-up: a stale checkpoint is reported once, and only when it is stale.

``StaleProjectionCheckpoint`` blames the stored checkpoint. It must not fire
when Core rejects the request itself, because the full replay fails the same
way and the checkpoint is still good. A rollback that brings a rejected row
back must not report it again. Decode errors name the stored base, not the
``projection.apply.v2`` output whose validators they share.
"""

from __future__ import annotations

import copy
import sqlite3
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
    _visible,
)
from test_projection_checkpoint_recovery import (
    MALFORMED_BASES,
    _retained_per_projection,
    _retitled_task,
    _stale_reports,
    _store_base,
    _stored_base,
)

import pomodorough.projection_checkpoint_record as checkpoint_record
import pomodorough.storage_projection_checkpoint as checkpoint_storage
from pomodorough.shared_core import SharedCoreABIError, checkpoint_projection_v1
from pomodorough.storage import Store


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    opened = _open(tmp_path / "profile.sqlite3")
    yield opened
    opened.close()


def _with_invalid_task_operation(request: dict[str, Any]) -> dict[str, Any]:
    """``request`` plus a newest task operation whose ID does not derive from
    its title, which Core rejects with or without the checkpoint."""
    invalid = copy.deepcopy(request)
    operations = invalid["pending"]["taskOperations"]
    operations.append({**operations[-1], "id": "invalid-operation", "taskId": "not-derived"})
    return invalid


def test_core_rejecting_the_request_does_not_blame_the_checkpoint(store: Store) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 40)
    request = _with_invalid_task_operation(store._projected_state_request(_now(40)))
    assert store._projection_checkpoint.reduce(request) is not request
    with patch.object(checkpoint_storage, "capture_exception") as captured:
        with pytest.raises(ValueError, match="invalid task identity or title"):
            store._apply_projection(request)
        # The checkpoint stays in use: the next change neither discards it
        # nor replays the full queue.
        seen = _retained_per_projection(store, 40)
    captured.assert_not_called()
    assert seen and max(seen) <= RETAINED_BOUND, seen
    assert _checkpoint_row(store) is not None
    assert _visible(store.projected_state(now_ms=_now(42))) == _visible(
        _full_replay(store, _now(42)))


def _reopened_with_rejected_base(tmp_path: Path) -> Store:
    """A profile whose stored base Core rejects, opened by a fresh process."""
    path = tmp_path / "profile.sqlite3"
    store = _open(path)
    store.set_replication_mode("offline")
    _changes(store, 0, 40)
    _store_base(store, _retitled_task(_stored_base(store)))
    store.close()
    return _open(path)


def test_rolled_back_discard_does_not_report_the_row_again(tmp_path: Path) -> None:
    store = _reopened_with_rejected_base(tmp_path)
    try:
        rejected = _checkpoint_row(store)
        error = sqlite3.OperationalError("disk I/O error")
        with patch.object(checkpoint_storage, "capture_exception") as captured:
            store.projected_state(now_ms=_now(40))
            # The fold deletes the rejected row, then its write fails, and
            # the savepoint rollback brings the row back.
            with patch.object(checkpoint_record, "encode", side_effect=error):
                _change(store, 40)
            assert _checkpoint_row(store) == rejected
            shown = store.projected_state(now_ms=_now(41))
            assert _visible(shown) == _visible(_full_replay(store, _now(41)))
            _change(store, 41)
        assert len(_stale_reports(captured)) == 1
        assert error in [call.args[0] for call in captured.call_args_list]
        # The next fold deletes it for good.
        assert _checkpoint_row(store) != rejected
    finally:
        store.close()


@pytest.mark.parametrize("edit", MALFORMED_BASES.values(), ids=MALFORMED_BASES.keys())
def test_decode_error_names_the_stored_base(store: Store, edit: Any) -> None:
    store.set_replication_mode("offline")
    _changes(store, 0, 40)
    _store_base(store, edit(_stored_base(store)))
    row = checkpoint_record.ProjectionCheckpointRow(*_checkpoint_row(store)[1:])
    pending = store._projected_state_request(_now(40))["pending"]
    with pytest.raises(ValueError, match="base is malformed") as raised:
        checkpoint_record.decode(row, pending)
    cause = raised.value.__cause__
    assert isinstance(cause, SharedCoreABIError)
    assert str(cause).startswith("malformed stored checkpoint base: "), cause
    assert "projection.apply.v2" not in str(cause)


class _MalformedCheckpointCore:
    def dispatch(self, operation: str, input_value: object) -> object:
        assert operation == "projection.checkpoint.v1"
        return {"checkpoint": {}, "folded": {}}


def test_checkpoint_output_error_names_its_operation() -> None:
    with pytest.raises(SharedCoreABIError) as raised:
        checkpoint_projection_v1(_MalformedCheckpointCore(), {})
    assert str(raised.value) == (
        "malformed projection.checkpoint.v1 output: "
        "malformed checkpoint base: checkpoint has invalid fields")

