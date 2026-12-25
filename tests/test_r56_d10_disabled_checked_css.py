"""Regression tests for R56-D10: CSS specificity masking disabled checked buttons.

QSS rules for checked TaskFocusButton and checked phase buttons previously
outranked ``QPushButton:disabled``, leaving checked buttons painted in full
active navy/porcelain/coral when mutations were disabled (e.g. during history
resolution). Header/brand buttons in ``ui_views.py`` had the same specificity
gap. These tests verify both the QSS rules and the rendered offscreen pixels
and WCAG AA contrast in light and dark palettes.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QImage, QPalette
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QHBoxLayout,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pomodorough.network_screen import NetworkScreen
from pomodorough.railway_palette import (
    PLATFORM,
    PLATFORM_DEEP,
    SIGNAL,
    SKY,
    STEEL,
    TEXT_CONTRAST,
    TICKET,
    contrast_ratio,
)
from pomodorough.ui_motion import PageFade, _Reveal
from pomodorough.ui_views import MainWindowViewMixin

PALETTE_ROLES = {
    "light": {
        "Window": "#efefef",
        "WindowText": "#000000",
        "Base": "#ffffff",
        "AlternateBase": "#f7f7f7",
        "Text": "#000000",
        "Button": "#efefef",
        "ButtonText": "#000000",
        "Mid": "#b8b8b8",
        "Midlight": "#cacaca",
        "Dark": "#9f9f9f",
        "Light": "#ffffff",
        "Shadow": "#767676",
    },
    "dark": {
        "Window": "#1e1f22",
        "WindowText": "#e6e6e6",
        "Base": "#2b2d30",
        "AlternateBase": "#323438",
        "Text": "#e6e6e6",
        "Button": "#3a3c40",
        "ButtonText": "#e6e6e6",
        "Mid": "#5a5c60",
        "Midlight": "#44464a",
        "Dark": "#101113",
        "Light": "#5e6064",
        "Shadow": "#000000",
    },
}

DEFAULT_SETTINGS = {
    "durations": {"focus": 25, "short_break": 5, "long_break": 15},
    "autoStartBreaks": False,
}


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def _process(app: QApplication, rounds: int = 8) -> None:
    for _ in range(rounds):
        app.processEvents()


@contextmanager
def _themed_palette(app: QApplication, theme: str) -> Iterator[QPalette]:
    previous = QPalette(QApplication.palette())
    palette = QPalette()
    for role, color in PALETTE_ROLES[theme].items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(color))
    QApplication.setPalette(palette)
    _process(app)
    try:
        yield palette
    finally:
        QApplication.setPalette(previous)
        _process(app)


def _composed_stylesheet() -> str:
    return "\n".join(
        (
            MainWindowViewMixin._stylesheet(),
            NetworkScreen.stylesheet(),
        )
    )


def _grab(app: QApplication, widget: QWidget) -> QImage:
    _process(app)
    # Compare the indicator at its final position in both button states.
    for effect in widget.findChildren(_Reveal) + widget.findChildren(PageFade):
        effect.animation.setCurrentTime(effect.animation.duration())
    return widget.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)


def _pixel_counts(image: QImage, rect: QRect) -> Counter[int]:
    visible = rect.intersected(image.rect())
    return Counter(
        image.pixel(x, y)
        for y in range(visible.top(), visible.bottom() + 1)
        for x in range(visible.left(), visible.right() + 1)
    )


def _rect_in(host: QWidget, widget: QWidget) -> QRect:
    return QRect(widget.mapTo(host, QPoint(0, 0)), widget.size())


def _surface_and_glyph(
    host: QWidget, image: QImage, button: QAbstractButton
) -> tuple[QColor, QColor, Counter[int]]:
    rect = _rect_in(host, button)
    interior = rect.adjusted(4, 4, -4, -6)
    counts = _pixel_counts(image, interior if interior.isValid() else rect)
    surface = QColor(counts.most_common(1)[0][0])
    glyph_candidates = [QColor(rgb) for rgb, count in counts.items() if count >= 2]
    glyph = max(glyph_candidates, key=lambda c: contrast_ratio(c, surface))
    return surface, glyph, counts


def _bottom_strip_counts(host: QWidget, image: QImage, widget: QWidget) -> Counter[int]:
    rect = _rect_in(host, widget)
    strip = QRect(rect.left() + 6, rect.bottom() - 4, max(1, rect.width() - 12), 4)
    return _pixel_counts(image, strip)


def test_stylesheets_define_checked_disabled_rules(app: QApplication) -> None:
    window_css = MainWindowViewMixin._stylesheet()
    composed = _composed_stylesheet()

    assert 'QPushButton[screen="true"]:checked:disabled' in window_css
    assert "QToolButton#settingsButton:checked:disabled" in window_css
    assert "QPushButton#accountButton:disabled" in window_css
    assert "palette(highlight)" not in composed
    assert "@" not in composed.replace("@media", "")


def _build_brand_button_host() -> tuple[QWidget, dict[str, QAbstractButton]]:
    host = QWidget()
    outer = QVBoxLayout(host)
    band = QWidget()
    band.setObjectName("headerBand")
    band.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    band_layout = QHBoxLayout(band)

    nav_btn = QPushButton("Timer")
    nav_btn.setCheckable(True)
    nav_btn.setChecked(True)
    nav_btn.setProperty("screen", True)
    settings_btn = QToolButton()
    settings_btn.setObjectName("settingsButton")
    settings_btn.setText("⚙")
    settings_btn.setCheckable(True)
    settings_btn.setChecked(True)
    account_btn = QPushButton("Sign in")
    account_btn.setObjectName("accountButton")
    for btn in (nav_btn, settings_btn, account_btn):
        band_layout.addWidget(btn)

    primary_btn = QPushButton("Start")
    primary_btn.setObjectName("primaryButton")
    danger_btn = QPushButton("Cancel")
    danger_btn.setObjectName("dangerButton")
    outer.addWidget(band)
    outer.addWidget(primary_btn)
    outer.addWidget(danger_btn)
    host.setStyleSheet(_composed_stylesheet())
    host.resize(520, 260)
    host.show()
    return host, {
        "nav": nav_btn,
        "settings": settings_btn,
        "account": account_btn,
        "primary": primary_btn,
        "danger": danger_btn,
    }


@pytest.mark.parametrize("theme", ("light", "dark"))
def test_header_and_brand_disabled_buttons_render_muted_with_contrast(
    app: QApplication, theme: str
) -> None:
    with _themed_palette(app, theme) as palette:
        host, buttons = _build_brand_button_host()
        try:
            _process(app, 12)
            # Showing the host auto-focuses its first button, whose :focus
            # border overrides the enabled :checked coral left accent.
            buttons["nav"].clearFocus()
            _process(app, 6)
            enabled_img = _grab(app, host)
            nav_enabled_pixels = _pixel_counts(enabled_img, _rect_in(host, buttons["nav"]))
            assert QColor(SIGNAL).rgb() in nav_enabled_pixels
            assert QColor(TICKET).rgb() in nav_enabled_pixels

            for btn in buttons.values():
                btn.setEnabled(False)
            _process(app, 12)
            disabled_img = _grab(app, host)

            nav_pixels = _pixel_counts(disabled_img, _rect_in(host, buttons["nav"]))
            assert QColor(SIGNAL).rgb() not in nav_pixels
            assert QColor(TICKET).rgb() not in nav_pixels
            assert QColor(STEEL).rgb() in nav_pixels

            for key, expected_bg in (
                ("nav", QColor(PLATFORM_DEEP)),
                ("settings", QColor(PLATFORM_DEEP)),
                ("account", QColor(SKY if theme == "light" else PLATFORM)),
            ):
                surface, glyph, _ = _surface_and_glyph(host, disabled_img, buttons[key])
                assert surface == expected_bg
                assert contrast_ratio(glyph, surface) >= TEXT_CONTRAST

            expected_midlight = palette.color(QPalette.ColorRole.Midlight)
            for key in ("primary", "danger"):
                surface, glyph, _ = _surface_and_glyph(host, disabled_img, buttons[key])
                assert surface == expected_midlight
                assert contrast_ratio(glyph, surface) >= TEXT_CONTRAST
        finally:
            host.close()
            host.deleteLater()
            _process(app)
