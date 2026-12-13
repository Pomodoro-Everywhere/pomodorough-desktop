"""Regression tests for R56-D02: task picker must revert on blocked or failed change.

``MainWindow._build_timer_controller`` must invoke
``self.timer_screen.invalidate_task_selector()`` rather than mutating an unused
attribute on ``MainWindow``. Otherwise ``TimerScreen._task_selector_signature``
stays stale and ``render_task_selector()`` returns early, leaving ``task_combo``
stuck on the rejected choice.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from pomodorough.core import task_from_title
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, MemorySecretStore


@pytest.fixture(scope="module")
def runtime() -> tuple[QApplication, SharedCore]:
    return QApplication.instance() or QApplication([]), SharedCore()


@contextmanager
def _task_picker_window(
    runtime: tuple[QApplication, SharedCore],
    tmp_path: Path,
    *,
    select_alpha: bool = True,
) -> Iterator[SimpleNamespace]:
    app, core = runtime
    store = Store(
        tmp_path / "state.sqlite3",
        shared_core=core,
        iroh_secret_store=MemorySecretStore(),
    )
    alpha = task_from_title("Alpha")
    beta = task_from_title("Beta")
    store.queue_task_operation("upsert", alpha, now_ms=1_000)
    store.queue_task_operation("upsert", beta, now_ms=2_000)
    if select_alpha:
        store.set_selected_task_id(alpha["id"], now_ms=3_000)
    cloud = FakeCloud(authenticated=False)
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(store, cloud, QIcon(), locale="en")
    window.tick_timer.stop()
    window.sync_timer.stop()
    window.notice.disconnect()
    notices: list[str] = []
    window.notice.connect(notices.append)
    try:
        yield SimpleNamespace(
            window=window, store=store, alpha=alpha, beta=beta, notices=notices
        )
    finally:
        window.quitting = True
        window.shutdown()
        window.close()
        window.deleteLater()
        app.processEvents()
        store.close()


@contextmanager
def _reject_task_selection_write(store: Store) -> Iterator[None]:
    connection = store.connection
    connection.execute(
        "CREATE TEMP TRIGGER r56d02_reject_task_select "
        "BEFORE INSERT ON pending_selected_task_operations "
        "BEGIN SELECT RAISE(ABORT, 'R56-D02 selection write rejected'); END"
    )
    try:
        yield
    finally:
        connection.execute("DROP TRIGGER r56d02_reject_task_select")


@pytest.mark.parametrize("select_alpha", [True, False])
def test_blocked_task_selection_reverts_combo_to_persisted_task(
    runtime: tuple[QApplication, SharedCore],
    tmp_path: Path,
    select_alpha: bool,
) -> None:
    with _task_picker_window(runtime, tmp_path, select_alpha=select_alpha) as harness:
        window = harness.window
        expected_id = harness.alpha["id"] if select_alpha else None
        expected_title = (
            harness.alpha["title"] if select_alpha else window.strings.text("task.none")
        )
        rejected = harness.beta if select_alpha else harness.alpha

        assert window.task_combo.currentData() == expected_id
        assert window.timer_screen._task_selector_signature is not None

        window.replication.iroh_join_pending = True
        target_index = window.task_combo.findData(rejected["id"])
        assert target_index >= 0
        window.task_combo.setCurrentIndex(target_index)

        assert window.task_combo.currentData() == expected_id
        assert window.task_combo.currentText() == expected_title
        assert harness.store.load()["settings"]["selectedTaskId"] == expected_id
        assert harness.notices == [window.strings.text("network.wait_join")]
        assert "_task_selector_signature" not in window.__dict__


def test_store_sqlite_error_reverts_combo_to_persisted_task(
    runtime: tuple[QApplication, SharedCore], tmp_path: Path
) -> None:
    with _task_picker_window(runtime, tmp_path, select_alpha=True) as harness:
        window = harness.window
        beta_index = window.task_combo.findData(harness.beta["id"])
        assert beta_index >= 0
        assert window.task_combo.currentData() == harness.alpha["id"]

        with (
            _reject_task_selection_write(harness.store),
            patch(
                "pomodorough.timer_interaction_controller.capture_exception"
            ) as capture,
        ):
            window.task_combo.setCurrentIndex(beta_index)

        capture.assert_called_once()
        assert isinstance(capture.call_args.args[0], sqlite3.Error)
        assert window.task_combo.currentData() == harness.alpha["id"]
        assert window.task_combo.currentText() == harness.alpha["title"]
        assert harness.store.load()["settings"]["selectedTaskId"] == harness.alpha["id"]
        assert harness.notices == [window.strings.text("failure.storage")]
        assert "_task_selector_signature" not in window.__dict__


def test_store_value_error_reverts_combo_to_persisted_task(
    runtime: tuple[QApplication, SharedCore], tmp_path: Path
) -> None:
    with _task_picker_window(runtime, tmp_path, select_alpha=True) as harness:
        window = harness.window
        beta_index = window.task_combo.findData(harness.beta["id"])
        assert beta_index >= 0

        with patch.object(
            harness.store,
            "set_selected_task_id",
            side_effect=ValueError("rejected task selection"),
        ):
            window.task_combo.setCurrentIndex(beta_index)

        assert window.task_combo.currentData() == harness.alpha["id"]
        assert window.task_combo.currentText() == harness.alpha["title"]
        assert harness.store.load()["settings"]["selectedTaskId"] == harness.alpha["id"]
        assert len(harness.notices) == 1
        assert "_task_selector_signature" not in window.__dict__
