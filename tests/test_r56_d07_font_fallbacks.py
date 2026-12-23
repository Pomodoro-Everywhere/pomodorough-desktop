"""Regression tests for R56-D07: cross-platform font stacks and fallbacks.

Previously font_families.py only branched on macOS, pinning Linux-only DejaVu
families with no Windows stacks, no generic CSS fallbacks, and no monospace
style hint on ReadoutFace._countdown_font.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontInfo, QFontMetricsF
from PySide6.QtWidgets import QApplication

from pomodorough import font_families, timer_readout_face
from pomodorough.font_families import font_families_for
from pomodorough.network_screen import NetworkScreen
from pomodorough.timer_readout_face import ReadoutFace, ReadoutState
from pomodorough.timer_screen import TimerScreen
from pomodorough.ui_views import MainWindowViewMixin


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def _css_families(stack: str) -> list[str]:
    return [part.strip().strip('"') for part in stack.split(",")]


def test_darwin_font_families_use_the_brand_face() -> None:
    resolved = font_families_for("darwin")
    assert _css_families(resolved.brand_css) == ["Avenir Next", "sans-serif"]
    assert resolved.brand_family == "Avenir Next"
    assert resolved.mono_family == "Menlo"
    assert resolved.mono_fallback_families == ("Monaco",)


def test_windows_font_families_use_system_ui_without_dejavu() -> None:
    resolved = font_families_for("win32")
    assert _css_families(resolved.brand_css) == ["Segoe UI", "sans-serif"]
    assert resolved.brand_family == "Segoe UI"
    assert resolved.mono_family == "Consolas"
    for value in (
        resolved.brand_css,
        resolved.brand_family,
        resolved.mono_family,
        *resolved.mono_fallback_families,
    ):
        assert "DejaVu" not in value
    assert resolved.mono_fallback_families == ("Lucida Console",)


@pytest.mark.parametrize("platform", ["linux", "freebsd"])
def test_linux_and_other_platforms_use_system_ui_with_dejavu_mono(
    platform: str,
) -> None:
    resolved = font_families_for(platform)
    assert _css_families(resolved.brand_css) == ["Noto Sans", "sans-serif"]
    assert resolved.brand_family == "Noto Sans"
    assert resolved.mono_family == "DejaVu Sans Mono"


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux", "freebsd"])
def test_every_platform_declares_generic_fallbacks_and_matching_primary(
    platform: str,
) -> None:
    resolved = font_families_for(platform)
    brand_stack = _css_families(resolved.brand_css)
    assert brand_stack[0] == resolved.brand_family
    assert brand_stack[-1] == "sans-serif"


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux", "freebsd"])
def test_no_platform_names_a_face_the_brand_retired(platform: str) -> None:
    resolved = font_families_for(platform)
    named = " ".join(
        (
            resolved.brand_css,
            resolved.brand_family,
            resolved.mono_family,
            *resolved.mono_fallback_families,
        )
    )
    for retired in ("Courier", "Impact", "Trebuchet", "Bahnschrift", "Condensed"):
        assert retired not in named


def test_module_constants_match_current_platform() -> None:
    expected = font_families_for(sys.platform)
    assert font_families.BRAND_CSS == expected.brand_css
    assert font_families.BRAND_FAMILY == expected.brand_family
    assert font_families.MONO_FAMILY == expected.mono_family
    assert font_families.MONO_FALLBACK_FAMILIES == expected.mono_fallback_families


def test_apply_brand_typeface_keeps_the_system_size(app: QApplication) -> None:
    previous = QFont(app.font())
    try:
        font_families.apply_brand_typeface(app)
        assert app.font().families() == [font_families.BRAND_FAMILY]
        assert app.font().pointSizeF() == previous.pointSizeF()
        assert app.font().pixelSize() == previous.pixelSize()
    finally:
        app.setFont(previous)


def test_stylesheets_set_the_brand_stack_and_no_monospace_stack(
    app: QApplication,
) -> None:
    sheets = (
        MainWindowViewMixin._stylesheet(),
        TimerScreen.stylesheet(),
        NetworkScreen.stylesheet(),
    )
    for sheet in sheets:
        assert "@brand" not in sheet
        assert font_families.BRAND_CSS in sheet
        assert "monospace" not in sheet
        assert font_families.MONO_FAMILY not in sheet


def test_readout_countdown_font_keeps_the_face_with_tabular_digits(
    app: QApplication,
) -> None:
    state = ReadoutState("25:00", "Focus", "Running", 0.5, 2)
    font = QFont(app.font())
    font.setFamilies([font_families.BRAND_FAMILY])
    face = ReadoutFace(font, state, Qt.LayoutDirection.LeftToRight)
    countdown = face._countdown_font
    assert countdown.families() == [font_families.BRAND_FAMILY]
    assert countdown.featureValue(QFont.Tag("tnum")) == 1
    metrics = QFontMetricsF(countdown)
    assert len({metrics.horizontalAdvance(digit) for digit in "0123456789"}) == 1


@pytest.fixture
def proportional_digits() -> Iterator[None]:
    """The brand face measured with proportional digits, as a face without tnum."""
    with patch.object(timer_readout_face, "_has_tabular_digits", return_value=False):
        yield


def test_readout_countdown_font_falls_back_to_fixed_pitch_when_family_missing(
    app: QApplication, proportional_digits: None
) -> None:
    state = ReadoutState("25:00", "Focus", "Running", 0.5, 2)
    with patch.object(
        timer_readout_face, "MONO_FAMILY", "PomodoroughMissingMonoFamily"
    ):
        face = ReadoutFace(QFont(app.font()), state, Qt.LayoutDirection.LeftToRight)
    assert face._countdown_font.family() == "PomodoroughMissingMonoFamily"
    fallback_count = len(font_families.MONO_FALLBACK_FAMILIES)
    assert face._countdown_font.families()[1 : 1 + fallback_count] == list(
        font_families.MONO_FALLBACK_FAMILIES
    )
    assert face._countdown_font.styleHint() == QFont.StyleHint.Monospace
    assert face._countdown_font.fixedPitch() is True
    assert QFontInfo(face._countdown_font).fixedPitch() is True


def test_readout_countdown_font_probes_database_when_style_hint_is_not_fixed_pitch(
    app: QApplication, proportional_digits: None
) -> None:
    """Windows offscreen (QFreeTypeFontDatabase) ignores StyleHint.Monospace when
    every named family is absent; ReadoutFace must still append an installed
    fixed-pitch family from QFontDatabase."""
    state = ReadoutState("25:00", "Focus", "Running", 0.5, 2)

    class _NoStyleHintInfo:
        def __init__(self, font: QFont) -> None:
            self._font = font

        def fixedPitch(self) -> bool:
            return "SyntheticFixedMono" in self._font.families()

    with (
        patch.object(timer_readout_face, "MONO_FAMILY", "MissingPrimaryMono"),
        patch.object(
            timer_readout_face,
            "MONO_FALLBACK_FAMILIES",
            ("MissingFallbackMono",),
        ),
        patch.object(
            timer_readout_face.QFontDatabase,
            "families",
            return_value=["ProportionalSans", "SyntheticFixedMono"],
        ),
        patch.object(
            timer_readout_face.QFontDatabase,
            "isFixedPitch",
            side_effect=lambda name: name == "SyntheticFixedMono",
        ),
        patch.object(timer_readout_face, "QFontInfo", _NoStyleHintInfo),
    ):
        face = ReadoutFace(QFont(app.font()), state, Qt.LayoutDirection.LeftToRight)

    assert face._countdown_font.family() == "MissingPrimaryMono"
    assert face._countdown_font.families() == [
        "MissingPrimaryMono",
        "MissingFallbackMono",
        "SyntheticFixedMono",
    ]
    assert face._countdown_font.styleHint() == QFont.StyleHint.Monospace
    assert face._countdown_font.fixedPitch() is True
