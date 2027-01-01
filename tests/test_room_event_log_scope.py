"""An account's event log and a room's edits stay apart.

A room created from an account on Sync v2 used to inherit the account's active
event log marker. Its edits went to the account's log and never reached the
room's peers.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon
from test_ui import FakeCloud, MemorySecretStore

from pomodorough.core import task_from_title
from pomodorough.event_log_runtime import validate_v2_page
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store
from pomodorough.ui import MainWindow

NOW_MS = 1_786_000_000_000
SECRET = bytes(range(32))
ACCOUNT_TASK = task_from_title("Account task")
ROOM_TASK = task_from_title("Room task")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with patch("time.time", return_value=NOW_MS / 1000):
        opened = Store(
            tmp_path / "state.sqlite3",
            shared_core=SharedCore(),
            iroh_secret_store=MemorySecretStore(),
        )
        try:
            _activate_account_event_log(opened, "first")
            opened.queue_task_operation("upsert", ACCOUNT_TASK, now_ms=NOW_MS + 1)
            yield opened
        finally:
            opened.close()


def _activate_account_event_log(store: Store, user_id: str) -> None:
    store.begin_event_log_adoption(0, user={"id": user_id})
    request = store.v2_sync_payload()
    store.apply_v2_sync(
        {
            "logEpoch": 1, "baseSeq": 0, "headSeq": 0, "hasMore": False,
            "serverTimeMs": int(time.time() * 1000), "reset": False,
            "acks": [], "events": [],
        },
        request,
    )
    assert store.is_event_log_active()


def _open_log(store: Store) -> list[str]:
    rows = store.connection.execute("SELECT id FROM event_log_pending ORDER BY id")
    return [row["id"] for row in rows]


def _parked_log(store: Store, scope: str) -> list[str]:
    row = store.connection.execute(
        "SELECT payload FROM event_log_parked WHERE scope = ?", (scope,)
    ).fetchone()
    if row is None:
        return []
    pending = json.loads(row["payload"])["tables"].get("event_log_pending", {"rows": []})
    return sorted(event[0] for event in pending["rows"])


def _account_log(store: Store) -> list[str]:
    if store.active_iroh_room_id is None:
        return _open_log(store)
    return _parked_log(store, "account")


def _give_the_room_an_event_log(store: Store, room_id: str) -> None:
    """Stands in for the room's own cutover, which marks the log with its room."""
    marker = {"ownerId": None, "revision": 0, "active": True, "roomId": room_id}
    with store._immediate_transaction():
        store._set_meta("eventLogCutover", marker)


def _room_task_edits(store: Store, room_id: str) -> list[str]:
    """The task edits a room holds before it has an event log, open or saved."""
    if store.active_iroh_room_id == room_id:
        workspace = store._workspace_storage.capture()
    else:
        row = store.connection.execute(
            "SELECT workspace FROM iroh_rooms WHERE room_id = ?", (room_id,)
        ).fetchone()
        workspace = json.loads(row["workspace"])
    rows = workspace["tables"]["pending_task_operations"]
    return [json.loads(row["payload"])["title"] for row in rows]


def _empty_room_copy(room_id: str) -> dict[str, Any]:
    """What a peer sends when its copy of the room has nothing new."""
    return {"type": "event_log_delta", "roomId": room_id, "keyEpoch": 1, "events": []}


def _task_titles(store: Store) -> set[str]:
    return {task["title"] for task in store._projected_local_genesis()["tasks"]}


def test_room_edit_goes_to_the_room_and_not_to_the_account(store: Store) -> None:
    account_log = _account_log(store)
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)

    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)

    assert not store.is_event_log_active()
    assert _room_task_edits(store, room_id) == ["Room task"]
    assert _account_log(store) == account_log
    assert _task_titles(store) == {"Account task", "Room task"}


def test_account_log_continues_after_leaving_the_room(store: Store) -> None:
    account_log = _account_log(store)
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)

    store.set_replication_mode("centralized")

    assert store.is_event_log_active()
    assert _task_titles(store) == {"Account task"}
    store.queue_task_operation("upsert", task_from_title("Later"), now_ms=NOW_MS + 4)
    assert len(_account_log(store)) == len(account_log) + 1
    assert _room_task_edits(store, room_id) == ["Room task"]


def test_room_saved_with_the_account_marker_records_its_next_edit(store: Store) -> None:
    marker = store.event_log_cutover()
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    account_log = _account_log(store)
    with store._immediate_transaction():
        store._set_meta("eventLogCutover", marker)

    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)

    assert _room_task_edits(store, room_id) == ["Room task"]
    assert _account_log(store) == account_log


def test_sign_out_in_a_room_removes_the_account_log(store: Store) -> None:
    store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)

    store.reset_account_data()

    store.set_replication_mode("centralized")
    assert _account_log(store) == []
    _activate_account_event_log(store, "second")
    assert store.v2_sync_payload()["push"] == []
    assert _task_titles(store) == set()


def test_each_room_and_the_account_keep_their_own_log(store: Store) -> None:
    account_log = _account_log(store)
    first = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    assert _open_log(store) == []
    _give_the_room_an_event_log(store, first)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)
    first_log = _open_log(store)
    assert len(first_log) == 1

    second = store.create_iroh_room(bytes(reversed(SECRET)), now_ms=NOW_MS + 4)
    assert store.active_iroh_room_id == second
    assert _open_log(store) == []
    assert _parked_log(store, f"room:{first}") == first_log
    assert _account_log(store) == account_log

    store.join_iroh_room_log(first, _empty_room_copy(first))
    assert _open_log(store) == first_log
    assert store.is_event_log_active()


OTHER_SECRET = bytes(reversed(SECRET))


