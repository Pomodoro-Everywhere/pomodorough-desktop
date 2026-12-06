"""R55-D01: the boundaries of the page's choice between the dial forms.

Each comparison is checked at the measured value and one pixel past it, so
a comparison that drops its equal case fails here. No pixel constant is
used: every page is built from measurements of the real window.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import replace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QApplication
from test_r2_c_m3_timer_width import _timer_window
from test_r52_d05_nav_reflow import _scaled_font

from pomodorough import task_picker_row
from pomodorough.timer_dial_fit import tallest_column
from pomodorough.timer_dial_form import TimerDialForm

BASE_POINTS = 9.0
LOCALES = ("en", "ar-XB")
# The page's own choice, called past any form forced by another test.
PAGE_CHOICE = TimerDialForm._compact_arrangement
STOP_SOUND_LEVEL = "pomodorough.timer_dial_form.tallest_column_below_leading_rows"


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@pytest.mark.parametrize("locale", LOCALES)
def test_round_dial_stays_while_its_column_fits_the_page_exactly(app, tmp_path, locale):
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        form = window.timer_screen.dial_form
        page = window.timer_screen.left_layout.geometry().size()
        tallest = tallest_column(*form._round_dial_column(page))
        assert tallest > page.height()
        assert PAGE_CHOICE(form, QSize(page.width(), tallest)) is None
        assert PAGE_CHOICE(form, QSize(page.width(), tallest - 1)) is not None


def _page_where_controls_scroll(form, page: QSize, side: int, round_dial) -> QSize:
    """The tallest page no taller than this one on which the controls
    beside the readout's side scroll and the primary action stays whole."""
    for height in range(page.height(), 0, -1):
        shorter = QSize(page.width(), height)
        with patch(STOP_SOUND_LEVEL, return_value=page.height() * 2):
            arrangement = form._arrangement(shorter, side, round_dial)
        if not arrangement.controls_in_view and arrangement.serves_page:
            return shorter
    raise AssertionError("no page scrolls the controls with the primary whole")


@pytest.mark.parametrize("locale", LOCALES)
def test_compact_serves_a_scrolling_page_that_keeps_stop_sound_as_high(
    app, tmp_path, locale
):
    # Both forms scroll: the compact readout serves the page while its
    # column is no taller than the round dial's column under the picker.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "minimum") as window,
    ):
        form = window.timer_screen.dial_form
        page = window.timer_screen.left_layout.geometry().size()
        round_dial = form._round_dial_column(page)
        side = form._side_widths(page)[0]
        page = _page_where_controls_scroll(form, page, side, round_dial)
        column = form._compact_fit(page, side)[1]
        with patch(STOP_SOUND_LEVEL, return_value=column):
            assert form._arrangement(page, side, round_dial).serves_page
        with patch(STOP_SOUND_LEVEL, return_value=column - 1):
            assert not form._arrangement(page, side, round_dial).serves_page


def _scrolling_compact_page(form, window):
    """A page on which the controls beside the row scroll and keep the
    primary action whole, the row's side and the round dial's column."""
    page = window.timer_screen.left_layout.geometry().size()
    side = form._side_widths(page)[0]
    page = _page_where_controls_scroll(form, page, side, form._round_dial_column(page))
    return page, side, form._round_dial_column(page)


@pytest.mark.parametrize("locale", LOCALES)
def test_round_dial_column_counts_with_the_compact_labels_below_the_fold(
    app, tmp_path, locale
):
    # Where Stop Sound stays below the fold beside the round dial, a round
    # dial column that is shorter only for its wider button budget does not
    # keep the round dial: one page width did, in a walk that otherwise
    # showed the compact readout on both sides of it.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "minimum") as window,
    ):
        form = window.timer_screen.dial_form
        page, side, round_dial = _scrolling_compact_page(form, window)
        column = form._compact_fit(page, side)[1]
        assert column - 1 > page.height()

        def round_column(_chrome, sizes, _width):
            return column - 1 if sizes is round_dial[1] else column

        with patch(STOP_SOUND_LEVEL, side_effect=round_column):
            assert form._arrangement(page, side, round_dial).serves_page


@pytest.mark.parametrize("locale", LOCALES)
def test_compact_never_serves_a_scrolling_page_where_the_round_dial_shows_stop_sound(
    app, tmp_path, locale
):
    # Where Stop Sound shows beside the round dial once the controls
    # scroll, the round dial's own labels count.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "minimum") as window,
    ):
        form = window.timer_screen.dial_form
        page, side, round_dial = _scrolling_compact_page(form, window)
        column = form._compact_fit(page, side)[1]

        def round_column(_chrome, sizes, _width):
            return page.height() if sizes is round_dial[1] else column

        with patch(STOP_SOUND_LEVEL, side_effect=round_column):
            assert not form._arrangement(page, side, round_dial).serves_page


