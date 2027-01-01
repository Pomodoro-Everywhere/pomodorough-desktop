from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store, utc_timestamp


def _history_item(timer_id, command_id, phase, planned_ms, stamp):
    return {
        "id": timer_id,
        "timerId": timer_id,
        "phase": phase,
        "status": "completed",
        "plannedDurationMs": planned_ms,
        "commandId": command_id,
        "completedAt": stamp,
        "endedAt": stamp,
    }


def _focus_item(index, stamp):
    return _history_item(
        f"remote-focus-{index}",
        f"remote-finish-{index}",
        "focus",
        25 * 60_000,
        stamp,
    )


class RemoteFinishPhaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "state.sqlite3"
        self.store = Store(self.path, shared_core=SharedCore())

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def _apply_remote(self, history, revision, timer=None):
        request = self.store.sync_payload()
        response = {
            "acknowledgements": [
                {"commandId": c["id"], "outcome": "applied", "reason": ""}
                for c in request["commands"]
            ],
            "taskAcknowledgements": [],
            "durationAcknowledgements": [],
            "autoStartAcknowledgements": [],
            "selectedTaskAcknowledgements": [],
            "revision": revision,
            "canonicalTimer": timer,
            "history": history,
            "tasks": [],
            "durationsMs": {
                "focus": 25 * 60_000,
                "short_break": 5 * 60_000,
                "long_break": 15 * 60_000,
            },
            "autoStartBreaks": False,
            "selectedTaskId": None,
            "serverTime": utc_timestamp(5_000 + revision * 1_000),
            "serverHlcWallMs": 5_000 + revision * 1_000,
            "serverHlcCounter": 0,
        }
        self.store.apply_sync(response, request)

    def test_remote_single_focus_advances_to_short_break(self):
        history = [_focus_item(1, "1970-01-01T00:00:02.000Z")]
        self._apply_remote(history, 1)
        self.assertEqual(
            self.store.load()["settings"]["selectedPhase"], "short_break"
        )

    def _cancel(self, item, *, timer=None):
        cancelled = dict(item, status="cancelled", commandId="remote-cancel")
        del cancelled["completedAt"]
        self._apply_remote([cancelled], 2, timer=timer)

    def test_remote_cancel_reverses_automatic_phase_after_restart(self):
        item = _focus_item(1, utc_timestamp(2_000))
        self._apply_remote([item], 1)
        self.store.close()
        self.store = Store(self.path, shared_core=SharedCore())
        self._cancel(item)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "focus")

    def test_remote_cancel_with_newer_running_timer_reverses_automatic_phase(self):
        item = _focus_item(1, utc_timestamp(2_000))
        self._apply_remote([item], 1)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "short_break")
        newer = {
            "id": "timer-2",
            "phase": "focus",
            "status": "running",
            "plannedDurationMs": 25 * 60_000,
            "elapsedAtAnchorMs": 0,
            "anchorAt": utc_timestamp(3_000),
        }
        self._cancel(item, timer=newer)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "focus")

    def test_remote_cancel_preserves_manual_reselection(self):
        item = _focus_item(1, utc_timestamp(2_000))
        self._apply_remote([item], 1)
        self.store.set_selected_phase("focus")
        self.store.set_selected_phase("short_break")
        self._cancel(item)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "short_break")

    def test_remote_cancel_reverses_acknowledged_local_finish(self):
        durations = self.store.load()["settings"]["durationsMs"]
        start = self.store.queue_command("start", None, "focus", durations, now_ms=1_000)
        state = self.store.load(projection=True)
        timer = self.store.projected_state(now_ms=2_000, state=state).canonical_timer
        finish = self.store.queue_command("finish", timer, "focus", durations, now_ms=2_000)
        item = _history_item(start["timerId"], finish["id"], "focus", durations["focus"], utc_timestamp(2_000))
        self._apply_remote([item], 1)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "short_break")
        self._cancel(item)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "focus")

    def test_local_finish_preserves_manual_phase_selected_before_finish(self):
        for manual_phase in ("short_break", "long_break"):
            with self.subTest(manual_phase=manual_phase):
                self.store.reset_account_data()
                durations = self.store.load()["settings"]["durationsMs"]
                start = self.store.queue_command("start", None, "focus", durations, now_ms=1_000)
                self.store.set_selected_phase(manual_phase)
                state = self.store.load(projection=True)
                timer = self.store.projected_state(now_ms=2_000, state=state).canonical_timer
                finish = self.store.queue_command("finish", timer, "focus", durations, now_ms=2_000)
                self.assertEqual(self.store.load()["settings"]["selectedPhase"], manual_phase)
                item = _history_item(start["timerId"], finish["id"], "focus", durations["focus"], utc_timestamp(2_000))
                self._apply_remote([item], 1)
                self._cancel(item)
                self.assertEqual(self.store.load()["settings"]["selectedPhase"], manual_phase)

    def test_reset_account_data_clears_automatic_phase_advance(self):
        item = _focus_item(1, utc_timestamp(2_000))
        self._apply_remote([item], 1)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "short_break")
        self.store.reset_account_data()
        self._cancel(item)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "short_break")

    def test_remote_fourth_focus_advances_to_long_break(self):
        history = [
            _focus_item(1, "1970-01-01T00:01:00.000Z"),
            _focus_item(2, "1970-01-01T00:02:00.000Z"),
            _focus_item(3, "1970-01-01T00:03:00.000Z"),
            _focus_item(4, "1970-01-01T00:04:00.000Z"),
        ]
        self._apply_remote(history, 1)
        self.assertEqual(
            self.store.load()["settings"]["selectedPhase"], "long_break"
        )

    def _finish_focuses_without_breaks(self, count, first_revision=1):
        """Another device runs back-to-back focuses while this one watches."""
        history = []
        for index in range(1, count + 1):
            revision = first_revision + index * 2
            running = {
                "id": f"remote-focus-{index}",
                "phase": "focus",
                "status": "running",
                "plannedDurationMs": 25 * 60_000,
                "elapsedAtAnchorMs": 0,
                "anchorAt": utc_timestamp(index * 60_000 - 1_000),
            }
            self._apply_remote(list(history), revision, timer=running)
            history.insert(0, _focus_item(index, utc_timestamp(index * 60_000)))
            self._apply_remote(list(history), revision + 1)
        return history

    def test_fourth_remote_focus_without_breaks_advances_to_long_break(self):
        self._finish_focuses_without_breaks(4)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "long_break")

    def test_fourth_remote_focus_keeps_a_break_picked_by_hand(self):
        history = self._finish_focuses_without_breaks(3)
        self.store.set_selected_phase("short_break")
        history.insert(0, _focus_item(4, utc_timestamp(240_000)))
        self._apply_remote(history, 20)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "short_break")

    def test_cancelling_the_fourth_remote_focus_undoes_the_long_break(self):
        history = self._finish_focuses_without_breaks(4)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "long_break")
        fourth = dict(history[0], status="cancelled", commandId="remote-cancel")
        del fourth["completedAt"]
        self._apply_remote([fourth, *history[1:]], 20)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "focus")

    def test_remote_empty_history_is_noop(self):
        self._apply_remote([], 1)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "focus")

    def test_remote_non_focus_latest_advances_to_focus(self):
        self.store.set_selected_phase("short_break")
        history = [
            _history_item(
                "remote-break-1",
                "remote-break-finish-1",
                "short_break",
                5 * 60_000,
                "1970-01-01T00:00:03.000Z",
            )
        ]
        self._apply_remote(history, 1)
        self.assertEqual(self.store.load()["settings"]["selectedPhase"], "focus")

    def test_remote_finish_restart_uses_derived_phase(self):
        history = [_focus_item(1, "1970-01-01T00:00:02.000Z")]
        self._apply_remote(history, 1)
        settings = self.store.load()["settings"]
        self.assertEqual(settings["selectedPhase"], "short_break")
        retained = {
            "id": "remote-focus-1",
            "phase": "focus",
            "status": "completed",
            "plannedDurationMs": 25 * 60_000,
            "elapsedAtAnchorMs": 25 * 60_000,
            "anchorAt": "1970-01-01T00:00:02.000Z",
        }
        _cleared, started = self.store.queue_restart(
            retained,
            settings["selectedPhase"],
            settings["durationsMs"],
            now_ms=6_000,
        )
        self.assertEqual(started["phase"], "short_break")
        self.store.close()
        reopened = Store(self.path, shared_core=SharedCore())
        try:
            self.assertEqual(
                reopened.load()["settings"]["selectedPhase"], "short_break"
            )
            pending = reopened.load()["pending"]
            starts = [c for c in pending if c["type"] == "start"]
            self.assertEqual(len(starts), 1)
            self.assertEqual(starts[0]["phase"], "short_break")
        finally:
            reopened.close()
            self.store = Store(self.path, shared_core=SharedCore())

    def test_remote_finish_idempotent_and_preserves_explicit(self):
        history = [_focus_item(1, "1970-01-01T00:00:02.000Z")]
        self._apply_remote(history, 1)
        self.assertEqual(
            self.store.load()["settings"]["selectedPhase"], "short_break"
        )
        self._apply_remote(history, 2)
        self.assertEqual(
            self.store.load()["settings"]["selectedPhase"], "short_break"
        )
        self.store.set_selected_phase("long_break")
        self._apply_remote(history, 3)
        self.assertEqual(
            self.store.load()["settings"]["selectedPhase"], "long_break"
        )


if __name__ == "__main__":
    unittest.main()
