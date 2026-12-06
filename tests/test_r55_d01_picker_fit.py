"""R55-D01: the measurements behind the compact readout's side.

Each boundary is checked at the measured value and one pixel past it, so a
comparison that drops its equal case or a term fails here. No pixel
constant is used.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication
from test_r2_c_m3_timer_width import _timer_window
from test_r55_d01_choice_boundaries import _lengthen_label
from test_r52_d05_nav_reflow import _scaled_font
from test_ux_r3_timer_flow import SOUND_STATES, _show_state

from pomodorough import task_picker_row
from pomodorough.task_picker_row import PickerFit

BASE_POINTS = 9.0


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@pytest.mark.parametrize("title_whole", [True, False])
@pytest.mark.parametrize(
    ("height", "holds"),
    [
        # Room equal to the height: the readout keeps its least height.
        (0, True),
        (-1, True),
        (1, False),
    ],
)
def test_picker_fit_holds_at_the_room_boundary(height, title_whole, holds):
    # The readout's height alone: the rank weighs the title on its own.
    room = 100
    fit = PickerFit(stacked=True, height=room + height, title_whole=title_whole)
    assert fit.holds(room) is holds


@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_picker_shows_the_title_from_its_least_width_on(app, tmp_path, locale):
    # The advance equal to the text field's width shows the whole title.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        screen = window.timer_screen
        combo = screen.task_combo
        title = screen.strings.text("task.none")
        least = combo.least_width_showing(title)
        assert combo.shows_whole(title, least)
        assert not combo.shows_whole(title, least - 1)


def test_whole_title_widths_for_a_title_wider_than_the_least_picker(app, tmp_path):
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, "ar-XB", "default") as window,
    ):
        panel = window.timer_screen.task_selector_panel
        combo = window.timer_screen.task_combo
        title = window.timer_screen.strings.text("task.none") * 3
        assert combo.least_width_showing(title) > combo.minimumSizeHint().width()
        chrome = task_picker_row._chrome(panel)[0]
        stacked, beside = task_picker_row.whole_title_widths(panel, title)
        assert combo.shows_whole(title, stacked - chrome)
        assert not combo.shows_whole(title, stacked - chrome - 1)
        assert combo.shows_whole(title, task_picker_row._row_shares(panel, beside)[1])
        narrower = task_picker_row._row_shares(panel, beside - 1)[1]
        assert not combo.shows_whole(title, narrower)


def test_whole_title_widths_for_a_title_the_least_picker_shows(app, tmp_path):
    # The picker's least width already shows a short title, so neither
    # arrangement needs more than its least width.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, "ar-XB", "default") as window,
    ):
        panel = window.timer_screen.task_selector_panel
        combo = window.timer_screen.task_combo
        title = window.timer_screen.strings.text("task.none")[:1]
        assert combo.least_width_showing(title) <= combo.minimumSizeHint().width()
        assert task_picker_row.whole_title_widths(panel, title) == (
            task_picker_row.stacked_width(panel),
            task_picker_row.row_width(panel, preferred=False),
        )


def test_least_stacked_width_is_the_least_width_that_suits_stacking(app, tmp_path):
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, "ar-XB", "default") as window,
    ):
        panel = window.timer_screen.task_selector_panel
        # A label of many words wraps onto fewer lines as the panel widens,
        # in every font; the label alone wraps the same in some fonts.
        _lengthen_label(panel)
        least = task_picker_row.stacked_width(panel)
        row = task_picker_row.row_width(panel, preferred=True)
        # A room between the stacked height at the least width and under
        # the preferred row suits stacking only part of the way.
        tall = task_picker_row.stacked_height(panel, least)
        short = task_picker_row.stacked_height(panel, row - 1)
        assert short < tall
        room = (tall + short) // 2
        assert task_picker_row.row_height(panel) <= room
        width = task_picker_row.least_stacked_width(panel, room, below=row)
        assert width is not None
        assert task_picker_row.suits_stacking(panel, width, room)
        assert not task_picker_row.suits_stacking(panel, width - 1, room)
        assert task_picker_row.least_stacked_width(panel, short - 1, below=row) is None


def test_least_stacked_width_is_the_least_width_when_it_suits(app, tmp_path):
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, "ar-XB", "default") as window,
    ):
        panel = window.timer_screen.task_selector_panel
        least = task_picker_row.stacked_width(panel)
        row = task_picker_row.row_width(panel, preferred=False)
        room = task_picker_row.stacked_height(panel, least)
        assert task_picker_row.least_stacked_width(panel, room, below=row) == least
        assert task_picker_row.least_stacked_width(panel, room, below=least) is None


def test_row_size_does_not_follow_the_panel_direction(app, tmp_path):
    # D4: a panel left stacked by the compact readout asked the round
    # dial's column for its stacked height.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, "ar-XB", "default") as window,
    ):
        panel = window.timer_screen.task_selector_panel
        width = task_picker_row.row_width(panel, preferred=True)
        task_picker_row.set_stacked(panel, False)
        beside = task_picker_row.row_size(panel, width)
        task_picker_row.set_stacked(panel, True)
        stacked = task_picker_row.row_size(panel, width)
        task_picker_row.set_stacked(panel, False)
        assert stacked == beside
        assert beside[1] < task_picker_row.stacked_height(panel, width)


def test_room_below_readout_follows_the_page_height_it_gets(app, tmp_path):
    # D3: the room is measured on the page passed in, never on the
    # layout's geometry, which a form switch leaves empty.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, "ar-XB", "default") as window,
    ):
        screen = window.timer_screen
        _show_state(app, window, SOUND_STATES["running_sound"])
        laid_out = screen.left_layout.geometry().height()
        readout = screen.clock.readout_minimum().height()
        spacing = screen.readout_layout.spacing()
        for height in (laid_out - readout, laid_out, laid_out + readout):
            assert screen.room_below_readout(height) == height - readout - spacing