def _arrangement_at_overflow(form, page: QSize, side: int, overflow: int):
    """The arrangement on a page as wide as this one, on which the column
    beside the readout's side overflows by overflow pixels."""
    column = form._compact_fit(page, side)[1]
    on_page = QSize(page.width(), column - overflow)
    assert form._compact_fit(on_page, side)[1] == column
    return form._arrangement(on_page, side, form._round_dial_column(on_page))


@pytest.mark.parametrize("locale", LOCALES)
def test_controls_are_in_view_on_a_page_exactly_as_tall_as_their_column(
    app, tmp_path, locale
):
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        form = window.timer_screen.dial_form
        page = window.timer_screen.left_layout.geometry().size()
        side = form._side_widths(page)[0]
        assert not window.timer_screen.margins_absorb(0)
        assert _arrangement_at_overflow(form, page, side, 0).controls_in_view


@pytest.mark.parametrize("locale", LOCALES)
def test_stop_sound_shows_while_the_overflow_is_within_the_column_chrome(
    app, tmp_path, locale
):
    # The scroll moves the primary action up to the column's top chrome,
    # so Stop Sound shows while the overflow is no more than the chrome.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        form = window.timer_screen.dial_form
        page = window.timer_screen.left_layout.geometry().size()
        side = form._side_widths(page)[0]
        chrome = form._column_chrome().height
        at_chrome = _arrangement_at_overflow(form, page, side, chrome)
        past_chrome = _arrangement_at_overflow(form, page, side, chrome + 1)
        assert not at_chrome.controls_in_view
        assert at_chrome.stop_sound_shows
        assert not past_chrome.stop_sound_shows


def _lengthen_label(panel) -> None:
    label = next(
        item.widget()
        for item in task_picker_row._items(panel)
        if item.hasHeightForWidth()
    )
    label.setText(" ".join([label.text()] * 3))


def _stacked_step_past_the_row(panel, least: int) -> int:
    """The first width past least and under the preferred row at which
    the stacked panel gets shorter."""
    preferred = task_picker_row.row_width(panel, preferred=True)
    for width in range(least + 1, preferred):
        if task_picker_row.stacked_height(
            panel, width
        ) < task_picker_row.stacked_height(panel, width - 1):
            return width
    raise AssertionError("the stacked panel keeps its height up to the row")


@pytest.mark.parametrize("locale", LOCALES)
def test_side_widths_reach_a_stacked_picker_wider_than_the_row(app, tmp_path, locale):
    # A room the stacked panel fits only wider than the row's least width:
    # the side widths must still offer that stacked side. A label of many
    # words, like a long translation, keeps wrapping past the row's width.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        screen = window.timer_screen
        panel = screen.task_selector_panel
        _lengthen_label(panel)
        readout = screen.clock.readout_minimum().width()
        row = max(readout, task_picker_row.row_width(panel, preferred=False))
        width = _stacked_step_past_the_row(panel, row)
        room = task_picker_row.stacked_height(panel, width)
        assert task_picker_row.row_height(panel) <= room
        page = screen.left_layout.geometry().size()
        height = page.height() + room - screen.room_below_readout(page.height())
        assert screen.room_below_readout(height) == room
        widths = screen.dial_form._side_widths(QSize(page.width(), height))
        assert widths[0] == row
        assert width in widths


def _title_stack_side(screen) -> int:
    """The side of the title stack: the least that shows the title whole
    with the label above the picker, and no narrower than the readout."""
    panel = screen.task_selector_panel
    title = screen.strings.text("task.none")
    stacked = task_picker_row.whole_title_widths(panel, title)[0]
    return max(screen.clock.readout_minimum().width(), stacked)


@pytest.mark.parametrize("locale", LOCALES)
def test_title_stack_lets_the_readout_lack_at_most_one_line(app, tmp_path, locale):
    # The readout scales down for the whole title by no more than one line
    # of text; past that the label stays where the room puts it.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        screen = window.timer_screen
        form = screen.dial_form
        page = screen.left_layout.geometry().size()
        round_dial = form._round_dial_column(page)
        room = screen.room_below_readout(page.height())
        line = screen.fontMetrics().height()
        for lack, offered in ((line, True), (line + 1, False)):
            with patch.object(
                task_picker_row, "stacked_height", return_value=room + lack
            ):
                stacks = form._title_stacks(page, round_dial)
            assert bool(stacks) is offered, lack
        stack = form._title_stacks(page, round_dial)[0]
        assert stack.side == _title_stack_side(screen)
        assert stack.picker.stacked
        assert stack.picker.title_whole


