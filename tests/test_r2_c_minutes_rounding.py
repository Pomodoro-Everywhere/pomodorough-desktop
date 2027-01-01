"""UX round 2 batch C follow-up F1: one minutes rule for rows and task totals.

Elapsed minutes round half up, and any run above 0 shows at least 1 minute,
so a 29 s run reads "Finished early · 1 min". A row with elapsedMs 0 shows
"0 min". The Arrivals rows, the CLI and terminal history, and the Tasks
screen time column and totals all use the same rule.
"""

from __future__ import annotations

import argparse
import io
from collections.abc import Iterator
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from pomodorough.arrival_minutes_wording import arrival_minutes
from pomodorough.cli import _print_history
from pomodorough.core import counted_run_ms, shown_run_minutes
from pomodorough.localization import Strings
from pomodorough.tui import _history_lines
from test_r2_c_history_elapsed import _row

# (elapsedMs, shown minutes). 29 s and 30 s are the lead's cases; 7 min 30 s
# is where the old task total floored to 7.
ROUNDING = [
    (0, 0),
    (1, 1),
    (29_000, 1),
    (29_999, 1),
    (30_000, 1),
    (89_999, 1),
    (90_000, 2),
    (449_999, 7),
    (450_000, 8),
]


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@pytest.mark.parametrize(("elapsed_ms", "minutes"), ROUNDING)
def test_arrival_minutes_round_half_up_with_a_one_minute_floor(elapsed_ms, minutes):
    shown = arrival_minutes(_row(elapsedMs=elapsed_ms))
    assert (shown.status_key, shown.minutes) == ("arrivals.status.finished_early", minutes)


@pytest.mark.parametrize(("elapsed_ms", "minutes"), [(29_000, 1), (30_000, 1), (0, 0)])
def test_a_short_early_finish_row_never_reads_as_zero(elapsed_ms, minutes):
    shown = arrival_minutes(_row(elapsedMs=elapsed_ms))
    assert (shown.status_key, shown.minutes) == ("arrivals.status.finished_early", minutes)
    assert shown_run_minutes(counted_run_ms(_row(elapsedMs=elapsed_ms))) == minutes


def test_cli_and_terminal_rows_use_the_same_rule():
    class Timer:
        def retained_history(self, _limit: int) -> list[dict[str, Any]]:
            return [_row(elapsedMs=29_000)]

    stream = io.StringIO()
    _print_history(argparse.Namespace(limit=5, as_json=False), Timer(), stream, Strings("en"))
    assert "| Finished early | 1 min" in stream.getvalue()
    (line,) = _history_lines([_row(elapsedMs=29_000)], 80, Strings("en"))
    assert "| Finished early | 1 min" in line


@pytest.mark.parametrize(("elapsed_ms", "minutes"), ROUNDING)
def test_task_time_and_totals_use_the_row_rule(elapsed_ms, minutes):
    assert shown_run_minutes(counted_run_ms(_row(elapsedMs=elapsed_ms))) == minutes


def test_task_time_rounds_into_hours_with_the_same_rule():
    assert shown_run_minutes(3_570_000) == 60
