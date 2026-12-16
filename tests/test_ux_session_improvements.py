"""Desktop focus receipts, session history, task actions and local preferences."""

import os
import wave
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QPushButton, QSpinBox, QWidget

from pomodorough.ambient_sound import AmbientSound
from pomodorough.core import PHASES
from pomodorough.desktop_settings import DesktopSettings
from pomodorough.duration_presets import DurationPresets
from pomodorough.history_timetable import HistoryTimetable, Session, focus_totals, seven_day_trend
from pomodorough.localization import Strings
from pomodorough.railway_palette import PLATFORM, PORCELAIN, SKY, band_colors, contrast_ratio
from pomodorough.session_summary import credit_text, credited_focus
from pomodorough.sound import CompletionSound
from pomodorough.tasks_screen import DONE_COLUMN, FOCUS_COLUMN, START_COLUMN, TasksScreen


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


def _focus(**changes):
    noon = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).astimezone()
    return {
        "id": "receipt", "timerId": "focus", "taskId": "book", "status": "completed",
        "phase": "focus", "completedAt": noon.isoformat(), "elapsedMs": 330_000,
        "plannedDurationMs": 1_500_000, **changes,
    }


def test_task_rows_keep_start_next_and_complete_separate(app):
    screen = TasksScreen(Strings("en"))
    tasks = [{"id": "book", "title": "Read chapter"}]
    started, queued = [], []
    screen.start_task_requested.connect(started.append)
    screen.focus_task_requested.connect(queued.append)
    screen._preferences.setValue("estimates/book", 3)
    screen.render(tasks, [_focus()], mutations_enabled=True)
    table = screen.task_table
    assert table.horizontalHeader().isHidden() and not table.showGrid()
    assert "1 of 3 sessions · 6 min" in table.item(0, 0).data(Qt.ItemDataRole.AccessibleTextRole)
    assert table.cellWidget(0, START_COLUMN).text() == "Start focus"
    table.cellWidget(0, START_COLUMN).click()
    assert started == ["book"] and not queued and not screen.completions.done
    table.cellWidget(0, FOCUS_COLUMN).click()
    assert queued == ["book"] and not screen.completions.done
    table.cellWidget(0, DONE_COLUMN).click()
    assert screen.completions.done == {"book"} and table.isRowHidden(0)
    screen._completed_button.click()
    assert not table.cellWidget(0, START_COLUMN).isEnabled()
    table.cellWidget(0, DONE_COLUMN).click()
    assert not screen.completions.done and not table.isRowHidden(0)
    assert started == queued == ["book"]
    screen.can_start = False
    screen.render(tasks, [], mutations_enabled=True)
    assert table.isColumnHidden(START_COLUMN)
    assert table.cellWidget(0, FOCUS_COLUMN).text() == "Use next"
    screen.render(tasks, [], mutations_enabled=False)
    assert all(not table.cellWidget(0, col).isEnabled() for col in (FOCUS_COLUMN, START_COLUMN, DONE_COLUMN))


def test_summary_only_credits_matching_completed_focus_and_actual_minutes():
    focus = _focus()
    timer = {"id": "focus", "phase": "focus", "status": "completed"}
    interrupted = _focus(status="cancelled")
    history = [interrupted, focus]
    assert credited_focus(timer, history) == focus
    assert credited_focus(dict(timer, id="other"), history) is None
    assert credited_focus(dict(timer, status="paused"), history) is None
    summary = credit_text(Strings("en"), focus, "Read chapter", 3, history, "Start break")
    assert summary == "Read chapter · 6 min credited · 1 of 3 sessions today · Next · Start break"
    assert "1 session today" in credit_text(Strings("en"), focus, "", 0, history, None)
    assert credited_focus({"phase": "short_break", "status": "running"}, history) == focus


def test_daily_totals_and_seven_day_history_exclude_breaks_and_cancellations(app):
    yesterday = (datetime.now() - timedelta(days=1)).astimezone()
    history = [
        _focus(), _focus(phase="short_break"), _focus(status="cancelled"),
        _focus(completedAt=yesterday.isoformat(), elapsedMs=60_000),
    ]
    rows = Session.retained(history)
    assert focus_totals(rows, date.today()) == (1, 6)
    assert focus_totals(rows, yesterday.date()) == (1, 1)
    trend = seven_day_trend(Strings("en"), rows, date.today())
    assert trend.count(" · ") == 7 and trend.endswith(" 6")
    parent = QWidget()
    timetable = HistoryTimetable(Strings("en"), parent)
    timetable.show_history(history, {})
    assert trend in timetable.summary.text()
    assert timetable.strip.edges != ("00:00", "24:00")
    timetable.rows.setCurrentRow(1)
    timetable.full_day.setChecked(True)
    assert timetable.strip.edges == ("00:00", "24:00")
    assert timetable.strip.current == timetable.rows.currentRow() == 1


