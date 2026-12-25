"""Every window and popup that can open at night stays readable (DESIGN 5)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QColor, QImage, QPalette
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QLabel,
    QMenu,
    QMessageBox,
    QToolTip,
    QWidget,
)

from pomodorough.railway_palette import contrast_ratio
from pomodorough.ui import MainWindow
from test_real_breaks import _end_break, _land_night, _start, _task, _window

MINIMUM = 4.5


@pytest.fixture
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def _painted_background(image: QImage, rect: QRect) -> QColor:
    """The colour most of the rectangle is painted with: what the text sits on."""
    rect = rect.intersected(image.rect())
    counts: Counter[int] = Counter()
    for y in range(rect.top(), rect.bottom() + 1, 2):
        for x in range(rect.left(), rect.right() + 1, 2):
            counts[image.pixel(x, y)] += 1
    return QColor.fromRgb(counts.most_common(1)[0][0])


def _shown_text(widget: QWidget) -> str:
    if isinstance(widget, (QLabel, QAbstractButton)):
        return widget.text()
    return ""


def _unreadable_text(top: QWidget) -> list[tuple[str, float]]:
    """Each shown label or button whose text colour misses 4.5:1 on its painted ground."""
    top.ensurePolished()
    image = top.grab().toImage()
    failures = []
    for widget in [top, *top.findChildren(QWidget)]:
        text = _shown_text(widget)
        if not text or not widget.isVisibleTo(top) or widget.width() < 2:
            continue
        widget.ensurePolished()
        rect = QRect(widget.mapTo(top, QPoint(0, 0)), widget.size())
        ink = widget.palette().color(widget.foregroundRole())
        ratio = contrast_ratio(ink, _painted_background(image, rect))
        if ratio < MINIMUM:
            failures.append((text, round(ratio, 2)))
    return failures


def _unreadable_menu(menu: QMenu) -> list[tuple[str, float]]:
    menu.ensurePolished()
    image = menu.grab().toImage()
    ink = menu.palette().color(QPalette.ColorRole.WindowText)
    failures = []
    for action in menu.actions():
        ratio = contrast_ratio(ink, _painted_background(image, menu.actionGeometry(action)))
        if ratio < MINIMUM:
            failures.append((action.text(), round(ratio, 2)))
    return failures


def _unreadable_list(view: QWidget) -> list[tuple[str, float]]:
    view.ensurePolished()
    viewport = view.viewport()  # type: ignore[attr-defined]
    image = viewport.grab().toImage()
    ink = view.palette().color(QPalette.ColorRole.Text)
    ratio = contrast_ratio(ink, _painted_background(image, viewport.rect()))
    return [] if ratio >= MINIMUM else [("task list", round(ratio, 2))]


def _idle(window: MainWindow) -> None:
    del window


def _break_running(window: MainWindow) -> None:
    _start(window, "short_break", None, 10_000)
    _land_night(window)


def _back_to_it(window: MainWindow) -> None:
    window.store.set_selected_task_id(_task(window, "Write the report"))
    window._load_state()
    _end_break(window)
    _land_night(window)
    assert not window.today_screen.back_to_it.isHidden()


def _answered(window: MainWindow) -> None:
    _back_to_it(window)
    window.today_screen.back_to_it.continue_button.click()
    _land_night(window)
    assert window._night_key() is None


STATES: dict[str, Callable[[MainWindow], None]] = {
    "idle day": _idle,
    "break running": _break_running,
    "back to it": _back_to_it,
    "answered, day again": _answered,
}


def _message_box(window: MainWindow) -> QWidget:
    box = QMessageBox(window)
    box.setText("Delete this task?")
    box.setInformativeText("It leaves every device.")
    box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
    return box


DIALOGS: dict[str, Callable[[MainWindow], QWidget]] = {
    "device settings": lambda window: window.desktop_settings,
    "floating timer": lambda window: window._mini,
    "typed start dialog": lambda window: window.typed_start_dialog,
    "message box": _message_box,
}


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("dialog", DIALOGS)
def test_dialogs_keep_four_and_a_half_to_one(
    app: QApplication, tmp_path, state: str, dialog: str
) -> None:
    del app
    with _window(tmp_path) as window:
        STATES[state](window)
        top = DIALOGS[dialog](window)
        top.show()
        try:
            assert _unreadable_text(top) == []
        finally:
            top.hide()


@pytest.mark.parametrize("state", STATES)
def test_menus_keep_four_and_a_half_to_one(app: QApplication, tmp_path, state: str) -> None:
    del app
    with _window(tmp_path) as window:
        STATES[state](window)
        # The tray menu is a QMenu of the window; the task menu is one of a page.
        window_menu = QMenu(window)
        window_menu.addAction("Show Pomodorough")
        page_menu = QMenu(window.today_screen)
        page_menu.addAction("Rename")
        for menu in (window.navigation.destination_menu, window_menu, page_menu):
            menu.popup(QPoint(0, 0))
            try:
                assert _unreadable_menu(menu) == [], menu
            finally:
                menu.hide()


@pytest.mark.parametrize("state", STATES)
def test_typed_start_matches_keep_four_and_a_half_to_one(
    app: QApplication, tmp_path, state: str
) -> None:
    del app
    with _window(tmp_path) as window:
        _task(window, "Read the notes")
        _task(window, "Read the mail")
        STATES[state](window)
        dialog = window.typed_start_dialog
        dialog.field.set_text("Read")
        dialog.show()
        try:
            assert _unreadable_list(dialog.field.matches_list) == []
        finally:
            dialog.hide()


@pytest.mark.parametrize("state", STATES)
def test_tooltips_keep_four_and_a_half_to_one(app: QApplication, tmp_path, state: str) -> None:
    del app
    with _window(tmp_path) as window:
        STATES[state](window)
        window.show()
        button = window.today_screen.primary_button
        QToolTip.showText(button.mapToGlobal(QPoint(0, 0)), "Start focus", button)
        tips = [w for w in QApplication.topLevelWidgets()
                if w.inherits("QTipLabel") and w.isVisible()]
        try:
            assert tips
            assert _unreadable_text(tips[0]) == []
        finally:
            QToolTip.hideText()
