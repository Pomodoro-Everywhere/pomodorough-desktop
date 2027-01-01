"""Shared Qt MainWindow test helpers for layout, dialog, and workflow tests."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, MemorySecretStore


def _process(app: QApplication, rounds: int = 10) -> None:
    for _ in range(rounds):
        app.processEvents()


@contextmanager
def _scaled_font(app: QApplication, point_size: float) -> Iterator[None]:
    previous = QFont(QApplication.font())
    scaled = QFont(previous)
    scaled.setPointSizeF(point_size)
    QApplication.setFont(scaled)
    _process(app)
    try:
        yield
    finally:
        QApplication.setFont(previous)
        _process(app)


@contextmanager
def _tasks_window(
    app: QApplication, tmp_path: Path, locale: str, width: int, height: int
) -> Iterator[MainWindow]:
    store = Store(
        tmp_path / "state.sqlite3",
        shared_core=SharedCore(),
        iroh_secret_store=MemorySecretStore(),
    )
    cloud = FakeCloud(authenticated=True)
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(store, cloud, QIcon(), locale=locale)
    window.tick_timer.stop()
    window.sync_timer.stop()
    window.resize(width, height)
    window.show()
    _process(app)
    try:
        yield window
    finally:
        window.quitting = True
        window.shutdown()
        window.close()
        window.deleteLater()
        _process(app)
        store.close()


@contextmanager
def _timer_window(
    app: QApplication, tmp_path: Path, locale: str, size: str
) -> Iterator[MainWindow]:
    store = Store(
        tmp_path / "state.sqlite3",
        shared_core=SharedCore(),
        iroh_secret_store=MemorySecretStore(),
    )
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(store, FakeCloud(), QIcon(), locale=locale)
    window.tick_timer.stop()
    window.sync_timer.stop()
    window.show()
    _process(app, 12)
    try:
        if size == "minimum":
            window.resize(window.minimumSize())
            _process(app, 12)
            assert window.size() == window.minimumSize()
        yield window
    finally:
        window.quitting = True
        window.shutdown()
        window.close()
        window.deleteLater()
        _process(app, 2)
        store.close()
