"""Keep timer controls accessible when a session starts locally or on another device."""

from dataclasses import replace
from unittest.mock import patch

import pytest
from PySide6.QtWidgets import QApplication
from reusable_window import ReusableWindowPool


@pytest.fixture
def timer_window():
    app = QApplication.instance() or QApplication([])
    pool = ReusableWindowPool(authenticated=False)
    try:
        with pool.timer_window(app, "en", "default") as window:
            window.settings_button.setChecked(True)
            yield window
    finally:
        pool.close_all()


def test_settings_auto_hide_once_and_restore_after_pause(timer_window):
    window = timer_window
    running = replace(window._render_timer_state(), status="running")
    paused = replace(running, status="paused")
    with patch.object(window, "_focused_widget_is_text_input", return_value=False):
        window._sync_timer_settings(running)
        assert not window.settings_button.isChecked()
        window._sync_timer_settings(paused)
        assert window.settings_button.isChecked()
        window._sync_timer_settings(running)
        window.settings_button.click()
        window._sync_timer_settings(running)
        assert window.settings_button.isChecked()
        window.settings_button.click()
        window._sync_timer_settings(paused)
        assert not window.settings_button.isChecked()


def test_remote_start_keeps_settings_visible_during_an_edit(timer_window):
    window = timer_window
    running = replace(window._render_timer_state(), status="running")
    with patch.object(window, "_focused_widget_is_text_input", return_value=True):
        window._sync_timer_settings(running)
    assert window.settings_button.isChecked()
