"""Window side of the break night: palette, style sheet and the sky transition."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QVariantAnimation
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

from . import dial_spec as spec
from .break_moment import night_theme
from .break_night import (
    high_contrast_requested,
    night_bars,
    night_palette,
    resolve_palette_references,
)
from .dial_scene import sky_easing
from .dial_spec import DialTheme
from .ui_motion import motion_enabled

# The restyle runs this many times across the dial's transition; finer steps
# would rebuild every style sheet each frame for no visible gain.
_NIGHT_STEPS = 8


class BreakNightWindowMixin:
    """Turns the whole window to the break sky and back, with the dial."""

    def _build_break_night(self) -> None:
        self._night_target: DialTheme | None = None
        self._night_theme: DialTheme | None = None
        self._night_step = 0
        self._night_animation = QVariantAnimation(self)
        self._night_animation.setDuration(int(spec.TRANSITION_SECONDS * 1000))
        self._night_animation.setEasingCurve(sky_easing())
        self._night_animation.valueChanged.connect(self._night_progress)

    def _night_key(self) -> tuple[str, str, int] | None:
        if self._night_theme is None or self._night_step == 0:
            return None
        return (self._night_theme.page, self._night_theme.surface, self._night_step)

    def _night_share(self) -> float:
        return self._night_step / _NIGHT_STEPS

    def _window_palette(self) -> QPalette:
        day = QApplication.palette()
        if self._night_key() is None:
            return day
        return night_palette(day, self._night_theme, self._night_share())

    def _night_stylesheet(self, sheet: str) -> str:
        if self._night_key() is None:
            return sheet
        day = QApplication.palette()
        night = night_palette(day, self._night_theme, self._night_share())
        bars = night_bars(day, self._night_theme, self._night_share())
        # Dialogs of a screen inherit the night text, so they take the night
        # window colour too; their own palette stays day.
        window = night.color(QPalette.ColorRole.Window).name()
        dialogs = (
            f"QDialog, QMessageBox {{ background: {window}; border: none; }}\n"
            f"QMessageBox QLabel {{ background: transparent; border: none; }}\n"
        )
        return resolve_palette_references(sheet, night) + "\n" + bars + dialogs

    def _follow_break_sky(self, source_timer: dict[str, Any]) -> None:
        target = None if high_contrast_requested() else night_theme(source_timer)
        if target == self._night_target:
            return
        self._night_target = target
        if target is not None:
            self._night_theme = target
        self._night_animation.stop()
        end = _NIGHT_STEPS if target is not None else 0
        if self._night_step == end:
            self._apply_night_palette()
            return
        if not motion_enabled(self):
            self._night_progress(end)
            return
        self._night_animation.setStartValue(self._night_step)
        self._night_animation.setEndValue(end)
        self._night_animation.start()

    def _night_progress(self, value: Any) -> None:
        step = round(float(value))
        if step == self._night_step:
            return
        self._night_step = step
        self._apply_night_palette()

    def _apply_night_palette(self) -> None:
        # Restyle first: re-polishing a style sheet restores the palette it saw
        # at the previous polish, which would bring the night colours back.
        self._refresh_stylesheet()
        if self._night_key() is None:
            self.setPalette(QPalette())
        else:
            self.setPalette(self._window_palette())
