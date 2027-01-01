"""Real breaks (DESIGN 5): night, one suggestion, and "Back to it?" after."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from pomodorough import dial_spec as spec
from pomodorough import tui
from pomodorough.break_moment import break_suggestion, night_theme
from pomodorough.break_night import night_bars, night_palette, resolve_palette_references
from pomodorough.core import task_from_title
from pomodorough.localization import Strings
from pomodorough.railway_palette import contrast_ratio
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, MemorySecretStore

_Role = QPalette.ColorRole


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@contextmanager
def _window(tmp_path: Path) -> Iterator[MainWindow]:
    store = Store(
        tmp_path / "state.sqlite3",
        iroh_secret_store=MemorySecretStore(),
        shared_core=SharedCore(),
    )
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(store, FakeCloud(authenticated=False), QIcon(), locale="en")
    window.tick_timer.stop()
    window.sync_timer.stop()
    window.completion_sound.play = lambda: True
    window.completion_sound.stop = lambda: None
    try:
        yield window
    finally:
        window.quitting = True
        window.shutdown()
        store.close()


def _task(window: MainWindow, title: str) -> str:
    task = task_from_title(title)
    window.store.queue_task_operation("upsert", task, now_ms=1_000)
    window._load_state()
    window._render()
    return task["id"]


def _start(window: MainWindow, phase: str, task_id: str | None, elapsed_ms: int) -> None:
    durations = window.store.load()["settings"]["durationsMs"]
    window.store.queue_command(
        "start", None, phase, durations, selected_task_id=task_id,
        now_ms=int(time.time() * 1000) - elapsed_ms,
    )
    window._load_state()
    window._render()


def _end_break(window: MainWindow) -> None:
    """Run a one-minute break to its end; it stays inside the trusted clock skew."""
    durations = dict(window.store.load()["settings"]["durationsMs"], short_break=60_000)
    window.store.queue_command(
        "start", None, "short_break", durations, now_ms=int(time.time() * 1000) - 120_000
    )
    window._load_state()
    window._render()


def _land_night(window: MainWindow) -> None:
    animation = window._night_animation
    animation.setCurrentTime(animation.duration())


def test_suggestion_is_the_utf8_byte_sum_modulo_three() -> None:
    assert break_suggestion("ab") == "stand"  # 195 % 3 == 0
    assert break_suggestion("a") == "drink"  # 97 % 3 == 1
    assert break_suggestion("b") == "lookFar"  # 98 % 3 == 2
    # UTF-8 bytes, not code points: "é" is 0xC3 0xA9 (364 % 3 == 1).
    assert break_suggestion("é") == "drink"


def test_night_lasts_from_the_break_through_the_question() -> None:
    cases = {
        ("focus", "running"): None,
        ("short_break", "running"): spec.SHORT_BREAK,
        ("long_break", "paused"): spec.LONG_BREAK,
        ("short_break", "completed"): spec.SHORT_BREAK,
        ("short_break", "cancelled"): None,
        ("focus", "completed"): None,
        ("focus", "idle"): None,
    }
    for (phase, status), theme in cases.items():
        assert night_theme({"phase": phase, "status": status}) == theme, (phase, status)


@pytest.mark.parametrize("theme", [spec.SHORT_BREAK, spec.LONG_BREAK])
def test_night_text_and_dimmed_lists_keep_four_and_a_half_to_one(
    app: QApplication, theme: spec.DialTheme
) -> None:
    del app
    night = night_palette(QApplication.palette(), theme, 1.0)
    assert night.color(_Role.Window) == QColor(theme.page)
    assert night.color(_Role.Base) == QColor(theme.surface)
    for text, ground in ((_Role.WindowText, _Role.Window), (_Role.Text, _Role.Base)):
        assert contrast_ratio(night.color(text), night.color(ground)) >= 4.5
    dimmed = QColor(theme.secondary_text)
    for ground in (theme.page, theme.surface):
        assert contrast_ratio(dimmed, QColor(ground)) >= 4.5
    bars = night_bars(QApplication.palette(), theme, 1.0)
    assert f"QListWidget, QTableWidget {{ color: {dimmed.name()}; }}" in bars


def test_style_sheet_palette_references_take_the_night_colours(app: QApplication) -> None:
    del app
    night = night_palette(QApplication.palette(), spec.SHORT_BREAK, 1.0)
    sheet = "QWidget { background: palette(window); color: palette(text); border: palette(unknown); }"
    resolved = resolve_palette_references(sheet, night)
    assert f"background: {QColor(spec.SHORT_BREAK.page).name()}" in resolved
    assert f"color: {QColor(spec.SHORT_BREAK.text).name()}" in resolved
    assert "palette(unknown)" in resolved


def test_a_break_turns_the_window_to_night_and_focus_brings_day(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _window(tmp_path) as window:
        day = window.palette().color(_Role.Window)
        _start(window, "short_break", None, 60_000)
        _land_night(window)
        assert window.palette().color(_Role.Window) == QColor(spec.SHORT_BREAK.page)
        assert QColor(spec.SHORT_BREAK.page).name() in window.centralWidget().styleSheet()
        _start(window, "focus", None, 1_000)
        _land_night(window)
        assert window.palette().color(_Role.Window) == day
        assert window._night_key() is None


def test_high_contrast_keeps_its_colours_through_a_break(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _window(tmp_path) as window, patch(
        "pomodorough.break_night_window.high_contrast_requested", return_value=True
    ):
        day = window.palette().color(_Role.Window)
        _start(window, "short_break", None, 60_000)
        _land_night(window)
        assert window._night_key() is None
        assert window.palette().color(_Role.Window) == day


def test_a_running_break_shows_one_suggestion_and_asks_for_no_work(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _window(tmp_path) as window:
        _task(window, "Write the report")
        _start(window, "short_break", None, 60_000)
        timer_id = window._current_timer()["id"]
        suggestion = window.today_screen.break_suggestion
        key = break_suggestion(timer_id)
        assert not suggestion.isHidden()
        assert suggestion.text() == Strings().text(f"break.suggestion.{key}")
        assert window.today_screen.back_to_it.isHidden()
        assert window.today_screen.day_column.property("dimmed") is True


def test_an_ended_break_asks_back_to_it_and_starts_nothing_by_itself(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _window(tmp_path) as window:
        task_id = _task(window, "Write the report")
        window.store.set_selected_task_id(task_id)
        window._load_state()
        _end_break(window)
        for _ in range(3):
            window._render()
        screen = window.today_screen
        assert window._current_timer()["status"] == "completed"
        assert not screen.back_to_it.isHidden()
        assert screen.primary_button.isHidden()
        assert screen.break_suggestion.isHidden()
        prompt = screen.back_to_it
        assert prompt.title.text() == "Back to it?"
        assert prompt.continue_button.text() == "Continue Write the report"
        assert prompt.switch_button.text() == "Switch task"
        assert prompt.stop_button.text() == "Stop for now"


def test_continue_starts_focus_on_the_same_task(app: QApplication, tmp_path: Path) -> None:
    del app
    with _window(tmp_path) as window:
        task_id = _task(window, "Write the report")
        window.store.set_selected_task_id(task_id)
        window._load_state()
        _end_break(window)
        window.today_screen.back_to_it.continue_button.click()
        timer = window._current_timer()
        assert (timer["phase"], timer["status"], timer["taskId"]) == ("focus", "running", task_id)
        assert window.today_screen.back_to_it.isHidden()


def test_continue_without_a_task_starts_plain_focus(app: QApplication, tmp_path: Path) -> None:
    del app
    with _window(tmp_path) as window:
        _start(window, "short_break", None, 6 * 60_000)
        assert window.today_screen.back_to_it.continue_button.text() == "Continue"
        window.today_screen.back_to_it.continue_button.click()
        timer = window._current_timer()
        assert (timer["phase"], timer["status"], timer.get("taskId")) == ("focus", "running", None)


def test_switch_task_opens_the_choice_then_starts_the_chosen_task(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _window(tmp_path) as window:
        first = _task(window, "Write the report")
        second = _task(window, "Plan the trip")
        window.store.set_selected_task_id(first)
        window._load_state()
        _end_break(window)
        screen = window.today_screen
        with patch.object(window, "_open_switch_task_menu") as open_menu:
            screen.back_to_it.switch_button.click()
        open_menu.assert_called_once_with()
        assert window._current_timer()["status"] == "completed"
        window._start_board_task(second)
        timer = window._current_timer()
        assert (timer["phase"], timer["status"], timer["taskId"]) == ("focus", "running", second)


def test_stop_for_now_clears_the_timer_without_a_warning(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _window(tmp_path) as window:
        _start(window, "short_break", None, 6 * 60_000)
        notices: list[str] = []
        window.notice.connect(notices.append)
        window.today_screen.back_to_it.stop_button.click()
        window._render()
        assert window._current_timer().get("status", "idle") not in {"running", "paused", "completed"}
        assert window.today_screen.back_to_it.isHidden()
        assert not window.today_screen.primary_button.isHidden()
        assert notices == []


def test_after_focus_the_completed_state_stays_as_it_was(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    with _window(tmp_path) as window:
        _start(window, "focus", None, 26 * 60_000)
        assert window._current_timer()["status"] == "completed"
        assert window.today_screen.back_to_it.isHidden()
        assert not window.today_screen.primary_button.isHidden()
        assert window._night_target is None


def _tui_state(phase: str, status: str) -> dict[str, object]:
    display = {"phase": "focus", "progress": 0.0, "remaining": "25:00", "taskTitle": None}
    return {
        "timerId": "ab", "phase": phase, "status": status, "display": display,
        "historyResolutionPending": False,
    }


def test_terminal_shows_the_suggestion_during_a_break() -> None:
    lines = tui.build_lines(_tui_state("short_break", "running"), [], 80)
    assert "Stand up. Stretch." in lines
    assert "Back to it?" not in lines


def test_terminal_asks_back_to_it_after_a_break() -> None:
    lines = tui.build_lines(
        _tui_state("short_break", "completed"), [], 80, return_task="Write the report"
    )
    assert "Back to it?" in lines
    assert "space Continue Write the report  c Stop for now" in lines
    plain = tui.build_lines(_tui_state("short_break", "completed"), [], 80)
    assert "space Continue  c Stop for now" in plain
    after_focus = tui.build_lines(_tui_state("focus", "completed"), [], 80)
    assert "Back to it?" not in after_focus


def test_terminal_space_after_a_break_starts_focus_not_another_break() -> None:
    timer = Mock()
    timer.current_timer.return_value = {"phase": "short_break", "status": "completed"}
    timer.selected_phase = "short_break"
    assert tui.handle_key(timer, ord(" "))
    assert timer.mock_calls[1:] == [
        ("select_phase", ("focus",), {}),
        ("primary", (), {}),
    ]


def test_terminal_names_the_selected_task_to_continue() -> None:
    timer = SimpleNamespace(
        settings={"selectedTaskId": "t1"}, known_tasks={"t1": {"title": "Plan the trip"}}
    )
    assert tui._return_task_title(timer) == "Plan the trip"
    timer.settings = {"selectedTaskId": None}
    assert tui._return_task_title(timer) is None


def test_switching_between_short_and_long_break_updates_night_palette(
    app: QApplication, tmp_path: Path
) -> None:
    del app
    for animated in (False, True):
        with _window(tmp_path / str(animated)) as window, patch(
            "pomodorough.break_night_window.motion_enabled", return_value=animated
        ):
            _start(window, "short_break", None, 60_000)
            _land_night(window)
            assert window.palette().color(_Role.Window) == QColor(spec.SHORT_BREAK.page)
            _start(window, "long_break", None, 60_000)
            _land_night(window)
            assert window.palette().color(_Role.Window) == QColor(spec.LONG_BREAK.page)
            assert QColor(spec.LONG_BREAK.page).name() in window.centralWidget().styleSheet()


def test_a_break_that_ended_before_the_window_opened_does_not_sound(app, tmp_path: Path) -> None:
    started = time.time()
    with _window(tmp_path) as window, patch("time.time", return_value=started) as clock:
        window.store.create_iroh_room(bytes(range(32)))
        window.store.start_iroh_room_log()
        window.store.set_auto_start_breaks(True)
        window.completion_sound.play = Mock(return_value=True)
        window.completion_sound.stop = Mock()
        _start(window, "focus", None, elapsed_ms=0)
        clock.return_value = started + 2 * 3_600
        window._load_state()
        window._issue("finish")
        window._render()
        assert window._sound_active

        window._auto_break_not_before = 0.0
        assert window._maybe_auto_start_break()

        assert (window.timer["phase"], window.timer["status"]) == ("short_break", "completed")
        # The alert of the focus goes on, and the break adds none of its own.
        window.completion_sound.play.assert_called_once_with()
        window.completion_sound.stop.assert_not_called()
        window._stop_sound()
        window._render()
        window.completion_sound.play.assert_called_once_with()
