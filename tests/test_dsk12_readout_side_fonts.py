"""R55-D01: the compact readout's side holds its contents at every font.

A font family decides the line height and the letter widths at one point
size. The DSK-12 cases were accepted with the macOS system font; a font
with a taller line (Noto Sans, Nimbus Sans) left the readout less than its
least height above the task picker, and one with wider letters cut the
picker's title. Each case runs here with several font families and with
the host's own font, which never skips. A family the host does not have is
skipped.

No case skips for its page. Each asserts that the page chose one form,
that the form loses nothing the other form shows, and that the readout's
side holds its contents wherever an arrangement with the controls in view
can.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from conftest import resolved_font_family, restore_application_font
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication
from reusable_window import ReusableWindowPool
from test_dsk12_compact_readout import (
    BASE_POINTS,
    LOCALES,
    _assert_chosen_form_serves,
    _title_cut,
)
from test_r52_d05_nav_reflow import _process
from test_ux_r3_timer_flow import SOUND_STATES, _show_state

# The empty family keeps the host's font.
HOST_FONT = ""
FONT_FAMILIES = (
    HOST_FONT,
    "Noto Sans",
    "DejaVu Sans",
    "Nimbus Sans",
    "Helvetica Neue",
    "Avenir Next",
    "Verdana",
)
WINDOW_SIZES = ("default", "minimum")
FONT_SCALES = (1.5, 1.75, 2.0, 2.5)
_WINDOW_POOL = ReusableWindowPool(authenticated=False)


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@pytest.fixture(scope="module", autouse=True)
def _dispose_window_pool() -> Iterator[None]:
    yield
    _WINDOW_POOL.close_all()


_INSTALLED_FAMILIES: frozenset[str] | None = None


def _installed_families() -> frozenset[str]:
    """Installed family names without fontconfig foundry suffixes."""
    global _INSTALLED_FAMILIES
    if _INSTALLED_FAMILIES is None:
        _INSTALLED_FAMILIES = frozenset(
            name.split(" [")[0] for name in QFontDatabase.families()
        )
    return _INSTALLED_FAMILIES


def _resolved_family(font: QFont) -> str:
    """The family Qt draws with, without the foundry fontconfig appends."""
    return resolved_font_family(font)


@contextmanager
def _font_with_scale(app: QApplication, family: str, point_size: float):
    if family != HOST_FONT and family not in _installed_families():
        pytest.skip(f"the host has no {family} font")
    previous = QFont(QApplication.font())
    previous_resolved = _resolved_family(previous)
    font = QFont(previous)
    if family != HOST_FONT:
        font.setFamily(family)
        if _resolved_family(font) != family:
            pytest.skip(f"the host has no {family} font")
    font.setPointSizeF(point_size)
    QApplication.setFont(font)
    _process(app, 4)
    try:
        yield
    finally:
        restore_application_font(app, previous, previous_resolved)


@contextmanager
def _timer_window_with_font(app, _tmp_path, family, scale, locale, size):
    with (
        _font_with_scale(app, family, BASE_POINTS * scale),
        _WINDOW_POOL.timer_window(app, locale, size) as window,
    ):
        yield window


def _assert_side_holds_where_it_can(screen) -> None:
    """The arrangement shown matches its measurement, and its side shows
    the title whole wherever a serving arrangement with the controls in
    view does. The readout keeps its least height where the arrangement
    says it holds."""
    form = screen.dial_form
    page = screen.left_layout.geometry().size()
    chosen = form._compact_arrangement(page)
    assert chosen.side == screen.dial_side_width_for(True)
    clock = screen.clock
    if chosen.readout_holds:
        assert clock.height() >= clock.readout_minimum().height()
    if chosen.picker.title_whole:
        assert _title_cut(screen.task_combo) <= 0
        return
    if not chosen.controls_in_view:
        # Both forms scroll: the side may give way to keep Stop Sound up
        # (DSK-12 note H); _assert_chosen_form_serves covers Stop Sound.
        return
    round_dial = form._round_dial_column(page)
    arrangements = [
        *form._arrangements(page, round_dial),
        *form._title_stacks(page, round_dial),
    ]
    assert not [
        arrangement
        for arrangement in arrangements
        if arrangement.serves_page
        and arrangement.controls_in_view
        and arrangement.picker.title_whole
    ]


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize("scale", FONT_SCALES)
@pytest.mark.parametrize("size", WINDOW_SIZES)
@pytest.mark.parametrize("family", FONT_FAMILIES)
def test_each_font_family_gets_the_form_that_serves_its_page(
    app, tmp_path, family, size, scale, locale
):
    with _timer_window_with_font(app, tmp_path, family, scale, locale, size) as window:
        screen = window.timer_screen
        if not _assert_chosen_form_serves(app, window):
            return
        for label, state in SOUND_STATES.items():
            _show_state(app, window, state)
            assert screen.clock.compact_readout, label
            _assert_side_holds_where_it_can(screen)
