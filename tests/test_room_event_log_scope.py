"""An account's event log and a room's records stay apart.

A room created from an account on Sync v2 used to inherit the account's active
event log marker. Its edits went to the account's log and never reached the
room's peers.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon
from test_ui import FakeCloud, MemorySecretStore

from pomodorough.core import task_from_title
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


def _account_log(store: Store) -> list[str]:
    rows = store.connection.execute("SELECT id FROM event_log_pending ORDER BY id")
    return [row["id"] for row in rows]


def _room_task_records(store: Store, room_id: str) -> int:
    entries = store.iroh_inventory(room_id, None, 256)[0]
    return sum(entry["domain"] == "task" for entry in entries)


def _task_titles(store: Store) -> set[str]:
    return {task["title"] for task in store.load()["snapshot"]["tasks"]}


def test_room_edit_goes_to_the_room_and_not_to_the_account(store: Store) -> None:
    account_log = _account_log(store)
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)

    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)

    assert not store.is_event_log_active()
    assert _room_task_records(store, room_id) == 1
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
    assert _room_task_records(store, room_id) == 1


def test_room_saved_with_the_account_marker_records_its_next_edit(store: Store) -> None:
    marker = store.event_log_cutover()
    room_id = store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)
    account_log = _account_log(store)
    with store._immediate_transaction():
        store._set_meta("eventLogCutover", marker)

    store.queue_task_operation("upsert", ROOM_TASK, now_ms=NOW_MS + 3)

    assert _room_task_records(store, room_id) == 1
    assert _account_log(store) == account_log


def test_sign_out_in_a_room_removes_the_account_log(store: Store) -> None:
    store.create_iroh_room(SECRET, now_ms=NOW_MS + 2)

    store.reset_account_data()

    store.set_replication_mode("centralized")
    assert _account_log(store) == []
    _activate_account_event_log(store, "second")
    assert store.v2_sync_payload()["push"] == []
    assert _task_titles(store) == set()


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