def test_a_room_created_inside_another_room_returns_to_the_account(store: Store) -> None:
    first = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)

    store.create_iroh_room(OTHER_SECRET, now_ms=NOW_MS + 4)
    assert _task_titles(store) == {"Account task", "Room task"}
    store.set_replication_mode("centralized")

    assert _task_titles(store) == {"Account task"}
    assert store.is_event_log_active()
    assert _room_task_edits(store, first) == ["Room task"]


def test_a_room_activated_inside_another_room_returns_to_the_account(store: Store) -> None:
    first = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    store.set_replication_mode("centralized")
    second = store.create_iroh_room(OTHER_SECRET, now_ms=NOW_MS + 4)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 5)

    store.join_iroh_room_log(first, _empty_room_copy(first))
    assert _task_titles(store) == {"Account task"}
    assert _room_task_edits(store, second) == ["Room task"]
    store.queue_task_operation("upsert", task_from_title("First room"), now_ms=NOW_MS + 6)
    store.set_replication_mode("centralized")

    assert _task_titles(store) == {"Account task"}


def test_activating_the_open_room_again_returns_to_the_account(store: Store) -> None:
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)

    store.join_iroh_room_log(room_id, _empty_room_copy(room_id))
    assert _task_titles(store) == {"Account task", "Room task"}
    store.set_replication_mode("centralized")

    assert _task_titles(store) == {"Account task"}


def test_a_late_account_response_does_not_land_in_the_room_log(store: Store) -> None:
    request = store.v2_sync_payload()
    events = [{**event, "seq": seq} for seq, event in enumerate(request["push"], 1)]
    acks = [{"id": event["id"], "status": "accepted", "seq": event["seq"]} for event in events]
    response = {
        "logEpoch": 1, "baseSeq": 0, "headSeq": len(events), "hasMore": False,
        "serverTimeMs": NOW_MS + 5, "reset": False, "acks": acks, "events": events,
    }
    validate_v2_page(response, request)
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    _give_the_room_an_event_log(store, room_id)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)
    room_log, cursor = _open_log(store), store.event_log_cursor()

    with pytest.raises(ValueError, match="Event log cutover not started"):
        store.apply_v2_sync(response, request)

    assert (_open_log(store), store.event_log_cursor()) == (room_log, cursor)
    with pytest.raises(ValueError, match="Event log cutover not started"):
        store.v2_sync_payload()


def test_the_account_log_returns_with_its_place_and_healing_state(store: Store) -> None:
    with store._immediate_transaction():
        store._set_meta("eventLogDivergenceHealing", True)
        store.connection.execute("UPDATE event_log_meta SET last_seq = 7")
    before = dict(store.connection.execute("SELECT * FROM event_log_meta").fetchone())

    store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    assert store.get_meta("eventLogDivergenceHealing", None) is False
    store.set_replication_mode("centralized")

    after = dict(store.connection.execute("SELECT * FROM event_log_meta").fetchone())
    assert after == before
    assert store.get_meta("eventLogDivergenceHealing", None) is True


def test_sign_out_in_a_room_keeps_the_room_log(store: Store) -> None:
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    _give_the_room_an_event_log(store, room_id)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)
    room_log = _open_log(store)

    store.reset_account_data()

    assert len(room_log) == 1
    assert _open_log(store) == room_log
    assert store.is_event_log_active()
    assert _account_log(store) == []


def test_sign_out_outside_a_room_keeps_the_room_log(store: Store) -> None:
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    _give_the_room_an_event_log(store, room_id)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)
    room_log = _open_log(store)
    store.set_replication_mode("centralized")

    store.reset_account_data()

    assert _account_log(store) == []
    store.set_replication_mode("iroh")
    assert _open_log(store) == room_log


def test_a_discarded_room_leaves_no_log(store: Store) -> None:
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    _give_the_room_an_event_log(store, room_id)
    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)
    store.set_replication_mode("centralized")
    assert len(_parked_log(store, f"room:{room_id}")) == 1

    store.discard_inactive_iroh_room(room_id)

    assert _parked_log(store, f"room:{room_id}") == []


@pytest.mark.parametrize("sign_out", [False, True])
def test_a_room_opened_by_an_older_version_still_holds_the_account_log(
    store: Store, sign_out: bool
) -> None:
    account_log = _account_log(store)
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    store.set_replication_mode("centralized")
    with store._immediate_transaction():
        store._set_meta("activeIrohRoomId", room_id)
        store._set_meta("replicationMode", "iroh")

    if sign_out:
        store.reset_account_data()
    store.set_replication_mode("centralized")

    assert _account_log(store) == ([] if sign_out else account_log)


@pytest.fixture
def window(store: Store) -> Iterator[MainWindow]:
    app = QApplication.instance() or QApplication([])
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        opened = MainWindow(store, FakeCloud(), QIcon(), locale="en")
    opened.tick_timer.stop()
    opened.sync_timer.stop()
    try:
        yield opened
    finally:
        opened.quitting = True
        opened.shutdown()
        opened.close()
        opened.deleteLater()
        app.processEvents()


def _switch(window: MainWindow, mode: str) -> None:
    window.store.set_replication_mode(mode)
    window.replication_mode = mode
    window._load_state()
    window._render()


def test_room_completion_survives_a_switch_to_the_account(window: MainWindow) -> None:
    room_task, account_task = ROOM_TASK["id"], ACCOUNT_TASK["id"]
    window._toggle_task_completion(account_task)
    window.store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    _switch(window, "iroh")
    window._toggle_task_completion(room_task)

    _switch(window, "centralized")
    assert window.completions.done == {account_task}

    _switch(window, "iroh")
    assert window.completions.done == {room_task}
