"""The history choice names running timers and says which one a merge keeps."""

from __future__ import annotations

import os
from collections.abc import Iterator
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox
from window_test_helpers import _timer_window

FOCUS = {"phase": "focus", "status": "running"}
PAUSED_BREAK = {"phase": "short_break", "status": "paused"}


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def _details(window, ask) -> str:
    seen: list[str] = []

    def fake_exec(dialog: QMessageBox) -> int:
        seen.append(dialog.informativeText())
        return 0

    with patch.object(QMessageBox, "exec", fake_exec):
        ask()
    return seen[0]


def _account(window, timer: dict | None) -> None:
    window._resolution_preview = {
        "canonicalTimer": timer,
        "durationsMs": window.settings["durationsMs"],
        "tasks": [],
        "history": [],
    }


@pytest.mark.parametrize("locale", ["en", "ar-XB"])
def test_the_choice_names_each_running_timer(app, tmp_path, locale) -> None:
    with _timer_window(app, tmp_path, locale, "default") as window:
        window._primary_action()
        _account(window, PAUSED_BREAK)
        text = window.strings.text
        details = _details(window, window._prompt_history_resolution)
        for phase, status in (("focus", "running"), ("short_break", "paused")):
            assert text(
                "resolution.preview_timer",
                phase=text(f"phase.{phase}"),
                status=text(f"status.{status}"),
            ) in details


@pytest.mark.parametrize(
    ("strategy", "local", "account", "named"),
    [
        ("merge", True, FOCUS, True),
        ("merge", True, None, False),
        ("merge", False, FOCUS, False),
        ("merge", True, {"phase": "focus", "status": "completed"}, False),
        ("keep_remote", True, FOCUS, False),
    ],
)
def test_a_merge_of_two_running_timers_says_which_one_ends(
    app, tmp_path, strategy, local, account, named
) -> None:
    with _timer_window(app, tmp_path, "en", "default") as window:
        if local:
            window._primary_action()
        _account(window, account)
        details = _details(
            window, lambda: window._confirm_history_resolution(strategy)
        )
        note = window.strings.text("resolution.confirm_both_timers")
        assert (note in details) is named
