"""Module-scoped MainWindow reuse for read-only Qt layout test suites.

Creating a full MainWindow (SQLite store, SharedCore WASM instance, four
screens, and initial stylesheet) costs ~340ms on macOS offscreen. Layout
suites that sweep 50-120 font/size/locale combinations without mutating
persistent state can borrow one MainWindow per locale and dispose it on
module teardown.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QEvent
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QWidget

from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, MemorySecretStore


def _pump(app: QApplication, rounds: int = 6) -> None:
    for _ in range(rounds):
        app.processEvents()


def _activate_window(app: QApplication, window: QWidget) -> None:
    """Activate a re-shown window even under Qt's offscreen focus-cache quirk."""
    window.activateWindow()
    _pump(app, 1)
    if window.isActiveWindow():
        return
    # Qt offscreen skips re-activating the same QWindow after hide/show because
    # its cached focus window pointer is not cleared on hide.
    bump = QWidget()
    bump.show()
    bump.activateWindow()
    _pump(app, 1)
    window.activateWindow()
    _pump(app, 1)
    bump.close()
    bump.deleteLater()


class ReusableWindowPool:
    """Cache one MainWindow per locale for a single test module."""

    def __init__(self, *, authenticated: bool = True) -> None:
        self._authenticated = authenticated
        self._entries: dict[str, tuple[MainWindow, Store, tempfile.TemporaryDirectory[str]]] = {}

    def get(self, locale: str) -> MainWindow:
        entry = self._entries.get(locale)
        if entry is not None:
            return entry[0]
        directory = tempfile.TemporaryDirectory(prefix="pomodorough-window-")
        store = Store(
            Path(directory.name) / "state.sqlite3",
            shared_core=SharedCore(),
            iroh_secret_store=MemorySecretStore(),
        )
        cloud = FakeCloud(authenticated=self._authenticated)
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            window = MainWindow(store, cloud, QIcon(), locale=locale)
        window.tick_timer.stop()
        window.sync_timer.stop()
        # The always-on-top timer has no Qt parent so it stays visible
        # when the main window minimizes. Both belong to this pool.
        window._pomodorough_reused_window = True  # type: ignore[attr-defined]
        window._mini._pomodorough_reused_window = True  # type: ignore[attr-defined]
        self._entries[locale] = (window, store, directory)
        return window

    def close_all(self) -> None:
        entries = list(self._entries.values())
        self._entries.clear()
        for window, store, directory in entries:
            window._pomodorough_reused_window = False  # type: ignore[attr-defined]
            window._mini._pomodorough_reused_window = False  # type: ignore[attr-defined]
            window.quitting = True
            window.shutdown()
            window.close()
            window.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            store.close()
            directory.cleanup()

    @contextmanager
    def arrivals_window(
        self, app: QApplication, locale: str, width: int, height: int
    ) -> Iterator[MainWindow]:
        window = self.get(locale)
        listing = window.arrivals_screen.history_list
        listing.setFont(QFont())
        window.resize(width, height)
        if not window.isVisible():
            window.show()
            _pump(app, 1)
        _activate_window(app, window)
        window._show_screen(1)
        _pump(app, 4)
        listing._line_spacing = listing.fontMetrics().lineSpacing()
        listing._cut_step = None
        listing._paged_step = None
        listing._held_anchor = None
        listing.horizontalScrollBar().setValue(0)
        listing.verticalScrollBar().setValue(0)
        try:
            yield window
        finally:
            window.arrivals_screen.render([], {})
            listing.setFont(QFont())
            listing._cut_step = None
            listing._paged_step = None
            listing._held_anchor = None
            window.hide()
            _pump(app, 2)

    @contextmanager
    def dialog_host_window(
        self, app: QApplication, locale: str, width: int, height: int
    ) -> Iterator[MainWindow]:
        window = self.get(locale)
        window.resize(width, height)
        window.show()
        _pump(app, 4)
        try:
            yield window
        finally:
            window.hide()
            _pump(app, 2)

    @contextmanager
    def timer_window(
        self, app: QApplication, locale: str, size: str
    ) -> Iterator[MainWindow]:
        window = self.get(locale)
        window.settings_button.setChecked(False)
        window.navigation.screen_requested.emit(0)
        window.timer_screen.controls_scroll.verticalScrollBar().setValue(0)
        window.resize(640, 360)
        window._fit_default_width_to_navigation()
        window.show()
        _pump(app, 6)
        if size == "minimum":
            window.resize(window.minimumSize())
            _pump(app, 6)
            assert window.size() == window.minimumSize()
        try:
            yield window
        finally:
            window.settings_button.setChecked(False)
            window.hide()
            _pump(app, 2)
