"""Regression tests for R56-D06: localized TaskFocusButton accessibleName.

TaskFocusButton previously concatenated ``f"{strings.text('task.focus')}, {title}"``
with a hardcoded ASCII comma and fixed LTR ordering. In ``ar-XB``, that produced
``'⟦‼ Føcüs tåsk ‼⟧, Write report'`` instead of formatting a single localized
catalog template like ``task.delete_accessible``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from importlib.resources import files

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from pomodorough.localization import Strings, _pseudolocalize
from pomodorough.tasks_screen import FOCUS_COLUMN, TaskFocusButton, TasksScreen


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def test_task_focus_accessible_present_and_pseudolocalized_in_catalogs() -> None:
    resources = files("pomodorough.resources")
    english = json.loads(
        resources.joinpath("strings.en.json").read_text(encoding="utf-8")
    )
    pseudo = json.loads(
        resources.joinpath("strings.ar-XB.json").read_text(encoding="utf-8")
    )

    assert "task.focus_accessible" in english
    assert "task.focus_accessible" in pseudo
    assert pseudo["task.focus_accessible"] == _pseudolocalize(
        english["task.focus_accessible"]
    )


@pytest.mark.parametrize(
    ("locale", "expected"),
    [
        ("en", "Focus task, Write report"),
        ("ar-XB", "⟦‼ Føcüs tåsk, Write report ‼⟧"),
    ],
)
def test_task_focus_button_uses_localized_catalog_template(
    app: QApplication, locale: str, expected: str
) -> None:
    strings = Strings(locale)
    screen = TasksScreen(strings)
    try:
        tasks = [{"id": "task-1", "title": "Write report"}]
        screen.render(tasks, [], mutations_enabled=True, selected_task_id="task-1")
        button = screen.task_table.cellWidget(0, FOCUS_COLUMN)
        assert isinstance(button, TaskFocusButton)
        assert button.accessibleName() == expected
        assert button.accessibleName() == strings.text(
            "task.focus_accessible", title="Write report"
        )
        if locale == "ar-XB":
            assert button.accessibleName() != (
                f"{strings.text('task.focus')}, Write report"
            )
            assert button.accessibleName().startswith("⟦‼ ")
            assert button.accessibleName().endswith(" ‼⟧")
    finally:
        screen.close()
        screen.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_task_focus_button_updates_localized_accessible_name_on_rename(
    app: QApplication, locale: str
) -> None:
    strings = Strings(locale)
    screen = TasksScreen(strings)
    try:
        screen.render(
            [{"id": "task-1", "title": "Draft notes"}],
            [],
            mutations_enabled=True,
            selected_task_id="task-1",
        )
        button = screen.task_table.cellWidget(0, FOCUS_COLUMN)
        assert isinstance(button, TaskFocusButton)

        screen.render(
            [{"id": "task-1", "title": "Ship release"}],
            [],
            mutations_enabled=True,
            selected_task_id="task-1",
        )
        assert screen.task_table.cellWidget(0, FOCUS_COLUMN) is button
        assert button.accessibleName() == strings.text(
            "task.focus_accessible", title="Ship release"
        )
    finally:
        screen.close()
        screen.deleteLater()
        app.processEvents()


def test_task_focus_button_honors_reordered_template_without_hardcoded_comma(
    app: QApplication,
) -> None:
    strings = Strings("ar-XB")
    strings.messages["task.focus_accessible"] = "{title} — مهمة التركيز"
    screen = TasksScreen(strings)
    try:
        screen.render(
            [{"id": "task-1", "title": "Write report"}],
            [],
            mutations_enabled=True,
        )
        button = screen.task_table.cellWidget(0, FOCUS_COLUMN)
        assert isinstance(button, TaskFocusButton)
        assert button.accessibleName() == "Write report — مهمة التركيز"
        assert ", " not in button.accessibleName()
    finally:
        screen.close()
        screen.deleteLater()
        app.processEvents()
