"""Device roles (DESIGN 6): the whole app, a clock, or a remote."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from pomodorough.device_role import CLOCK_CONTROLS_MS, device_role
from pomodorough.screen_awake import ScreenAwake, platform_hold
from pomodorough.ui import MainWindow
from test_real_breaks import _start, _task, _window


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


class _FakeWake:
    def __init__(self) -> None:
        self.holds = 0
        self.releases = 0

    def __call__(self):
        self.holds += 1

        def release() -> None:
            self.releases += 1

        return release


@contextmanager
def _role_window(tmp_path: Path) -> Iterator[tuple[MainWindow, _FakeWake]]:
    with _window(tmp_path) as window:
        wake = _FakeWake()
        window._screen_awake = ScreenAwake(hold=wake)
        yield window, wake


def _choose(window: MainWindow, role: str) -> None:
    dialog = window.desktop_settings
    dialog.role_choice.setCurrentIndex(dialog.role_choice.findData(role))
    dialog._save()


def _stored_role(window: MainWindow) -> str:
    prefs = QSettings(str(window.store.path.parent / "desktop.ini"), QSettings.Format.IniFormat)
    return prefs.value("deviceRole", "", type=str)


def test_unknown_stored_roles_fall_back_to_the_whole_app() -> None:
    assert [device_role(value) for value in ("full", "dial", "remote")] == [
        "full", "dial", "remote",
    ]
    assert device_role("kiosk") == "full"
    assert device_role(None) == "full"


def test_the_role_is_stored_on_this_device_and_sends_no_timer_command(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _role_window(tmp_path) as (window, _wake):
        _start(window, "focus", None, 60_000)
        before = window.store.load()
        sendable = window.store.has_sendable_sync_operations()
        for role in ("dial", "remote", "full"):
            _choose(window, role)
            assert _stored_role(window) == role
        assert window.store.load() == before
        assert window.store.has_sendable_sync_operations() == sendable
        assert "deviceRole" not in str(before["settings"])


def test_a_clock_fills_the_screen_with_the_dial_and_the_task_name(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _role_window(tmp_path) as (window, _wake):
        window._start_board_task(_task(window, "Write the report"))
        _choose(window, "dial")
        screen = window.today_screen
        assert window.windowState() & Qt.WindowState.WindowFullScreen
        assert window._header_band.isHidden()
        assert screen.controls_panel.isHidden()
        assert window.role_back_button.isHidden()
        assert not screen.clock.isHidden()
        assert not hasattr(screen, "clock_task")
        assert screen.clock.task_text == "Write the report"
        assert "Write the report" in screen.clock.accessibleDescription()
        _choose(window, "full")
        assert not screen.controls_panel.isHidden()


def test_a_tap_shows_the_clock_controls_for_five_seconds(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _role_window(tmp_path) as (window, _wake):
        _start(window, "focus", None, 60_000)
        _choose(window, "dial")
        QTest.mouseClick(window.today_screen.clock, Qt.MouseButton.LeftButton)
        timer = window._clock_controls_timer
        assert timer.isActive() and timer.interval() == CLOCK_CONTROLS_MS == 5_000
        assert not window.today_screen.controls_panel.isHidden()
        assert not window.role_back_button.isHidden()
        timer.stop()
        timer.timeout.emit()
        assert window.today_screen.controls_panel.isHidden()
        assert window.role_back_button.isHidden()


def test_fullscreen_clock_fits_task_and_revealed_controls(app: QApplication, tmp_path: Path) -> None:
    with _role_window(tmp_path) as (window, _wake):
        window._start_board_task(_task(window, "Write the report"))
        window.show()
        _choose(window, "dial")
        screen = window.today_screen
        QTest.mouseClick(screen.clock, Qt.MouseButton.LeftButton)
        for _ in range(6):
            app.processEvents()
        assert screen.clock.task_text == "Write the report"
        for widget in (screen.clock, screen.primary_button):
            assert widget.visibleRegion().boundingRect() == widget.rect()


def test_short_fullscreen_clock_fits_task_and_revealed_controls(
    app: QApplication, tmp_path: Path
) -> None:
    with _role_window(tmp_path) as (window, _wake):
        window._start_board_task(_task(window, "Write the report"))
        window.show()
        _choose(window, "dial")
        window.setFixedSize(800, 480)
        screen = window.today_screen
        window._show_clock_controls()
        for _ in range(6):
            app.processEvents()
        assert screen.clock.task_text == "Write the report"
        for widget in (screen.clock, screen.primary_button):
            assert widget.visibleRegion().boundingRect() == widget.rect()
        assert not screen.scroll.verticalScrollBar().isVisible()


def test_escape_leaves_the_clock_for_the_whole_app(app: QApplication, tmp_path: Path) -> None:
    del app
    with _role_window(tmp_path) as (window, _wake):
        _choose(window, "dial")
        assert window._leave_clock.isEnabled()
        assert window._leave_clock.key().toString() == "Esc"
        window._leave_clock.activated.emit()
        assert window._device_role == "full"
        assert _stored_role(window) == "full"
        assert not window._header_band.isHidden()
        assert not window.today_screen.controls_panel.isHidden()
        assert not window.windowState() & Qt.WindowState.WindowFullScreen
        assert not window._leave_clock.isEnabled()


def test_a_remote_shows_large_controls_without_the_dial(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _role_window(tmp_path) as (window, _wake):
        _task(window, "Write the report")
        _choose(window, "remote")
        screen = window.today_screen
        assert screen.clock.isHidden()
        assert window._header_band.isHidden()
        assert not screen.controls_panel.isHidden()
        assert not window.role_back_button.isHidden()
        assert window.property("deviceRole") == "remote"
        assert '*[deviceRole="remote"] QPushButton' in window.styleSheet()
        window.role_back_button.click()
        assert window._device_role == "full"
        assert not screen.clock.isHidden()
        assert window.role_back_button.isHidden()


def test_the_clock_keeps_the_screen_awake_only_while_a_timer_runs(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _role_window(tmp_path) as (window, wake):
        _choose(window, "dial")
        assert wake.holds == 0
        _start(window, "focus", None, 60_000)
        assert (wake.holds, window._screen_awake.held) == (1, True)
        window._render()
        assert wake.holds == 1
        window._issue("cancel")
        window._render()
        assert (wake.releases, window._screen_awake.held) == (1, False)
        _start(window, "focus", None, 1_000)
        assert wake.holds == 2
        _choose(window, "full")
        assert (wake.releases, window._screen_awake.held) == (2, False)


def test_screen_awake_logs_failures_instead_of_raising(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse():
        raise OSError("no display service")

    awake = ScreenAwake(hold=refuse)
    with caplog.at_level(logging.WARNING, logger="pomodorough.screen_awake"):
        awake.hold()
        awake.release()
    assert not awake.held
    assert "no display service" in caplog.text


def test_each_desktop_platform_has_a_way_to_stay_awake() -> None:
    names = {name: platform_hold(name).__name__ for name in ("darwin", "win32", "linux")}
    assert names == {"darwin": "_hold_macos", "win32": "_hold_windows", "linux": "_hold_linux"}


def test_entering_clock_or_remote_closes_open_settings_and_blocks_auto_restore(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _role_window(tmp_path) as (window, _wake):
        for role in ("dial", "remote"):
            _choose(window, "full")
            window.settings_button.setChecked(True)
            assert window.page_stack.currentWidget() is window.settings_screen
            _choose(window, role)
            assert not window.settings_button.isChecked()
            assert window.page_stack.currentWidget() is window.today_screen
