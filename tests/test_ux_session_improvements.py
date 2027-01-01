"""Desktop focus receipts, session history, task actions and local preferences."""

import os
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QPushButton, QSpinBox, QWidget

from pomodorough.ambient_sound import AmbientSound
from pomodorough.core import PHASES
from pomodorough.desktop_settings import DesktopSettings
from pomodorough.duration_presets import DurationPresets
from pomodorough.localization import Strings
from pomodorough.railway_palette import PLATFORM, PORCELAIN, SKY, band_colors, contrast_ratio
from pomodorough.sound import CompletionSound


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


def test_personalization_is_local_explicit_and_cancellable(app, tmp_path):
    parent = QWidget()
    path = tmp_path / "local.ini"
    dialog = DesktopSettings(parent, path, Strings("en"), {})
    assert not dialog.rain
    dialog.ambient.setChecked(True)
    dialog.reject()
    assert not dialog.ambient.isChecked()
    dialog.ambient.setChecked(True)
    dialog._save()
    same = DesktopSettings(parent, path, Strings("en"), {})
    assert same.rain
    other = DesktopSettings(parent, tmp_path / "other.ini", Strings("en"), {})
    assert not other.rain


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
