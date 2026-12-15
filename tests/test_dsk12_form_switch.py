"""DSK-12 follow-up: the switch between the round dial and the compact readout.

Acceptance of the first follow-up left four gaps: the task title was cut
under the compact readout, the default window kept a 2 px scroll range,
the minimum window at three times the font lost more of Stop Sound than
before, and parts of the switch had no test that failed without them.

Every expectation is measured from the widgets; no pixel constant is used.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QMargins, QPoint, QRect
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QBoxLayout, QWidget
from reusable_window import ReusableWindowPool
from test_dsk12_compact_readout import (
    _assert_chosen_form_serves,
    _assert_stop_sound_on_the_page,
    _forced_form,
    _readout_side_is_whole,
    _title_cut,
)
from test_r2_c_m3_timer_width import _timer_window
from test_r52_d05_nav_reflow import _process, _scaled_font
from test_ux_r3_timer_flow import QUIET_STATES, SOUND_STATES, _show_state

from pomodorough import task_picker_row
from pomodorough.task_picker_row import PickerFit
from pomodorough.timer_dial_fit import tallest_column
from pomodorough.timer_dial_form import CompactArrangement, TimerDialForm

BASE_POINTS = 9.0
_WINDOW_POOL = ReusableWindowPool(authenticated=False)


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@pytest.fixture(scope="module", autouse=True)
def _dispose_window_pool() -> Iterator[None]:
    yield
    _WINDOW_POOL.close_all()


def _stacked(screen) -> bool:
    direction = screen.task_selector_panel.layout().direction()
    return direction == QBoxLayout.Direction.TopToBottom


def _in_viewport(widget, scroll) -> QRect:
    viewport = scroll.viewport()
    return QRect(widget.mapTo(viewport, QPoint(0, 0)), widget.size())


@pytest.mark.parametrize("label", list(SOUND_STATES))
def test_default_window_shows_sound_controls_without_a_scroll_range(
    app, tmp_path, label
):
    # Low A: at twice the font the pseudo-locale's tallest column was 2 px
    # taller than the page, so the controls kept a scroll range.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _WINDOW_POOL.timer_window(app, "ar-XB", "default") as window,
    ):
        screen = window.timer_screen
        assert _assert_chosen_form_serves(app, window)
        _show_state(app, window, SOUND_STATES[label])
        assert screen.controls_scroll.verticalScrollBar().maximum() == 0
        _assert_stop_sound_on_the_page(window)


def test_column_margins_give_way_by_at_most_half(app, tmp_path):
    with _timer_window(app, tmp_path, "en", "default") as window:
        screen = window.timer_screen
        layout = screen.controls_column.layout()
        full = screen.full_column_margins()
        width = screen.controls_scroll.width()
        most = min(full.top(), full.bottom()) // 2

        def trimmed(by: int) -> QMargins:
            return QMargins(
                full.left(), full.top() - by, full.right(), full.bottom() - by
            )

        screen.follow_dial_form(width, 3)
        assert layout.contentsMargins() == trimmed(2)
        screen.follow_dial_form(width, 2 * most)
        assert layout.contentsMargins() == trimmed(most)
        screen.follow_dial_form(width, 2 * most + 1)
        assert layout.contentsMargins() == full
        screen.follow_dial_form(width, 3)
        screen.follow_dial_form(None)
        assert layout.contentsMargins() == full


@pytest.mark.parametrize("label", ["idle_sound", "completed_sound"])
def test_narrow_readout_side_stacks_the_picker_label(app, tmp_path, label):
    # Low B: under the compact readout the picker had the side's width
    # minus its label, and the task title was cut.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _WINDOW_POOL.timer_window(app, "ar-XB", "default") as window,
    ):
        screen = window.timer_screen
        assert _assert_chosen_form_serves(app, window)
        _show_state(app, window, SOUND_STATES[label])
        # Whether the label goes above the picker depends on the font: a
        # font with narrower letters shows the title whole beside the
        # label. Either way the title is whole and the readout keeps its
        # least height.
        assert _readout_side_is_whole(screen)


def test_readout_side_keeps_the_picker_row_width_while_the_controls_fit(app, tmp_path):
    # Low B: the side counts the label beside the picker, which leaves the
    # buttons less width. That wins whenever the buttons still fit the
    # page; a side only as wide as the stacked picker cut the title here.
    with (
        _scaled_font(app, BASE_POINTS * 1.75),
        _WINDOW_POOL.timer_window(app, "ar-XB", "minimum") as window,
    ):
        screen = window.timer_screen
        assert _assert_chosen_form_serves(app, window)
        _show_state(app, window, SOUND_STATES["idle_sound"])
        assert _title_cut(screen.task_combo) <= 0
        _assert_stop_sound_on_the_page(window)


def test_round_dial_puts_the_picker_label_back_beside_it(app, tmp_path):
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _WINDOW_POOL.timer_window(app, "ar-XB", "default") as window,
    ):
        screen = window.timer_screen
        assert _assert_chosen_form_serves(app, window)
        _show_state(app, window, SOUND_STATES["idle_sound"])
        if not _stacked(screen):
            # A font with narrower letters keeps the label beside the
            # picker here; stack it so the switch has something to undo.
            task_picker_row.set_stacked(screen.task_selector_panel, True)
        window.resize(window.width() * 3, window.height() * 3)
        _process(app, 12)
        assert not screen.clock.compact_readout
        assert not _stacked(screen)


def _stop_sound_below_the_fold(window) -> int:
    """How far Stop Sound reaches below the viewport after the scroll."""
    scroll = window.timer_screen.controls_scroll
    stop = _in_viewport(window.timer_screen.stop_sound_button, scroll)
    return max(0, stop.bottom() - scroll.viewport().rect().bottom())


def _button_heights_to_stop_sound(window) -> dict[int, int]:
    """The height of each shown button from the top of the controls down
    to Stop Sound, keyed by the button."""
    screen = window.timer_screen
    scroll = screen.controls_scroll
    stop_top = _in_viewport(screen.stop_sound_button, scroll).top()
    buttons = (
        screen.primary_button,
        screen.finish_button,
        screen.cancel_button,
        screen.skip_button,
        screen.stop_sound_button,
    )
    return {
        id(button): button.height()
        for button in buttons
        if button.isVisible() and _in_viewport(button, scroll).top() <= stop_top
    }


def _label_growth(chosen: dict[int, int], other: dict[int, int]) -> int:
    """How much taller the chosen form's buttons above Stop Sound wrap
    their labels than the same buttons beside the other form."""
    return sum(
        max(0, height - other.get(button, height)) for button, height in chosen.items()
    )


def test_minimum_window_at_three_times_the_font_keeps_stop_sound_as_high(app, tmp_path):
    # Low C: both forms scroll here. The compact readout's column was
    # taller than the round dial's below the task picker, so the swap
    # moved Stop Sound further below the fold. Which form serves depends
    # on the font (R55-D01). Where Stop Sound stays below the fold in both
    # forms, the forms are compared with the same labels, so the chosen
    # form's arrangement never puts Stop Sound lower: only its narrower
    # button budget may wrap a label taller.
    with (
        _scaled_font(app, BASE_POINTS * 3),
        _WINDOW_POOL.timer_window(app, "ar-XB", "minimum") as window,
    ):
        compact = _assert_chosen_form_serves(app, window)
        _show_state(app, window, SOUND_STATES["running_sound"])
        assert window.timer_screen.controls_scroll.verticalScrollBar().maximum() > 0
        chosen = _stop_sound_below_the_fold(window)
        chosen_heights = _button_heights_to_stop_sound(window)
        with _forced_form(app, window, not compact):
            _show_state(app, window, SOUND_STATES["running_sound"])
            other = _stop_sound_below_the_fold(window)
            other_heights = _button_heights_to_stop_sound(window)
        assert other > 0, (compact, chosen, other)
        growth = _label_growth(chosen_heights, other_heights)
        assert chosen <= other + growth, (compact, chosen, other, growth)


def test_scroll_brings_stop_sound_as_far_as_the_primary_allows(app, tmp_path):
    # Low C: the scroll kept only the primary action whole. While a sound
    # plays it also brings Stop Sound up, until the primary action reaches
    # the top of the viewport.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _WINDOW_POOL.timer_window(app, "ar-XB", "minimum") as window,
        # The page chooses the form by the font (R55-D01); the scroll
        # beside the round dial is tested with the round dial forced.
        _forced_form(app, window, False),
    ):
        screen = window.timer_screen
        _show_state(app, window, SOUND_STATES["running_sound"])
        scroll = screen.controls_scroll
        assert scroll.verticalScrollBar().maximum() > 0
        viewport = scroll.viewport().rect()
        primary = _in_viewport(screen.primary_button, scroll)
        stop = _in_viewport(screen.stop_sound_button, scroll)
        assert viewport.contains(primary)
        assert viewport.contains(stop) or primary.top() == 0, (primary, stop)


@pytest.mark.parametrize(
    ("sound", "quiet"), [("running_sound", "running"), ("idle_sound", "idle")]
)
def test_scroll_goes_back_to_the_picker_when_stop_sound_hides(
    app, tmp_path, sound, quiet
):
    # Low G: the scroll toward Stop Sound stayed after the sound stopped,
    # and the task picker was left mostly above the viewport.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _WINDOW_POOL.timer_window(app, "ar-XB", "minimum") as window,
        # The page chooses the form by the font (R55-D01); the scroll
        # beside the round dial is tested with the round dial forced.
        _forced_form(app, window, False),
    ):
        screen = window.timer_screen
        scroll = screen.controls_scroll
        _show_state(app, window, SOUND_STATES[sound])
        assert scroll.verticalScrollBar().value() > 0
        _show_state(app, window, QUIET_STATES[quiet])
        viewport = scroll.viewport().rect()
        picker = _in_viewport(screen.task_selector_panel, scroll)
        primary = _in_viewport(screen.primary_button, scroll)
        assert viewport.contains(primary)
        assert viewport.contains(picker) or primary.bottom() == viewport.bottom(), (
            picker,
            primary,
        )


def test_scroll_back_to_the_picker_ends_with_the_relayout(app, tmp_path):
    # Low G: once the column has its new size, a later relayout scrolls
    # only as far as the primary action needs again, so a user scroll
    # toward the secondary row stays.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _WINDOW_POOL.timer_window(app, "ar-XB", "minimum") as window,
        # The page chooses the form by the font (R55-D01); the scroll
        # beside the round dial is tested with the round dial forced.
        _forced_form(app, window, False),
    ):
        screen = window.timer_screen
        bar = screen.controls_scroll.verticalScrollBar()
        _show_state(app, window, SOUND_STATES["idle_sound"])
        _show_state(app, window, QUIET_STATES["idle"])
        # Onboarding can push the secondary row beyond the last scroll
        # position that keeps the primary action whole.
        bar.setValue(min(bar.maximum(), screen.primary_button.y()))
        user_scroll = bar.value()
        assert user_scroll > 0
        screen.controls_scroll.keep_primary_whole()
        assert bar.value() == user_scroll


def test_default_window_at_two_and_a_half_times_the_font_keeps_the_title_whole(
    app, tmp_path
):
    # Note H: both picker forms scroll here. The compact readout still
    # keeps Stop Sound higher than the round dial, and the title gets the
    # width it needs unless that would push Stop Sound further down.
    with (
        _scaled_font(app, BASE_POINTS * 2.5),
        _WINDOW_POOL.timer_window(app, "ar-XB", "default") as window,
    ):
        screen = window.timer_screen
        assert _assert_chosen_form_serves(app, window)
        _show_state(app, window, SOUND_STATES["completed_sound"])
        assert screen.controls_scroll.verticalScrollBar().maximum() > 0
        form = screen.dial_form
        page = screen.left_layout.geometry().size()
        chosen = form._compact_arrangement(page)
        assert chosen.side == screen.dial_side_width_for(True)
        assert chosen.picker.title_whole == (_title_cut(screen.task_combo) <= 0)
        if chosen.picker.title_whole:
            return
        # R55-D01: a font with wider letters cuts the title at every side
        # that keeps Stop Sound as high; no such side shows it whole.
        round_dial = form._round_dial_column(page)
        arrangements = [
            *form._arrangements(page, round_dial),
            *form._title_stacks(page, round_dial),
        ]
        assert not [
            arrangement
            for arrangement in arrangements
            if arrangement.serves_page
            and arrangement.picker.title_whole
            and arrangement.column <= chosen.column
        ]


def test_default_window_at_three_times_the_font_stacks_the_label_for_stop_sound(
    app, tmp_path
):
    # Note H: here the row width would bring the round dial back and move
    # Stop Sound about twice as far below the fold, so the label stacks
    # and the title is cut instead.
    with (
        _scaled_font(app, BASE_POINTS * 3),
        _WINDOW_POOL.timer_window(app, "ar-XB", "default") as window,
    ):
        screen = window.timer_screen
        assert _assert_chosen_form_serves(app, window)
        _show_state(app, window, SOUND_STATES["completed_sound"])
        assert _stacked(screen)


def _arrangement(side: int, column: int, **terms: bool) -> CompactArrangement:
    """A compact page with these measurements; terms left out are False,
    except serves_page."""
    return CompactArrangement(
        side=side,
        room=0,
        column=column,
        picker=PickerFit(
            stacked=terms.get("stacked", False),
            height=0,
            title_whole=terms.get("title_whole", False),
        ),
        controls_in_view=terms.get("in_view", False),
        stop_sound_shows=terms.get("stop", False),
        readout_holds=terms.get("holds", False),
        serves_page=terms.get("serves", True),
    )


ROW = 0
STACKED = 1
# A column taller than any line of text, in pixels.
FAR = 10_000


# size-exception: the case matrix of the side choice, one row per rank
# term and its tie; split, the order of the terms would no longer read
# from top to bottom.
# fmt: off
@pytest.mark.parametrize(
    ("row", "stacked", "expected"),
    [
        # Lows B and C, note H: the title keeps the row width while the
        # controls fit with it, and on every tie.
        ({"in_view": True, "title_whole": True}, {"in_view": True, "title_whole": True}, ROW),
        ({}, {}, ROW),
        # Stop Sound wins when only the stacked label fits the controls.
        ({"stop": True, "title_whole": True}, {"in_view": True}, STACKED),
        ({"title_whole": True, "holds": True}, {"stop": True}, STACKED),
        # R55-D01: where Stop Sound stays cut, a column shorter by more
        # than a line comes before the side and the title.
        ({"column": FAR, "holds": True, "title_whole": True}, {"column": 1}, STACKED),
        ({"column": 1}, {"column": FAR, "holds": True, "title_whole": True}, ROW),
        # Within a line, the whole title comes first, then the shorter
        # column before the readout's height.
        ({"column": 2, "title_whole": True}, {"column": 1, "holds": True}, ROW),
        ({"column": 1, "holds": True}, {"column": 2, "title_whole": True}, STACKED),
        ({"column": 2, "holds": True}, {"column": 1}, STACKED),
        ({"column": 1}, {"column": 2, "holds": True}, ROW),
        # Where Stop Sound shows, the column no longer counts.
        ({"stop": True, "column": FAR, "holds": True}, {"stop": True, "column": 1}, ROW),
        ({"stop": True, "column": 1}, {"stop": True, "column": FAR, "holds": True}, STACKED),
        # R55-D01: a whole title comes before a readout of least height,
        # and the readout's height still picks among equal titles.
        ({"holds": True}, {"title_whole": True}, STACKED),
        ({"title_whole": True}, {"title_whole": True, "holds": True}, STACKED),
        ({}, {"holds": True}, STACKED),
        ({}, {"title_whole": True}, STACKED),
        # A side that does not serve the page never wins.
        ({"in_view": True, "serves": False}, {}, STACKED),
        ({"serves": False}, {"serves": False}, None),
    ],
)
# fmt: on
def test_readout_side_width_choice(app, tmp_path, row, stacked, expected):
    with (
        _scaled_font(app, BASE_POINTS * 2.5),
        _WINDOW_POOL.timer_window(app, "ar-XB", "default") as window,
    ):
        form = window.timer_screen.dial_form
        page = window.timer_screen.left_layout.geometry().size()
        assert tallest_column(*form._round_dial_column(page)) > page.height()
        candidates = [
            _arrangement(side, terms.pop("column", 0), **terms)
            for side, terms in ((ROW, dict(row)), (STACKED, dict(stacked)))
        ]
        with (
            patch.object(TimerDialForm, "_arrangements", lambda *_: candidates),
            patch.object(TimerDialForm, "_title_stacks", lambda *_: []),
        ):
            chosen = form._compact_arrangement(page)
        assert (None if chosen is None else chosen.side) == expected


@pytest.mark.parametrize(
    ("shorter", "longer"), [("9:59", "10:00"), ("59:59", "1:00:00")]
)
def test_new_countdown_digit_reaches_the_layout(app, tmp_path, shorter, longer):
    # Low D: the compact readout is as wide as its countdown, so a digit
    # more or less must reach the layout without a resize.
    with (
        _scaled_font(app, BASE_POINTS * 1.5),
        _WINDOW_POOL.timer_window(app, "en", "default") as window,
    ):
        clock = window.timer_screen.clock
        _show_state(app, window, QUIET_STATES["idle"])
        assert clock.compact_readout
        readout = window.timer_screen.readout_layout
        item = readout.itemAt(readout.indexOf(clock))
        for text in (shorter, longer, shorter):
            clock.set_state(text, "Focus", "Running", 0.5)
            assert item.sizeHint() == clock.sizeHint(), text


def _grow_font(widget: QWidget, factor: float) -> None:
    font = QFont(widget.font())
    font.setPointSizeF(widget.font().pointSizeF() * factor)
    widget.setFont(font)


def test_font_change_alone_refits_the_dial(app, tmp_path):
    # Low D: a larger font with no resize must still bring the compact
    # readout. The children set their own fonts, so growing them first
    # sends the screen no event; only its own font change starts the fit.
    with _timer_window(app, tmp_path, "en", "default") as window:
        screen = window.timer_screen
        _show_state(app, window, SOUND_STATES["running_sound"])
        size = screen.size()
        for child in screen.findChildren(QWidget):
            _grow_font(child, 2.5)
        _process(app, 12)
        assert screen.size() == size
        assert not screen.clock.compact_readout
        _grow_font(screen, 2.5)
        _process(app, 12)
        assert screen.size() == size
        assert screen.clock.compact_readout
