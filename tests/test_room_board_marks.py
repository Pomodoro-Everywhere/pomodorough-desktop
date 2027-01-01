"""A room's saved board marks reach its event log without changing the shown board."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from test_real_breaks import _window, app

from pomodorough.today_window import TodayWindowMixin
from pomodorough.ui import MainWindow

__all__ = ["app"]

ROOM, OTHER_ROOM = "room-one", "room-two"


def _mark(window: MainWindow, room_id: str | None) -> str:
    task_id = str(uuid4())
    window._use_board_workspace(room_id, None)
    window.completions.record_v2_toggle(task_id, True)
    return task_id


def _marked(window: MainWindow, room_id: str) -> list[str]:
    return [row["taskId"] for row in window._room_completions(room_id)]


def test_marks_belong_to_the_asked_room_and_the_board_stays(app, tmp_path: Path) -> None:
    with _window(tmp_path) as window:
        first, second = _mark(window, ROOM), _mark(window, OTHER_ROOM)
        for shown in (None, ROOM, OTHER_ROOM):
            window._use_board_workspace(shown, None)
            group = window._board_prefs.group()

            assert _marked(window, ROOM) == [first]
            assert _marked(window, OTHER_ROOM) == [second]
            assert _marked(window, "never-opened") == []
            assert window._board_prefs.group() == group


def test_damaged_marks_give_an_empty_list(app, tmp_path: Path) -> None:
    with _window(tmp_path) as window:
        _mark(window, ROOM)
        window._board_prefs.setValue("taskCompletions", "{")

        assert _marked(window, ROOM) == []
        assert window._board_prefs.value("taskCompletions") == "{"


def test_window_without_a_journal_has_no_marks() -> None:
    assert TodayWindowMixin._room_completions(SimpleNamespace(), ROOM) == []
