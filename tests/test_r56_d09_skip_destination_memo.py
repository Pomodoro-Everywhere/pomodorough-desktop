"""Regression tests for R56-D09: stale _skip_destination memo invalidation.

_skip_destination() memoizes Core skip queries per minute so 250 ms timer ticks
do not re-dispatch into SharedCore. Relying only on id(self.history) and
len(self.history) can serve a stale break phase when _load_state() replaces
history with a same-length list whose object id is reused, or when the local
timezone changes within the same minute.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, MemorySecretStore

# Local noon keeps seeded completions inside a single Core calendar day.
NOW_MS = int(datetime(2026, 6, 1, 12, 0).astimezone().timestamp() * 1000)


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def core() -> SharedCore:
    return SharedCore()


@contextmanager
def _idle_window(
    app: QApplication, tmp_path: Path, core: SharedCore
) -> Iterator[tuple[MainWindow, Store]]:
    store = Store(
        tmp_path / "state.sqlite3",
        shared_core=core,
        iroh_secret_store=MemorySecretStore(),
    )
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(
            store, FakeCloud(authenticated=False), QIcon(), locale="en"
        )
    window.tick_timer.stop()
    window.sync_timer.stop()
    try:
        yield window, store
    finally:
        window.quitting = True
        window.shutdown()
        window.close()
        window.deleteLater()
        app.processEvents()
        store.close()


def _history_item(index: int, completed_at: datetime, phase: str) -> dict[str, object]:
    stamp = completed_at.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    duration_ms = 1_500_000 if phase == "focus" else 300_000
    return {
        "id": f"item-{index}",
        "timerId": f"timer-{index}",
        "phase": phase,
        "status": "completed",
        "plannedDurationMs": duration_ms,
        "completedAt": stamp,
        "endedAt": stamp,
    }


def _same_day_history(now_ms: int, phases: tuple[str, ...]) -> list[dict[str, object]]:
    base = datetime.fromtimestamp(now_ms / 1000, tz=UTC)
    return [
        _history_item(index, base - timedelta(minutes=30 * (index + 1)), phase)
        for index, phase in enumerate(phases)
    ]


def test_load_state_same_length_same_id_history_updates_skip_destination(
    app: QApplication, tmp_path: Path, core: SharedCore
) -> None:
    with _idle_window(app, tmp_path, core) as (window, store):
        shared_history = _same_day_history(NOW_MS, ("focus", "focus", "short_break"))
        original_id = id(shared_history)

        with (
            patch.object(store, "effective_timer_now_ms", return_value=NOW_MS),
            patch.object(store, "projected_history", return_value=shared_history),
        ):
            window._load_state()
            window._render()
            assert window.skip_button.text() == "Skip to short break"

            # Mutate the same list object so id(history) and len(history) stay identical.
            shared_history[:] = _same_day_history(NOW_MS, ("focus", "focus", "focus"))
            window._load_state()
            window._render()

        assert id(window.history) == original_id
        assert len(window.history) == 3
        assert window.skip_button.text() == "Skip to long break"


def test_state_generation_in_memo_key_invalidates_recycled_history_id(
    app: QApplication, tmp_path: Path, core: SharedCore
) -> None:
    with _idle_window(app, tmp_path, core) as (window, store):
        shared_history = _same_day_history(NOW_MS, ("focus", "focus", "short_break"))
        window.history = shared_history

        with patch.object(store, "effective_timer_now_ms", return_value=NOW_MS):
            state = window._render_timer_state()
            assert window._skip_destination(state) == "short_break"
            assert window._skip_destination_memo is not None

            # Keep _skip_destination_memo populated while bumping _state_generation
            # and reusing the exact same history list object and length.
            shared_history[:] = _same_day_history(NOW_MS, ("focus", "focus", "focus"))
            window._state_generation = getattr(window, "_state_generation", 0) + 1
            assert window._skip_destination(state) == "long_break"


def test_skip_destination_memo_hits_within_same_minute_and_state(
    app: QApplication, tmp_path: Path, core: SharedCore
) -> None:
    with _idle_window(app, tmp_path, core) as (window, store):
        window.history = _same_day_history(NOW_MS, ("focus", "focus", "focus"))
        window._skip_destination_memo = None
        real_skip = store.skip_destination

        with patch.object(
            store, "skip_destination", wraps=real_skip
        ) as spy:
            with patch.object(store, "effective_timer_now_ms", return_value=NOW_MS):
                window._render()
            with patch.object(
                store, "effective_timer_now_ms", return_value=NOW_MS + 15_000
            ):
                window._render()
            assert spy.call_count == 1
            assert window.skip_button.text() == "Skip to long break"

            # Crossing into the next minute invalidates the memo.
            with patch.object(
                store, "effective_timer_now_ms", return_value=NOW_MS + 60_000
            ):
                window._render()
            assert spy.call_count == 2


def test_skip_destination_memo_invalidates_when_tz_signature_changes(
    app: QApplication, tmp_path: Path, core: SharedCore
) -> None:
    with _idle_window(app, tmp_path, core) as (window, store):
        window.history = _same_day_history(NOW_MS, ("focus", "focus", "focus"))
        window._skip_destination_memo = None
        real_skip = store.skip_destination
        tz_values = iter(
            [
                ("UTC0", ("UTC", "UTC"), 0, 0, 0),
                ("UTC0", ("UTC", "UTC"), 0, 0, 0),
                ("<+02>-2", ("+02", "+02"), -7200, -7200, 0),
            ]
        )

        with (
            patch.object(store, "effective_timer_now_ms", return_value=NOW_MS),
            patch.object(store, "skip_destination", wraps=real_skip) as spy,
            patch(
                "pomodorough.ui_views._local_tz_signature",
                side_effect=lambda: next(tz_values),
            ),
        ):
            state = window._render_timer_state()
            assert window._skip_destination(state) == "long_break"
            assert window._skip_destination(state) == "long_break"
            assert spy.call_count == 1
            assert window._skip_destination(state) == "long_break"
            assert spy.call_count == 2


def test_skip_destination_recomputes_phase_across_real_timezone_switch(
    app: QApplication, tmp_path: Path, core: SharedCore
) -> None:
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX-only")
    previous_tz = os.environ.get("TZ")
    # 00:45 UTC on 2026-06-01: completions 30/60/90 min earlier span midnight
    # in UTC (only 1 on 2026-06-01 -> short_break) but all 3 fall on 2026-06-01
    # in UTC+2 (02:45 local -> long_break).
    instant_ms = int(datetime(2026, 6, 1, 0, 45, tzinfo=UTC).timestamp() * 1000)
    try:
        os.environ["TZ"] = "UTC0"
        time.tzset()
        with _idle_window(app, tmp_path, core) as (window, store):
            window.history = _same_day_history(instant_ms, ("focus", "focus", "focus"))
            window._skip_destination_memo = None
            with patch.object(store, "effective_timer_now_ms", return_value=instant_ms):
                window._render()
                assert window.skip_button.text() == "Skip to short break"

                os.environ["TZ"] = "<+02>-2"
                time.tzset()
                window._render()
                assert window.skip_button.text() == "Skip to long break"
    finally:
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        time.tzset()
