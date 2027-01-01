"""The window's night: the break sky of the dial spec on every surface.

DESIGN §5: background, bars and cards take the break theme's colours while a
break runs. ``share`` runs from 0 (day) to 1 (night) so the window can follow
the dial's own transition.
"""

from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette

from .dial_scene import blend_rgba
from .dial_spec import DialTheme
from .railway_palette import band_colors

_Role = QPalette.ColorRole
_Group = QPalette.ColorGroup


def _night_roles(theme: DialTheme) -> dict[QPalette.ColorRole, str]:
    """Each palette role the window's styles read, in break colours."""
    return {
        _Role.Window: theme.page,
        _Role.WindowText: theme.text,
        _Role.Base: theme.surface,
        _Role.AlternateBase: theme.page,
        _Role.Text: theme.text,
        _Role.Button: theme.surface,
        _Role.ButtonText: theme.text,
        _Role.Midlight: theme.page,
        _Role.Mid: theme.secondary_text,
        _Role.Dark: theme.secondary_text,
        _Role.PlaceholderText: theme.secondary_text,
    }


def high_contrast_requested() -> bool:
    """High-contrast modes keep their own colours through a break."""
    # Keep the style hints alive: the accessibility hints are its child and
    # die with a temporary parent wrapper.
    style_hints = QGuiApplication.styleHints()
    preference = style_hints.accessibility().contrastPreference()
    return preference == Qt.ContrastPreference.HighContrast


def night_palette(day: QPalette, theme: DialTheme, share: float) -> QPalette:
    """The day palette moved ``share`` of the way to the break colours."""
    palette = QPalette(day)
    for role, night in _night_roles(theme).items():
        for group in (_Group.Active, _Group.Inactive, _Group.Disabled):
            mixed = blend_rgba(day.color(group, role), QColor(night), share)
            palette.setColor(group, role, mixed)
    # Disabled text reads as secondary emphasis on the night surface.
    disabled = blend_rgba(
        day.color(_Group.Disabled, _Role.WindowText), QColor(theme.secondary_text), share
    )
    for role in (_Role.WindowText, _Role.Text, _Role.ButtonText):
        palette.setColor(_Group.Disabled, role, disabled)
    return palette


_PALETTE_REFERENCE = re.compile(r"palette\(([a-z-]+)\)")
_ROLE_NAMES = {
    "window": _Role.Window,
    "window-text": _Role.WindowText,
    "base": _Role.Base,
    "alternate-base": _Role.AlternateBase,
    "text": _Role.Text,
    "button": _Role.Button,
    "button-text": _Role.ButtonText,
    "midlight": _Role.Midlight,
    "mid": _Role.Mid,
    "dark": _Role.Dark,
    "highlight": _Role.Highlight,
    "highlighted-text": _Role.HighlightedText,
}


def resolve_palette_references(sheet: str, palette: QPalette) -> str:
    """Write each ``palette(role)`` of a style sheet as the night colour.

    Qt resolves ``palette(role)`` once, from the application palette, so a
    window palette alone would leave styled surfaces in day colours.
    """

    def colour(match: re.Match[str]) -> str:
        role = _ROLE_NAMES.get(match.group(1))
        return match.group(0) if role is None else palette.color(role).name()

    return _PALETTE_REFERENCE.sub(colour, sheet)


def night_bars(day: QPalette, theme: DialTheme, share: float) -> str:
    """Bars and lists: the header and dock in the break surface colour.

    Lists stay reachable but drop to the theme's secondary text, which keeps
    at least 4.5:1 on the break surface.
    """
    day_band, day_ink = band_colors(day)

    def toward(start: str | QColor, night: str) -> str:
        return blend_rgba(QColor(start), QColor(night), share).name()

    band = toward(day_band, theme.surface)
    ink = toward(day_ink, theme.text)
    edge = toward(day_ink, theme.secondary_text)
    lists = toward(day.color(_Role.Text), theme.secondary_text)
    words = toward(day.color(_Role.WindowText), theme.text)
    return (
        # Style sheets resolve a label's colour from the application palette,
        # so unstyled labels need the night text spelled out.
        f"QLabel, QCheckBox, QRadioButton {{ color: {words}; }}\n"
        f"QWidget#headerBand, QFrame#timerDock {{ background: {band}; }}\n"
        f'QPushButton[screen="true"] {{ background: {band}; color: {ink}; border-color: {band}; border-left-color: {band}; }}\n'
        f"QToolButton#settingsButton, QFrame#timerDock QLabel {{ color: {ink}; }}\n"
        f"QPushButton#accountButton {{ color: {ink}; border-color: {edge}; }}\n"
        f"QListWidget, QTableWidget {{ color: {lists}; }}\n"
        f"QLabel#headerDate {{ color: {ink}; }}\n"
        f"QLabel#mutedLabel, QLabel#finishedWhen, QLabel#finishedMinutes, QLabel#rowGrip, QLabel#rowFutureDay, QLabel#typedStartPreview {{ color: {lists}; }}\n"
        f"QLabel#nowTimeLabel {{ color: {ink}; }}\n"
        f"QFrame#nowRule {{ color: {edge}; background: {edge}; }}\n"
        f"QPushButton#linkButton, QPushButton#rowActionButton {{ color: {lists}; }}\n"
        f"QPushButton#rowActionButton:hover {{ background: {band}; color: {ink}; }}\n"
        f"QWidget#todayScreen QLabel#rowTitle, QWidget#todayScreen QLabel#sectionHeading, QWidget#todayScreen QLabel#finishedWhat {{ color: {lists}; }}\n"
        f"QFrame#todayTaskRow[hot='true'] {{ background: {band}; }}\n"
        f"QWidget#typedStartField {{ background: {band}; }}\n"
        f"QLineEdit#typedStartInput {{ color: {ink}; }}\n"
        f"QWidget#sessionMarks {{ color: {lists}; }}\n"
        f"QPushButton#dangerButton {{ color: {words}; }}\n"
        f"QLabel#mountainsDetailTitle {{ color: {words}; }}\n"
        f"QFrame#mountainsDetailCard, QListWidget#mountainsPeakList {{ background: {band}; color: {words}; border-color: {edge}; }}\n"
        f"QScrollBar:vertical, QScrollBar:horizontal {{ background: {toward(day.color(_Role.Window), theme.page)}; border: none; }}\n"
        f"QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{ background: {edge}; border-radius: 4px; min-height: 20px; min-width: 20px; }}\n"
        f"QScrollBar::add-line, QScrollBar::sub-line {{ background: none; border: none; height: 0px; width: 0px; }}\n"
        f"QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}\n"
    )
