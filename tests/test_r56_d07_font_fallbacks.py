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
from PySide6.QtGui import QFont, QFontInfo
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


def test_darwin_font_families_use_macos_stacks_with_generic_fallbacks() -> None:
    resolved = font_families_for("darwin")
    assert _css_families(resolved.ui_sans_css) == ["Helvetica Neue", "sans-serif"]
    assert _css_families(resolved.display_condensed_css) == [
        "Helvetica Neue",
        "sans-serif",
    ]
    assert resolved.display_condensed_family == "Helvetica Neue"
    assert _css_families(resolved.mono_css) == ["Menlo", "monospace"]
    assert resolved.mono_family == "Menlo"


def test_windows_font_families_use_windows_stacks_without_dejavu() -> None:
    resolved = font_families_for("win32")
    assert _css_families(resolved.ui_sans_css) == ["Segoe UI", "sans-serif"]
    assert _css_families(resolved.display_condensed_css) == [
        "Bahnschrift",
        "Segoe UI",
        "sans-serif",
    ]
    assert resolved.display_condensed_family == "Bahnschrift"
    assert _css_families(resolved.mono_css) == [
        "Consolas",
        "Courier New",
        "monospace",
    ]
    assert resolved.mono_family == "Consolas"
    for value in (
        resolved.ui_sans_css,
        resolved.display_condensed_css,
        resolved.display_condensed_family,
        resolved.mono_css,
        resolved.mono_family,
        *resolved.mono_fallback_families,
    ):
        assert "DejaVu" not in value
    assert resolved.mono_fallback_families == ("Courier New", "Lucida Console")


@pytest.mark.parametrize("platform", ["linux", "freebsd"])
def test_linux_and_other_platforms_keep_dejavu_with_generic_fallbacks(
    platform: str,
) -> None:
    resolved = font_families_for(platform)
    assert _css_families(resolved.ui_sans_css) == ["Noto Sans", "sans-serif"]
    assert _css_families(resolved.display_condensed_css) == [
        "DejaVu Sans Condensed",
        "sans-serif",
    ]
    assert resolved.display_condensed_family == "DejaVu Sans Condensed"
    assert _css_families(resolved.mono_css) == ["DejaVu Sans Mono", "monospace"]
    assert resolved.mono_family == "DejaVu Sans Mono"


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux", "freebsd"])
def test_every_platform_declares_generic_fallbacks_and_matching_primary(
    platform: str,
) -> None:
    resolved = font_families_for(platform)
    assert _css_families(resolved.ui_sans_css)[-1] == "sans-serif"
    condensed_stack = _css_families(resolved.display_condensed_css)
    assert condensed_stack[0] == resolved.display_condensed_family
    assert condensed_stack[-1] == "sans-serif"
    mono_stack = _css_families(resolved.mono_css)
    assert mono_stack[0] == resolved.mono_family
    assert mono_stack[-1] == "monospace"


def test_module_constants_match_current_platform() -> None:
    expected = font_families_for(sys.platform)
    assert font_families.UI_SANS_CSS == expected.ui_sans_css
    assert font_families.DISPLAY_CONDENSED_CSS == expected.display_condensed_css
    assert font_families.DISPLAY_CONDENSED_FAMILY == expected.display_condensed_family
    assert font_families.MONO_CSS == expected.mono_css
    assert font_families.MONO_FAMILY == expected.mono_family
    assert font_families.MONO_FALLBACK_FAMILIES == expected.mono_fallback_families


def test_stylesheets_include_resolved_generic_font_fallbacks(
    app: QApplication,
) -> None:
    sheets = (
        MainWindowViewMixin._stylesheet(),
        TimerScreen.stylesheet(),
        NetworkScreen.stylesheet(),
    )
    for sheet in sheets:
        assert "@ui_sans" not in sheet
        assert "@condensed" not in sheet
        assert "@mono" not in sheet
        assert font_families.MONO_CSS in sheet
    assert font_families.UI_SANS_CSS in sheets[0]
    assert font_families.DISPLAY_CONDENSED_CSS in sheets[0]


def test_readout_countdown_font_sets_monospace_style_hint_and_fixed_pitch(
    app: QApplication,
) -> None:
    state = ReadoutState("25:00", "Focus", "Running", 0.5, 2)
    face = ReadoutFace(QFont(app.font()), state, Qt.LayoutDirection.LeftToRight)
    assert face._countdown_font.family() == font_families.MONO_FAMILY
    assert face._countdown_font.styleHint() == QFont.StyleHint.Monospace
    assert face._countdown_font.fixedPitch() is True
    assert QFontInfo(face._countdown_font).fixedPitch() is True


def test_readout_countdown_font_falls_back_to_fixed_pitch_when_family_missing(
    app: QApplication,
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
    app: QApplication,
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
