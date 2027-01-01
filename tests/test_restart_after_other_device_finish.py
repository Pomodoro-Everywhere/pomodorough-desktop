"""Start after a finished break works when another device finished it first.

Every device that runs a timer finishes it when it expires. When the other
device's finish reaches the server first, this device's own finish is still
pending and its command id differs from the one the server kept. Pressing
Start on the finished break then raised "Timer changed before restart could
be saved." and the window said "That change was not accepted and nothing was
changed." (Steam Deck, 2026-11-20, Sentry POMODOROUGH-JY).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from pomodorough.core import task_from_title
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store, utc_timestamp
from pomodorough.terminal import LocalTimer
from test_inflight_start_projection import BREAK_MS, DURATIONS, _response, _timer

TIMER_ID = "11111111-1111-4111-8111-111111111111"
OTHER_FINISH_ID = "01a1f7e8-0000-7000-8000-0000000000ff"
RESTART_ERROR = "Timer changed before restart could be saved."


def _running_break(store: Store, start_ms: int) -> dict[str, Any]:
    return {
        "id": TIMER_ID, "phase": "short_break", "status": "running",
        "plannedDurationMs": BREAK_MS, "elapsedAtAnchorMs": 0,
        "anchorAt": utc_timestamp(start_ms), "startedByDeviceId": store.device_id,
        "lastIntent": {"type": "start", "commandId": "01a1f7e8-0000-7000-8000-000000000001",
                       "occurredAt": utc_timestamp(start_ms)},
    }


@pytest.mark.parametrize("finish", [True, False], ids=["finish-break", "cancel-typed-focus"])
def test_offline_next_session_keeps_exact_retry(tmp_path, finish):
    store = Store(tmp_path / "state.sqlite3", shared_core=SharedCore())
    start = int(time.time() * 1000) - 5_000
    running = dict(_running_break(store, start), phase="focus", plannedDurationMs=DURATIONS["focus"])
    request = store.sync_payload()
    store.apply_sync(_response(request, 1, running, [], start, (start, 0)), request)
    running = _timer(store, start + 5_000)
    if finish:
        store.queue_command("finish", running, "focus", DURATIONS, None)
    else:
        store.queue_cancel_and_clear(running, "focus", DURATIONS)
    visible = _timer(store, start + 5_010)
    retry = store.sync_payload()
    assert _timer(store, start + 5_020)["status"] == "running"
    if finish:
        store.queue_restart(visible, "short_break", DURATIONS)
    else:
        task = task_from_title("Buy groceries")
        store.queue_task_operation("upsert", task)
        store.set_selected_task_id(task["id"])
        store.queue_command("start", None, "focus", DURATIONS, task["id"])
    state = store.load(projection=True)
    timer = store.timer_action_projection(state, start + 6_000).canonical_timer
    assert timer["id"] != TIMER_ID
    assert timer["status"] == "running"
    assert timer["phase"] == ("short_break" if finish else "focus")
    if not finish:
        assert timer["taskId"] == task["id"]
    assert store.sync_payload() == retry


def test_second_offline_typed_focus_keeps_its_task(tmp_path):
    store = Store(tmp_path / "state.sqlite3", shared_core=SharedCore())
    start = int(time.time() * 1000) - 5_000
    request = store.sync_payload()
    store.apply_sync(_response(request, 1, None, [], start, (start, 0)), request)
    terminal = LocalTimer(store)
    terminal.typed_start("Write report")
    retry = store.sync_payload()
    assert retry["taskOperations"] and retry["selectedTaskOperations"]
    terminal.issue("cancel")
    terminal.typed_start("Buy groceries")
    task = next(t for t in terminal.tasks if t["title"] == "Buy groceries")
    assert terminal.timer["status"] == "running"
    assert terminal.timer["taskId"] == task["id"]
    assert store.sync_payload() == retry


def test_terminal_can_cancel_claimed_pause(tmp_path):
    store = Store(tmp_path / "state.sqlite3", shared_core=SharedCore())
    start = int(time.time() * 1000) - 5_000
    running = _running_break(store, start)
    request = store.sync_payload()
    store.apply_sync(_response(request, 1, running, [], start, (start, 0)), request)
    store.queue_command("pause", running, "short_break", DURATIONS)
    retry = store.sync_payload()
    terminal = LocalTimer(store)
    assert terminal.timer["status"] == "paused"
    terminal.issue("cancel")
    assert terminal.timer is None
    assert store.sync_payload() == retry


def test_legacy_claim_projects_finite_start_and_corrupt_claim_falls_back(tmp_path):
    store = Store(tmp_path / "state.sqlite3", shared_core=SharedCore())
    start = int(time.time() * 1000) - 5_000
    request = store.sync_payload()
    store.apply_sync(_response(request, 1, None, [], start, (start, 0)), request)
    store.set_server_supports_open_ended(False)
    store.queue_command("start", None, "focus", DURATIONS, open_ended=True)
    retry = store.sync_payload()
    assert "openEnded" not in retry["commands"][0]
    timer = LocalTimer(store).timer
    assert timer["status"] == "running"
    assert not timer.get("openEnded")
    store.set_meta("pendingSync", {"commands": "bad"})
    assert LocalTimer(store).timer is None
    with pytest.raises(ValueError, match="corrupted"):
        store.sync_payload()


def _other_device_finish(running: dict[str, Any], end_ms: int) -> tuple[dict[str, Any], list[Any]]:
    completed = dict(running, status="completed", lastIntent={
        "type": "finish", "commandId": OTHER_FINISH_ID, "occurredAt": utc_timestamp(end_ms)})
    history = [{
        "id": TIMER_ID, "timerId": TIMER_ID, "commandId": OTHER_FINISH_ID,
        "phase": "short_break", "status": "completed", "plannedDurationMs": BREAK_MS,
        "elapsedMs": BREAK_MS, "completedAt": utc_timestamp(end_ms), "endedAt": utc_timestamp(end_ms),
    }]
    return completed, history


def _finish_while_sync_in_flight(
    tmp_path: Path, *, other_device_won: bool
) -> tuple[Store, dict[str, Any], int]:
    """Queue this device's finish while a sync is in flight; return the screen timer."""
    store = Store(tmp_path / "state.sqlite3", shared_core=SharedCore())
    start_ms = int(time.time() * 1000) - BREAK_MS - 3_000
    running = _running_break(store, start_ms)
    request = store.sync_payload()
    store.apply_sync(_response(request, 1, running, [], start_ms), request)
    end_ms = start_ms + BREAK_MS
    in_flight = store.sync_payload()
    store.queue_command("finish", _timer(store, end_ms + 10), "short_break", DURATIONS, None,
                        now_ms=end_ms + 10)
    on_screen = _timer(store, end_ms + 20)
    assert (on_screen["status"], on_screen["lastIntent"]["type"]) == ("completed", "finish")
    timer, history = _other_device_finish(running, end_ms) if other_device_won else (running, [])
    store.apply_sync(_response(in_flight, 2, timer, history, end_ms + 1_000), in_flight)
    return store, on_screen, end_ms


