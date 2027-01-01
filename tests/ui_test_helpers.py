"""Shared helpers for Desktop Qt UI tests."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, MemorySecretStore

SETTINGS = {
    "durations": {"focus": 25, "short_break": 5, "long_break": 15},
    "durationsMs": {
        "focus": 25 * 60_000,
        "short_break": 5 * 60_000,
        "long_break": 15 * 60_000,
    },
    "autoStartBreaks": False,
}


def process_events(app: QApplication, rounds: int = 10) -> None:
    for _ in range(rounds):
        app.processEvents()


@contextmanager
def scaled_font(app: QApplication, point_size: float):
    previous = QFont(QApplication.font())
    scaled = QFont(previous)
    scaled.setPointSizeF(point_size)
    QApplication.setFont(scaled)
    process_events(app)
    try:
        yield
    finally:
        QApplication.setFont(previous)
        process_events(app)


@contextmanager
def open_main_window(
    app: QApplication,
    tmp_path: Path,
    locale: str = "en",
    width: int | None = None,
    height: int | None = None,
    *,
    authenticated: bool = True,
    minimum: bool = False,
):
    store = Store(
        tmp_path / "state.sqlite3",
        shared_core=SharedCore(),
        iroh_secret_store=MemorySecretStore(),
    )
    cloud = FakeCloud(authenticated=authenticated)
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(store, cloud, QIcon(), locale=locale)
    window.tick_timer.stop()
    window.sync_timer.stop()
    if width is not None and height is not None:
        window.resize(width, height)
    window.show()
    process_events(app, 12)
    if minimum:
        window.resize(window.minimumSize())
        process_events(app, 12)
    try:
        yield window
    finally:
        window.quitting = True
        window.shutdown()
        window.close()
        window.deleteLater()
        process_events(app, 4)
        store.close()
