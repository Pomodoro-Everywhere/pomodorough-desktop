"""UX round 3: scroll-area focus hygiene and Network page reflow at large fonts."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLabel, QScrollArea, QWidget

from window_test_helpers import _process, _scaled_font, _tasks_window

LOCALES = pytest.mark.parametrize("locale", ["en", "ar-XB"])


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _clipped_labels(root: QWidget) -> list[str]:
    clipped = []
    for label in root.findChildren(QLabel):
        if not label.isVisible() or not label.text():
            continue
        needed = (
            label.heightForWidth(label.width())
            if label.wordWrap()
            else label.sizeHint().height()
        )
        if label.height() < needed:
            clipped.append(f"{label.text()!r} {label.height()} < {needed}")
    return clipped


@LOCALES
def test_page_scroll_areas_are_not_tab_stops(app, tmp_path, locale):
    with _tasks_window(app, tmp_path, locale, 800, 600) as window:
        for index in range(window.page_stack.count()):
            window._display_screen(index)
            _process(app)
            stops = [
                widget.objectName() or type(widget).__name__
                for widget in window.findChildren(QScrollArea)
                if widget.isVisible() and widget.focusPolicy() & Qt.FocusPolicy.TabFocus
            ]
            assert stops == [], (index, stops)


@LOCALES
def test_network_page_never_scrolls_sideways_at_twice_the_font(app, tmp_path, locale):
    with (
        _scaled_font(app, QApplication.font().pointSizeF() * 2),
        _tasks_window(app, tmp_path, locale, 600, 340) as window,
    ):
        window._show_screen(3)
        _process(app, 30)
        page = window.network_screen
        assert page._scroll is None
        assert window.settings_screen.horizontalScrollBar().maximum() == 0
        assert _clipped_labels(page._content) == []


def _account_buttons_side_by_side(page) -> bool:
    privacy = page.privacy_policy_button.geometry()
    delete = page.delete_account_button.geometry()
    return privacy.top() == delete.top()


def test_network_rows_return_to_one_line_when_room_comes_back(app, tmp_path):
    with _tasks_window(app, tmp_path, "en", 600, 340) as window:
        window._show_screen(3)
        page = window.network_screen
        with _scaled_font(app, QApplication.font().pointSizeF() * 2.5):
            _process(app, 30)
            assert not _account_buttons_side_by_side(page)
            assert window.settings_screen.horizontalScrollBar().maximum() == 0
        _process(app, 30)
        window.resize(1200, 800)
        _process(app, 30)
        assert _account_buttons_side_by_side(page)
        combo = page.replication_mode_combo.geometry()
        route = page.replication_mode_combo.parentWidget().findChildren(QLabel)
        assert any(
            label.text() == page.strings.text("network.route")
            and label.geometry().center().y() in range(combo.top(), combo.bottom())
            for label in route
        )


def _room_actions_side_by_side(page) -> bool:
    refresh = page.refresh_invite_button.geometry()
    sync = page.sync_iroh_button.geometry()
    return refresh.top() == sync.top()


def test_network_room_actions_stack_when_the_panel_cannot_hold_them(app, tmp_path):
    with _tasks_window(app, tmp_path, "ar-XB", 600, 340) as window:
        window._show_screen(3)
        page = window.network_screen
        page.render(
            replication_mode="iroh",
            iroh_status="READY FOR PEERS",
            iroh_details={"peerCount": 1, "operationCount": 2},
            invite="pomodorough1.example",
            room={"roomId": "room-12345678", "roomName": "Room", "peerCount": 1},
            available=True,
            unavailable_reason="",
            cloud_authenticated=True,
            cloud_deleting_account=False,
        )
        with _scaled_font(app, QApplication.font().pointSizeF() * 2.5):
            _process(app, 30)
            assert not _room_actions_side_by_side(page)
            assert window.settings_screen.horizontalScrollBar().maximum() == 0
            assert _clipped_labels(page._content) == []
        _process(app, 30)
        assert _room_actions_side_by_side(page)


def test_network_route_name_wider_than_the_page_does_not_scroll_it_sideways(
    app, tmp_path
):
    with _tasks_window(app, tmp_path, "ar-XB", 600, 340) as window:
        window._show_screen(3)
        page = window.network_screen
        combo = page.replication_mode_combo
        base = QApplication.font().pointSizeF()
        for scale in (2.1, 2.5, 3.0):
            with _scaled_font(app, base * scale):
                _process(app, 30)
                margins = page._content.layout().contentsMargins()
                room = page._content.width() - margins.left() - margins.right()
                if combo.minimumSizeHint().width() <= room:
                    continue
                assert page._mode_row.minimumSize().width() <= room
                return
        pytest.skip("the host font keeps the route name inside the page")