@pytest.mark.parametrize("other_device_won", [True, False], ids=["other-finish-kept", "own-finish-hidden"])
def test_start_on_finished_break_queues_restart(tmp_path, other_device_won):
    store, on_screen, _ = _finish_while_sync_in_flight(tmp_path, other_device_won=other_device_won)

    cleared, started = store.queue_restart(on_screen, "focus", DURATIONS, None)

    assert (cleared["type"], cleared["timerId"]) == ("clear", TIMER_ID)
    assert (started["type"], started["phase"]) == ("start", "focus")
    assert [command["type"] for command in store.load()["pending"]] == ["finish", "clear", "start"]


def test_second_start_press_does_not_queue_another_restart(tmp_path):
    store, on_screen, _ = _finish_while_sync_in_flight(tmp_path, other_device_won=True)
    store.queue_restart(on_screen, "focus", DURATIONS, None)

    with pytest.raises(ValueError, match=RESTART_ERROR):
        store.queue_restart(on_screen, "focus", DURATIONS, None)

    assert [command["type"] for command in store.load()["pending"]] == ["finish", "clear", "start"]


def test_start_on_a_different_finished_timer_is_refused(tmp_path):
    store, on_screen, _ = _finish_while_sync_in_flight(tmp_path, other_device_won=False)
    stranger = dict(on_screen, id="22222222-2222-4222-8222-222222222222")

    with pytest.raises(ValueError, match=RESTART_ERROR):
        store.queue_restart(stranger, "focus", DURATIONS, None)
