"""R55-D02: the Settings scroll area is not a Tab stop.

With Settings open, Tab from SKIP must move to a named control. The scroll
area that wraps the Settings panel shows nothing when focused and has no
accessible name, so it must stay out of the focus chain like every other
scroll area in the app (DSK-04).
"""

from __future__ import annotations

import os
from collections.abc import Iterator

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from test_r2_c_m3_timer_width import _process, _timer_window


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def _open_settings(app: QApplication, window) -> None:
    window.settings_button.setChecked(True)
    _process(app, 12)
    assert window.settings_scroll.isVisible()


def _tab_from(app: QApplication, start) -> object:
    start.setFocus(Qt.FocusReason.TabFocusReason)
    _process(app)
    assert start.hasFocus()
    QTest.keyClick(start, Qt.Key.Key_Tab)
    _process(app)
    return QApplication.focusWidget()


@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_tab_from_skip_skips_the_settings_scroll_area(app, tmp_path, locale):
    with _timer_window(app, tmp_path, locale, "default") as window:
        window.activateWindow()
        _open_settings(app, window)
        skip = window.timer_screen.skip_button
        assert skip.isVisible() and skip.isEnabled()
        landed = _tab_from(app, skip)
        assert landed is not None
        assert landed is not window.settings_scroll
        assert landed.accessibleName() or getattr(landed, "text", lambda: "")()


def test_no_tab_stop_in_the_whole_chain_is_the_settings_scroll_area(app, tmp_path):
    with _timer_window(app, tmp_path, "en", "default") as window:
        window.activateWindow()
        _open_settings(app, window)
        start = window.timer_screen.skip_button
        start.setFocus(Qt.FocusReason.TabFocusReason)
        _process(app)
        seen = []
        for _ in range(200):
            current = QApplication.focusWidget()
            assert current is not window.settings_scroll
            if current in seen:
                break
            seen.append(current)
            QTest.keyClick(current, Qt.Key.Key_Tab)
            _process(app)
        assert len(seen) > 1
        assert window.settings_scroll.focusPolicy() == Qt.FocusPolicy.NoFocus
