"""R55-D01: the dial form is a function of the page, not of its history.

The verifier saw the form flip back and forth in a 1 px walk of the window
width, and saw one page show a different form depending on the form shown
before it. Each test here measures the choice on the real page and on
pages one pixel apart. No pixel constant is used.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QApplication
from reusable_window import ReusableWindowPool
from test_dsk12_compact_readout import _forced_form, _settle
from test_r52_d05_nav_reflow import _process, _scaled_font
from test_ux_r3_timer_flow import SOUND_STATES, _show_state

from pomodorough.timer_action_labels import primary_labels
from pomodorough.timer_dial_form import TimerDialForm

BASE_POINTS = 9.0
# Font scales around the switch: below 1.5 the round dial fits every
# measured page, and from 2.5 on the compact readout shows at every width.
SWEEP_SCALES = (1.5, 1.75, 2.0)
LOCALES = ("en", "ar-XB")
# The page's own choice; _forced_form replaces it on the class.
PAGE_CHOICE = TimerDialForm._compact_arrangement
_WINDOW_POOL = ReusableWindowPool(authenticated=False)


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@pytest.fixture(scope="module", autouse=True)
def _dispose_window_pool() -> Iterator[None]:
    yield
    _WINDOW_POOL.close_all()


def _boundary_budgets(button, label: str) -> list[int]:
    """Width budgets from one under to one over the label's width with
    the chrome at rest and with the focus ring."""
    text = button._text_width(label)
    rest = button._hint_for(label).width()
    focused = button._hint_for(label, focused=True).width()
    low, high = sorted((rest, focused))
    assert text < low
    return list(range(low - 1, high + 2))


def _label_hints(screen) -> dict[tuple[str, int], QSize]:
    button = screen.primary_button
    return {
        (label, budget): button.hint_for_label(label, budget)
        for label in primary_labels(screen.strings)
        for budget in _boundary_budgets(button, label)
    }


@pytest.mark.parametrize("locale", LOCALES)
def test_label_measurement_does_not_follow_the_focus_history(app, tmp_path, locale):
    # QPushButton caches its size hint in the state it had when measured:
    # at rest, or with the focus ring once a state changed its label while
    # it had focus. The chrome taken from that cache made one page choose
    # the round dial before the sound states and the compact readout after.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _WINDOW_POOL.timer_window(app, locale, "minimum") as window,
    ):
        screen = window.timer_screen
        before = _label_hints(screen)
        for state in SOUND_STATES.values():
            _show_state(app, window, state)
        assert _label_hints(screen) == before


def _choice(form: TimerDialForm, page: QSize):
    """The arrangement the page chooses, called past any forced form."""
    return PAGE_CHOICE(form, page)


@pytest.mark.parametrize("scale", (1.75, 2.0, 2.5))
@pytest.mark.parametrize("size", ("default", "minimum"))
@pytest.mark.parametrize("locale", LOCALES)
def test_one_page_chooses_the_same_form_after_either_form(
    app, tmp_path, locale, size, scale
):
    # D4: the choice for a page is the same whichever form shows on it.
    with (
        _scaled_font(app, BASE_POINTS * scale),
        _WINDOW_POOL.timer_window(app, locale, size) as window,
    ):
        screen = window.timer_screen
        form = screen.dial_form
        page = screen.left_layout.geometry().size()
        choices = []
        for compact in (False, True, False):
            with _forced_form(app, window, compact):
                for state in SOUND_STATES.values():
                    _show_state(app, window, state)
                assert screen.left_layout.geometry().size() == page
                choices.append(_choice(form, page))
        assert choices[0] == choices[1] == choices[2]
        _settle(app, window)
        assert screen.clock.compact_readout == (choices[0] is not None)


@pytest.mark.parametrize("locale", LOCALES)
def test_compact_side_is_measured_on_the_settled_page(app, tmp_path, locale):
    # D3: the switch invalidates the layout, whose geometry stays empty
    # until the next layout pass. The side measured in between must use
    # the page the switch was chosen for.
    with (
        _scaled_font(app, BASE_POINTS * 2),
        _WINDOW_POOL.timer_window(app, locale, "default") as window,
    ):
        screen = window.timer_screen
        form = screen.dial_form
        page = screen.left_layout.geometry().size()
        assert _choice(form, page) is not None
        with _forced_form(app, window, False):
            pass
        measured = []
        arrangements = TimerDialForm._arrangements

        def spy(self, on_page, round_dial):
            measured.append((QSize(on_page), screen.left_layout.geometry().size()))
            return arrangements(self, on_page, round_dial)

        with patch.object(TimerDialForm, "_arrangements", spy):
            form.settle()
            assert screen.clock.compact_readout
            side = screen.dial_side_width_for(True)
        assert [on_page for on_page, _laid_out in measured] == [page] * len(measured)
        assert any(laid_out.isEmpty() for _on_page, laid_out in measured)
        assert side == form.compact_side_width(page)
        _process(app, 12)
        assert screen.left_layout.geometry().size() == page
        assert screen.dial_side_width_for(True) == side


def _forms_over(form, screen, pages: list[QSize]) -> list[bool]:
    """Whether each page shows the compact readout, with the screen as
    wide as it would be around that page."""
    extra = screen.width() - screen.left_layout.geometry().width()
    current_width = 0

    def fake_width() -> int:
        return current_width

    forms = []
    with patch.object(screen, "width", fake_width):
        for page in pages:
            current_width = page.width() + extra
            forms.append(form.compact_readout_suits(page))
    return forms


def _switches(forms: list[bool]) -> int:
    return sum(
        1 for left, right in zip(forms, forms[1:], strict=False) if left != right
    )


def _switch_pages(pages: list[QSize], forms: list[bool]) -> list[QSize]:
    return [
        page
        for page, left, right in zip(pages[1:], forms, forms[1:], strict=False)
        if left != right
    ]


@pytest.mark.parametrize("scale", SWEEP_SCALES)
@pytest.mark.parametrize("locale", LOCALES)
def test_form_switches_at_most_once_across_the_page_width(app, tmp_path, locale, scale):
    # D6: the form flipped back and forth in a 1 px walk of the window
    # width. Every page from the minimum window to twice the default one,
    # 1 px apart, now switches at most once.
    with (
        _scaled_font(app, BASE_POINTS * scale),
        _WINDOW_POOL.timer_window(app, locale, "default") as window,
    ):
        screen = window.timer_screen
        page = screen.left_layout.geometry().size()
        narrowest = page.width() - (window.width() - window.minimumWidth())
        pages = [
            QSize(width, page.height()) for width in range(narrowest, page.width() * 2)
        ]
        forms = _forms_over(screen.dial_form, screen, pages)
        assert _switches(forms) <= 1, _switch_pages(pages, forms)


@pytest.mark.parametrize("scale", SWEEP_SCALES)
@pytest.mark.parametrize("locale", LOCALES)
def test_form_switches_at_most_once_across_the_page_height(
    app, tmp_path, locale, scale
):
    # The same over the page height. A window walk can switch more often:
    # the window's margins grow from one window height on, so the page
    # gets shorter as the window gets taller. The form follows the page.
    with (
        _scaled_font(app, BASE_POINTS * scale),
        _WINDOW_POOL.timer_window(app, locale, "default") as window,
    ):
        screen = window.timer_screen
        page = screen.left_layout.geometry().size()
        lowest = page.height() - (window.height() - window.minimumHeight())
        pages = [
            QSize(page.width(), height) for height in range(lowest, page.height() * 2)
        ]
        forms = _forms_over(screen.dial_form, screen, pages)
        assert _switches(forms) <= 1, _switch_pages(pages, forms)


def _real_walk(app, window, widths: list[int]) -> list[tuple[bool, bool]]:
    """The form shown and the form chosen for the laid-out page at each
    window width, in walk order."""
    screen = window.timer_screen
    rows = []
    for width in widths:
        window.resize(width, window.height())
        _process(app, 12)
        page = screen.left_layout.geometry().size()
        rows.append(
            (screen.clock.compact_readout, screen.dial_form.compact_readout_suits(page))
        )
    return rows


@pytest.mark.parametrize("locale", LOCALES)
def test_real_resize_across_the_switch_flips_once_each_way(app, tmp_path, locale):
    # D6 on real resizes: a few pixels either side of the switch, walked
    # both ways, the shown form is the page's choice and flips at most
    # once. A font whose page never switches in the swept widths walks
    # around the default width instead.
    with (
        _scaled_font(app, BASE_POINTS * 1.75),
        _WINDOW_POOL.timer_window(app, locale, "default") as window,
    ):
        screen = window.timer_screen
        page = screen.left_layout.geometry().size()
        extra = window.width() - page.width()
        pages = [
            QSize(width, page.height())
            for width in range(page.width(), page.width() * 2)
        ]
        forms = _forms_over(screen.dial_form, screen, pages)
        assert _switches(forms) <= 1
        switch = window.width()
        if _switches(forms):
            switch = pages[forms.index(not forms[0])].width() + extra
        reach = screen.fontMetrics().height()
        widths = list(range(switch - reach, switch + reach))
        for walk in (widths, widths[::-1]):
            rows = _real_walk(app, window, walk)
            shown = [compact for compact, _chosen in rows]
            assert shown == [chosen for _shown, chosen in rows], walk[0]
            assert _switches(shown) <= 1, walk[0]
