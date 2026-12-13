"""R55-D04: Settings never squeeze the Timer controls below their labels.

At three times the base font on an 800 px screen the Settings-open page was
wider than the screen. The window stopped at the screen width, and the
controls column took the whole loss: the primary button got 78 px where its
longest word needed 137 px. The Settings scroll area also reserved the
style's scroll bar extent, not the width of its own bar, so it scrolled
sideways by the difference.

Settings now go under the timer when the page cannot hold both at their
least widths, and the compact readout only shows where its controls keep
their labels whole. Every expectation is measured from the widgets.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QApplication
from reusable_window import ReusableWindowPool
from test_r2_c_m3_timer_width import (
    _assert_label_room,
    _assert_whole,
    _rect_in,
)
from test_r52_d05_nav_reflow import _process, _scaled_font

from pomodorough.timer_action_labels import primary_labels, skip_labels
from pomodorough.ui import MainWindow

SCALES = (1, 2, 3)
# The audit's 800 px screen, and a common laptop width.
SCREEN_WIDTHS = (800, 1280)
WINDOW_HEIGHT = 760
_WINDOW_POOL = ReusableWindowPool(authenticated=False)


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(scope="module", autouse=True)
def _dispose_window_pool():
    yield
    _WINDOW_POOL.close_all()


@contextmanager
def _settings_open(app, _tmp_path, locale, scale, screen_width):
    base = QApplication.font().pointSizeF()
    screen = QSize(screen_width, WINDOW_HEIGHT + base * 6)
    with (
        patch.object(MainWindow, "_available_screen_size", return_value=screen),
        _scaled_font(app, base * scale),
        _WINDOW_POOL.timer_window(app, locale, "default") as window,
    ):
        window.resize(screen_width, WINDOW_HEIGHT)
        _process(app, 6)
        window.settings_button.setChecked(True)
        _process(app, 6)
        yield window


def _shown_actions(window):
    screen = window.timer_screen
    buttons = (
        screen.primary_button,
        screen.finish_button,
        screen.cancel_button,
        screen.skip_button,
        screen.stop_sound_button,
    )
    return [button for button in buttons if button.isVisible()]


@pytest.mark.parametrize("screen_width", SCREEN_WIDTHS)
@pytest.mark.parametrize("scale", SCALES)
@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_settings_keep_every_timer_label_whole(app, tmp_path, locale, scale, screen_width):
    with _settings_open(app, tmp_path, locale, scale, screen_width) as window:
        assert window.width() <= screen_width
        _assert_labels_whole(window)
        for button in _shown_actions(window):
            _assert_whole(button, window)
        _assert_whole(window.timer_screen.clock, window)
        page = window.timer_screen
        assert page.minimumSizeHint().width() <= window.page_stack.width()


@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_compact_readout_keeps_every_timer_label_whole(app, tmp_path, locale):
    # Shortening the window with Settings open on a narrow screen takes the
    # compact readout. At twice the base font in the pseudo-locale its
    # controls column was narrower than the widest word of the primary
    # label. The short height is a share of the starting height; the
    # controls may scroll there, but no label may be cut.
    with _settings_open(app, tmp_path, locale, 2, 640) as window:
        window.resize(window.width(), WINDOW_HEIGHT * 11 // 20)
        _process(app, 12)
        _assert_labels_whole(window)


@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_a_label_wrapped_in_its_budget_paints_whole_in_that_budget(app, tmp_path, locale):
    # The compact readout asks whether every label, wrapped in the budget,
    # paints whole in the controls column. The size hints mix the resting
    # and the focused chrome and can ask a pixel or two more than the
    # budget; checked against them, the form flipped for single page widths
    # (R55-D01 D6). Every budget from the widest word up must be enough.
    with _settings_open(app, tmp_path, locale, 2, 800) as window:
        screen = window.timer_screen
        labelled = [
            *((screen.primary_button, label) for label in primary_labels(screen.strings)),
            *((screen.skip_button, label) for label in skip_labels(screen.strings)),
        ]
        for button, label in labelled:
            least = button.width_for_label(label, 0)
            one_line = button.hint_for_label(label, None).width()
            for budget in range(least, one_line + 1):
                width = button.width_for_label(label, budget)
                assert width <= budget, (label, budget, width)
            # A label on one line still needs the wider of the two chromes:
            # the focus ring must not cut it either.
            assert button.width_for_label(label, one_line) == one_line, label


def _assert_labels_whole(window):
    for button in _shown_actions(window):
        # The widest word of the label is the least a button can take.
        least = button.hint_for_label(button.text(), 0).width()
        assert button.width() >= least, (button.text(), button.width(), least)
        _assert_label_room(button)


@pytest.mark.parametrize("screen_width", SCREEN_WIDTHS)
@pytest.mark.parametrize("scale", SCALES)
@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_settings_panel_never_scrolls_sideways(app, tmp_path, locale, scale, screen_width):
    with _settings_open(app, tmp_path, locale, scale, screen_width) as window:
        settings = window.timer_screen.settings_scroll
        assert settings.isVisible()
        assert settings.horizontalScrollBar().maximum() == 0
        panel = window.timer_screen.right_panel
        assert settings.viewport().width() >= panel.minimumWidth()
        assert window.rect().contains(_rect_in(settings, window))


@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_settings_stay_beside_the_timer_while_the_page_holds_both(app, tmp_path, locale):
    # On a normal screen at the base font nothing changes: the timer and
    # Settings sit side by side, in reading order.
    with _settings_open(app, tmp_path, locale, 1, 1280) as window:
        page = window.timer_screen
        settings = page.settings_scroll.geometry()
        timer = page.left_layout.geometry()
        assert settings.top() < timer.bottom() and timer.top() < settings.bottom()
        settings_first = settings.center().x() < timer.center().x()
        assert settings_first == (locale == "ar-XB")


@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_settings_go_under_the_timer_when_the_screen_cannot_hold_both(app, tmp_path, locale):
    with _settings_open(app, tmp_path, locale, 3, 800) as window:
        page = window.timer_screen
        settings = page.settings_scroll.geometry()
        timer = page.left_layout.geometry()
        assert settings.top() >= timer.bottom()
        # The timer then gets the whole page width, and Settings start at
        # the leading edge of the page in both directions.
        content = page.contentsRect()
        assert timer.width() == content.width()
        if locale == "ar-XB":
            assert settings.x() + settings.width() == content.x() + content.width()
        else:
            assert settings.x() == content.x()


@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_closing_settings_gives_the_timer_back_its_side_by_side_form(app, tmp_path, locale):
    with _settings_open(app, tmp_path, locale, 3, 800) as window:
        window.settings_button.setChecked(False)
        _process(app, 12)
        page = window.timer_screen
        assert not page.settings_scroll.isVisible()
        assert page.left_layout.geometry().width() == page.contentsRect().width()
        for button in _shown_actions(window):
            _assert_label_room(button)
            _assert_whole(button, window)