@pytest.mark.parametrize("locale", LOCALES)
def test_title_stack_leaves_the_controls_room_on_the_page(app, tmp_path, locale):
    # Like the side widths, a title stack as wide as the page beside the
    # spacing leaves the controls nothing and is not offered.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        screen = window.timer_screen
        form = screen.dial_form
        page = screen.left_layout.geometry().size()
        side = _title_stack_side(screen)
        widest = side + screen.left_layout.spacing()
        room = screen.room_below_readout(page.height())
        for width, offered in ((widest, False), (widest + 1, True)):
            narrow = QSize(width, page.height())
            with patch.object(task_picker_row, "stacked_height", return_value=room):
                stacks = form._title_stacks(narrow, form._round_dial_column(narrow))
            assert bool(stacks) is offered, width


@pytest.mark.parametrize("locale", LOCALES)
def test_title_stack_picks_among_arrangements_but_never_brings_the_compact_readout(
    app, tmp_path, locale
):
    # Whether the compact readout shows stays with the side widths, so the
    # form keeps its single switch in a walk; the title stack only wins
    # among serving arrangements, on a whole title over the readout.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        screen = window.timer_screen
        form = screen.dial_form
        page = screen.left_layout.geometry().size()
        round_dial = form._round_dial_column(page)
        row = form._arrangements(page, round_dial)[0]
        stack = replace(
            row,
            side=row.side + 1,
            picker=replace(row.picker, stacked=True, title_whole=True),
            readout_holds=False,
        )
        cut_row = replace(row, picker=replace(row.picker, title_whole=False))
        with (
            patch.object(TimerDialForm, "_arrangements", lambda *_: [cut_row]),
            patch.object(TimerDialForm, "_title_stacks", lambda *_: [stack]),
        ):
            assert PAGE_CHOICE(form, page) == stack
        idle_row = replace(cut_row, serves_page=False)
        with (
            patch.object(TimerDialForm, "_arrangements", lambda *_: [idle_row]),
            patch.object(TimerDialForm, "_title_stacks", lambda *_: [stack]),
        ):
            assert PAGE_CHOICE(form, page) is None


@pytest.mark.parametrize("locale", LOCALES)
def test_side_widths_drop_a_narrower_side_where_the_label_cannot_stack(
    app, tmp_path, locale
):
    # Narrower than the row, the label must go above the picker. Where the
    # stacked panel is taller than the room and the row is not, such a side
    # would squeeze the row instead, so the side widths leave it out; the
    # title stack offers it apart, with the label above the picker.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        screen = window.timer_screen
        panel = screen.task_selector_panel
        page = screen.left_layout.geometry().size()
        row = screen.dial_form._side_widths(page)[0]
        narrower = row - 1
        stacked = task_picker_row.stacked_height(panel, narrower)
        assert task_picker_row.row_height(panel) < stacked
        for room, offered in (
            (task_picker_row.row_height(panel), False),
            (stacked, True),
        ):
            height = page.height() + room - screen.room_below_readout(page.height())
            assert screen.room_below_readout(height) == room
            with patch.object(
                task_picker_row, "whole_title_widths", return_value=(narrower, row)
            ):
                widths = screen.dial_form._side_widths(QSize(page.width(), height))
            assert (narrower in widths) is offered, room


@pytest.mark.parametrize("locale", LOCALES)
def test_whole_title_wins_over_a_column_at_most_one_line_shorter(app, tmp_path, locale):
    # Where Stop Sound stays cut, the side with a whole title may make the
    # controls' column up to one line of text taller; one pixel more and
    # the shorter column wins (R55-D01).
    with (
        _scaled_font(app, BASE_POINTS * 2.5),
        _timer_window(app, tmp_path, locale, "default") as window,
    ):
        screen = window.timer_screen
        form = screen.dial_form
        page = screen.left_layout.geometry().size()
        assert tallest_column(*form._round_dial_column(page)) > page.height()
        line = screen.fontMetrics().height()
        cut = form._arrangements(page, form._round_dial_column(page))[0]
        cut = replace(
            cut,
            controls_in_view=False,
            stop_sound_shows=False,
            serves_page=True,
            picker=replace(cut.picker, title_whole=False),
        )
        for extra, title_wins in ((line, True), (line + 1, False)):
            whole = replace(
                cut,
                side=cut.side + 1,
                column=cut.column + extra,
                picker=replace(cut.picker, title_whole=True),
            )
            with (
                patch.object(TimerDialForm, "_arrangements", lambda *_: [cut, whole]),
                patch.object(TimerDialForm, "_title_stacks", lambda *_: []),
            ):
                chosen = PAGE_CHOICE(form, page)
            assert (chosen == whole) is title_wins, extra
