"""R55-D09: the account label wraps before the destinations collapse.

With wide Linux fonts (DejaVu, Liberation) the one-row navigation at
ar-XB 18 pt in a 1200x800 window was a few pixels short, so it collapsed
into the menu beside a one-line account label. The account label now
wraps between words (DSK-14) when that frees the missing width, and the
row stays. When wrapping cannot free enough width, the menu still takes
over and the label returns to one line.

Every width here comes from the window's own measurements, so the cases
hold for any host font.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QApplication, QPushButton

from test_r52_d05_nav_reflow import (
    _assert_nav_intact,
    _main_window,
    _process,
    _scaled_font,
)


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def _header_budget(window) -> tuple[int, int]:
    """Row need and the header width spent outside the navigation."""
    need_row, _need_menu = window.navigation.measured_nav_needs()
    return need_row, window._header_chrome_width()


def _one_line_hint(account) -> QSize:
    # The plain push button hint is the label on one line, whatever budget
    # the wrapping button has.
    return QPushButton.sizeHint(account)


def _show_long_account_label(app: QApplication, window) -> None:
    # A label of several words that is wider than the style sheet floor,
    # so a wrapped label is narrower than the one-line label on any font.
    window.account_button.setText(window.strings.text("account.sign_in_sync"))
    window.resize(window.width() + 1, window.height())
    _process(app, 12)


def _resize_width(app: QApplication, window, width: int) -> None:
    window.resize(width, window.height())
    _process(app, 12)


def _assert_account_beside_navigation(window) -> None:
    account = window.account_button
    assert account.width() >= account.sizeHint().width()
    scroll = window._nav_scroll.geometry()
    assert not scroll.intersects(account.geometry())


def test_row_a_few_pixels_short_wraps_the_account_label(app, tmp_path: Path) -> None:
    with _scaled_font(app, 18.0):
        with _main_window(app, tmp_path, "en", 1200, 800) as window:
            _show_long_account_label(app, window)
            account = window.account_button
            one_line = _one_line_hint(account)
            need_row, chrome = _header_budget(window)
            _resize_width(app, window, need_row + chrome - 1)
            assert window._header_chrome_width() == chrome
            assert window.navigation._nav_mode == "row"
            # The label wraps, and the button stays tall enough for its lines.
            assert account.sizeHint().width() < one_line.width()
            assert account.width() < one_line.width()
            assert account.height() >= account.sizeHint().height()
            _assert_account_beside_navigation(window)
            _assert_nav_intact(window)
            assert not window._nav_reflow_timer.isActive()
            _resize_width(app, window, 1200)
            assert window.navigation._nav_mode == "row"
            assert account.width() == one_line.width()


def test_narrowest_wrap_is_the_limit_of_the_row(app, tmp_path: Path) -> None:
    with _scaled_font(app, 18.0):
        with _main_window(app, tmp_path, "en", 1200, 800) as window:
            _show_long_account_label(app, window)
            account = window.account_button
            one_line = _one_line_hint(account).width()
            # One word per line is the narrowest the label can get.
            narrowest = account.hint_for_label(account.text(), 1).width()
            need_row, chrome = _header_budget(window)
            _resize_width(app, window, need_row + chrome - (one_line - narrowest))
            assert window.navigation._nav_mode == "row"
            assert account.width() <= narrowest
            _assert_account_beside_navigation(window)
            _assert_nav_intact(window)
            _resize_width(app, window, need_row + chrome - (one_line - narrowest + 1))
            assert window._header_chrome_width() == chrome
            assert window.navigation._nav_mode == "menu"
            assert account.width() == one_line
            _assert_account_beside_navigation(window)
            _assert_nav_intact(window)