def test_personalization_is_local_explicit_and_cancellable(app, tmp_path):
    parent = QWidget()
    path = tmp_path / "local.ini"
    dialog = DesktopSettings(parent, path, Strings("en"), {})
    assert not dialog.rain and not dialog.dusk
    dialog.theme.setCurrentIndex(1)
    dialog.ambient.setChecked(True)
    dialog.reject()
    assert not dialog.theme.currentIndex() and not dialog.ambient.isChecked()
    dialog.theme.setCurrentIndex(1)
    dialog.ambient.setChecked(True)
    dialog._save()
    same = DesktopSettings(parent, path, Strings("en"), {})
    assert same.dusk and same.rain
    other = DesktopSettings(parent, tmp_path / "other.ini", Strings("en"), {})
    assert not other.dusk and not other.rain


def test_saved_preset_is_validated_deduplicated_applied_and_removable(app, tmp_path):
    prefs = QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat)
    prefs.setValue("durationPresets", "[[true, 5, 15], [0, 5, 15], [25], [25, 10, 181]]")
    spins = {phase: QSpinBox() for phase in PHASES}
    for spin, value in zip(spins.values(), (25, 5, 15)):
        spin.setRange(1, 180)
        spin.setValue(value)
    button = QPushButton()
    menu = DurationPresets(button, prefs, Strings("en"), spins)
    applied = []
    menu.apply_requested.connect(applied.append)
    menu.refresh()
    menu.actions()[1].trigger()
    menu.refresh()
    assert not menu.actions()[1].isEnabled()
    assert menu._load() == [[25, 5, 15]]
    spins["focus"].setValue(45)
    menu.refresh()
    menu.actions()[-2].trigger()
    assert applied == [{"focus": 1_500_000, "short_break": 300_000, "long_break": 900_000}]
    menu.forget.actions()[0].trigger()
    assert not menu._load()


def test_rain_is_lazy_stops_and_removes_its_local_audio_file():
    failed = MagicMock()
    with patch("pomodorough.ambient_sound.CompletionSound") as native:
        sound = AmbientSound(failed)
        sound.set_running(False)
        native.assert_not_called()
        sound.set_running(True)
        sound.set_running(True)
        native.return_value.play.assert_called_once()
        path = Path(native.call_args.kwargs["loop_path"])
        with wave.open(str(path)) as stream:
            assert stream.getnchannels() == 1 and stream.getnframes() > 0
            assert any(stream.readframes(stream.getnframes()))
        sound.set_running(False)
        native.return_value.stop.assert_called_once()
        sound.close()
        assert not path.exists()
        failed.assert_not_called()


def test_rain_failure_reports_once_per_focus_and_does_not_play_the_completion_sound():
    failed = MagicMock()
    with patch("pomodorough.ambient_sound.write_rain", side_effect=OSError("no space")):
        sound = AmbientSound(failed)
        sound.set_running(True)
        sound.set_running(True)
        sound.close()
        failed.assert_called_once()


def test_native_loop_stops_even_if_a_finished_signal_arrives_late():
    first, second = MagicMock(), MagicMock()
    with (
        patch("pomodorough.sound.sys.platform", "darwin"),
        patch("pomodorough.sound.shutil.which", return_value="/usr/bin/afplay"),
        patch("pomodorough.sound.QProcess", side_effect=[first, second]) as process,
    ):
        sound = CompletionSound(loop_path="rain.wav")
        assert sound.play()
        first.finished.connect.call_args.args[0](0)
        second.start.assert_called_once_with("/usr/bin/afplay", ["rain.wav"])
        sound.stop()
        second.finished.connect.call_args.args[0](0)
        assert not sound.is_playing and process.call_count == 2


def test_band_uses_pale_sky_in_light_mode_and_keeps_navy_in_dark_mode(app):
    palette = QPalette()
    for surface, expected in (("white", (SKY, PLATFORM)), ("black", (PLATFORM, PORCELAIN))):
        palette.setColor(QPalette.ColorRole.Window, QColor(surface))
        assert band_colors(palette) == expected
        assert contrast_ratio(*map(QColor, expected)) >= 4.5
