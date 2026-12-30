from __future__ import annotations

import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pomodorough.core import elapsed_ms, parse_timestamp_ms, task_from_title
from pomodorough.storage import Store
from pomodorough.terminal import InvalidAction, LocalTimer
from pomodorough.tui import build_lines, handle_key


class LocalTimerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        # Runs after the other cleanups. Windows cannot delete an open database.
        self.addCleanup(self.temporary.cleanup)
        self.store = Store(Path(self.temporary.name) / "state.sqlite3")
        self.timer = LocalTimer(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_terminal_lifecycle_uses_shared_command_queue(self) -> None:
        self.timer.issue("start", phase="short-break", minutes=1, now_ms=1_000)
        state = self.timer.state(now_ms=31_000)
        self.assertEqual(state["phase"], "short_break")
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["remaining"], "00:30")

        self.timer.issue("pause", now_ms=31_000)
        self.timer.issue("resume", now_ms=41_000)
        self.timer.issue("finish", now_ms=51_000)

        self.assertEqual(self.timer.state(now_ms=51_000)["status"], "completed")
        self.assertEqual(self.timer.selected_phase, "focus")
        self.assertEqual(len(self.timer.completed_history()), 1)
        self.assertEqual(len(self.store.load()["pending"]), 4)

    def test_elapsed_timer_is_finished_during_live_status(self) -> None:
        self.timer.issue("start", minutes=1, now_ms=1_000)
        state = self.timer.state(now_ms=61_000, auto_finish=True)
        self.assertEqual(state["status"], "completed")
        self.assertEqual((state["phase"], state["remaining"]), ("focus", "00:00"))
        self.assertEqual(state["plannedDurationMs"], 60_000)
        self.assertEqual(state["elapsedMs"], 60_000)
        self.assertEqual(state["progress"], 1.0)
        self.assertEqual(
            (state["display"]["phase"], state["display"]["remaining"]),
            ("short_break", "05:00"),
        )
        self.assertEqual(self.timer.selected_phase, "short_break")

    def test_terminal_projection_completes_overdue_pause_then_resume(self) -> None:
        settings = self.store.load()["settings"]
        durations_ms = dict(settings["durationsMs"])
        durations_ms["focus"] = 60_000
        self.store.queue_command(
            "start", None, "focus", durations_ms, now_ms=1_000
        )
        running = self.store.projected_state(now_ms=1_000).canonical_timer
        self.store.queue_command(
            "pause", running, "focus", durations_ms, now_ms=70_000
        )
        paused = self.store.projected_state(now_ms=70_000).canonical_timer
        self.store.queue_command(
            "resume", paused, "focus", durations_ms, now_ms=80_000
        )

        state = self.timer.state(now_ms=90_000)
        history = self.timer.completed_history()

        self.assertEqual(state["status"], "completed")
        self.assertEqual(self.timer.timer["lastIntent"]["type"], "resume")
        self.assertEqual(
            (history[0]["id"], history[0]["timerId"]),
            (state["timerId"], state["timerId"]),
        )
        self.assertIn(
            self.timer.strings.text("status.rail.completed"),
            build_lines(state, history, 80, strings=self.timer.strings),
        )

    def test_elapsed_observer_timer_is_projected_completed_but_not_claimed(self) -> None:
        remote_timer = {
            "id": "remote-timer",
            "phase": "focus",
            "status": "running",
            "plannedDurationMs": 60_000,
            "elapsedAtAnchorMs": 0,
            "anchorAt": "1970-01-01T00:00:01.000Z",
            "taskId": None,
        }
        snapshot = self.store.get_meta("snapshot")
        snapshot["canonicalTimer"] = remote_timer
        self.store._set_meta("snapshot", snapshot)
        self.store.connection.commit()

        state = self.timer.state(now_ms=61_000, auto_finish=True)

        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["remainingMs"], 0)
        self.assertEqual(self.store.load()["pending"], [])

    def test_finished_break_displays_next_focus_duration(self) -> None:
        self.timer.select_phase("short_break")
        self.timer.issue("start", minutes=1, now_ms=1_000)
        self.timer.issue("finish", now_ms=61_000)

        state = self.timer.state(now_ms=61_000)

        self.assertEqual(state["status"], "completed")
        self.assertEqual((state["phase"], state["remaining"]), ("short_break", "00:00"))
        self.assertEqual(
            (state["display"]["phase"], state["display"]["remaining"]),
            ("focus", "25:00"),
        )

    def test_expired_focus_displays_break_before_finish(self) -> None:
        self.timer.issue("start", minutes=1, now_ms=1_000)

        state = self.timer.state(now_ms=61_000)

        self.assertEqual(state["status"], "completed")
        self.assertEqual((state["phase"], state["remaining"]), ("focus", "00:00"))
        self.assertEqual(
            (state["display"]["phase"], state["display"]["remaining"]),
            ("short_break", "05:00"),
        )
        self.assertEqual(self.timer.selected_phase, "focus")
        self.assertEqual(
            self.store.load()["settings"]["selectedPhase"], "focus"
        )

    def test_primary_claims_expired_focus_then_starts_break(self) -> None:
        self.timer.issue("start", minutes=1, now_ms=1_000)
        self.timer.state(now_ms=61_000)

        self.timer.primary(now_ms=61_000)

        state = self.timer.state(now_ms=61_000)
        self.assertEqual((state["phase"], state["status"]), ("short_break", "running"))
        self.assertEqual(self.timer.selected_phase, "short_break")
        self.assertEqual(
            [command["type"] for command in self.store.load()["pending"]],
            ["start", "finish", "clear", "start"],
        )

    def test_live_status_deadline_uses_monotonic_time_across_wall_jump(self) -> None:
        physical_ms = 1_800_000_000_000
        with (
            patch("pomodorough.storage.time.time", return_value=physical_ms / 1_000),
            patch(
                "pomodorough.storage.time.monotonic_ns", return_value=10_000_000_000
            ),
        ):
            self.timer.issue("start", minutes=1)
            self.assertEqual(self.timer.state()["remainingMs"], 60_000)

        with (
            patch(
                "pomodorough.storage.time.time",
                return_value=(physical_ms + 3_600_000) / 1_000,
            ),
            patch(
                "pomodorough.storage.time.monotonic_ns", return_value=40_000_000_000
            ),
        ):
            state = self.timer.state(auto_finish=True)
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["elapsedMs"], 30_000)

        with (
            patch(
                "pomodorough.storage.time.time",
                return_value=(physical_ms - 3_600_000) / 1_000,
            ),
            patch(
                "pomodorough.storage.time.monotonic_ns", return_value=70_000_000_000
            ),
        ):
            state = self.timer.state(auto_finish=True)
        self.assertEqual(state["status"], "completed")

    def _automatic_finish_after_start_ms(
        self, noticed_ms: int, reopen: bool, *, offset: int = 90_000, edited: bool = False
    ) -> int:
        """Milliseconds between Start and its automatic finish, as sent."""
        physical_ms = 1_800_000_000_000
        store = Store(Path(self.temporary.name) / f"{noticed_ms}-{reopen}-{offset}-{edited}.sqlite3")
        self.addCleanup(lambda: store.close())
        store.set_meta(
            "serverClockSample",
            {
                "offsetMs": offset,
                "uncertaintyMs": 20,
                "acquiredPhysicalMs": physical_ms,
                "acquiredMonotonicMs": 10_000,
                "acquiredTrustedMs": physical_ms + offset,
            },
        )

        def at(elapsed_ms: int):
            return patch.multiple(
                "pomodorough.storage.time",
                time=lambda: (physical_ms + elapsed_ms) / 1_000,
                monotonic_ns=lambda: (10_000 + elapsed_ms) * 1_000_000,
            )

        timer = LocalTimer(store)
        with at(0):
            timer.issue("start", minutes=1)
        with at(noticed_ms):
            if edited:
                store.set_meta("hlc", {"wallMs": physical_ms + offset + noticed_ms, "counter": 0})
            if reopen:
                store.close()
                store = Store(store.path)
                timer = LocalTimer(store)
            state = timer.state(auto_finish=True)
        self.assertEqual(state["status"], "completed")
        start, finish = store.load()["pending"]
        self.assertEqual(finish["type"], "finish")
        return parse_timestamp_ms(finish["occurredAt"]) - parse_timestamp_ms(
            start["occurredAt"]
        )

    def test_automatic_finish_uses_the_same_clock_as_start(self) -> None:
        # A process that did not watch the timer ends it when it notices.
        for noticed_ms, reopen, expected_ms in (
            (61_000, False, 60_000),
            (3_600_000, False, 60_000),
            (3_600_000, True, 3_600_000),
        ):
            with self.subTest(noticed_ms=noticed_ms, reopen=reopen):
                self.assertEqual(
                    self._automatic_finish_after_start_ms(noticed_ms, reopen),
                    expected_ms,
                )

    def test_late_automatic_finish_after_an_intervening_edit(self) -> None:
        for offset in (90_000, -90_000):
            with self.subTest(offset=offset):
                self.assertEqual(
                    self._automatic_finish_after_start_ms(
                        3_600_000, False, offset=offset, edited=True
                    ),
                    3_600_000,
                )

    def test_automatic_finish_after_a_clock_step_with_an_unsent_start(self) -> None:
        physical_ms = 1_800_000_000_000
        for step_ms in (-3_600_000, -30_000, 30_000, 120_000, 3_600_000):
            with self.subTest(step_ms=step_ms):
                store = Store(Path(self.temporary.name) / f"step{step_ms}.sqlite3")
                self.addCleanup(store.close)
                store.set_auto_start_breaks(True)
                timer = LocalTimer(store)

                def at(elapsed_ms: int, stepped_ms: int = 0):
                    return patch.multiple(
                        "pomodorough.storage.time",
                        time=lambda: (physical_ms + elapsed_ms + stepped_ms) / 1_000,
                        monotonic_ns=lambda: (10_000 + elapsed_ms) * 1_000_000,
                    )

                def sample(elapsed_ms: int, stepped_ms: int) -> dict[str, int]:
                    return {
                        "offsetMs": 250 - stepped_ms,
                        "uncertaintyMs": 20,
                        "acquiredPhysicalMs": physical_ms + elapsed_ms + stepped_ms,
                        "acquiredMonotonicMs": 10_000 + elapsed_ms,
                        "acquiredTrustedMs": physical_ms + elapsed_ms + 250,
                    }

                store.set_meta("serverClockSample", sample(0, 0))
                with at(0):
                    timer.issue("start", minutes=1)
                    timer.state()
                with at(30_000, step_ms):
                    store.set_meta("serverClockSample", sample(30_000, step_ms))
                    timer.state(auto_finish=True)
                with at(61_000, step_ms):
                    timer.state(auto_finish=True)
                start, finish, generated = store.load()["pending"]
                self.assertEqual((finish["type"], generated["type"]), ("finish", "start"))
                self.assertEqual(finish["observedElapsedMs"], 60_000)
                started_ms = parse_timestamp_ms(start["occurredAt"])
                for command in (finish, generated):
                    self.assertEqual(
                        parse_timestamp_ms(command["occurredAt"]) - started_ms, 60_000
                    )
                with at(65_000, step_ms), closing(Store(store.path)) as reopened:
                    now_ms = physical_ms + 65_000 + step_ms
                    running = reopened.projected_state(now_ms=now_ms).canonical_timer
                    self.assertEqual(
                        (running["phase"], running["status"], elapsed_ms(running, now_ms)),
                        ("short_break", "running", 5_000),
                    )

    def test_automatic_finish_when_the_first_clock_sample_follows_start(self) -> None:
        physical_ms = 1_800_000_000_000
        for offset_ms in (-30_000, 120_000, 3_600_000):
            with self.subTest(offset_ms=offset_ms):
                store = Store(Path(self.temporary.name) / f"first{offset_ms}.sqlite3")
                self.addCleanup(store.close)
                store.set_auto_start_breaks(True)
                timer = LocalTimer(store)

                def at(elapsed_ms: int):
                    return patch.multiple(
                        "pomodorough.storage.time",
                        time=lambda: (physical_ms + elapsed_ms) / 1_000,
                        monotonic_ns=lambda: (10_000 + elapsed_ms) * 1_000_000,
                    )

                with at(0):
                    timer.issue("start", minutes=1)
                    timer.state()
                with at(30_000):
                    store.set_meta("serverClockSample", {
                        "offsetMs": offset_ms,
                        "uncertaintyMs": 20,
                        "acquiredPhysicalMs": physical_ms + 30_000,
                        "acquiredMonotonicMs": 40_000,
                        "acquiredTrustedMs": physical_ms + 30_000 + offset_ms,
                    })
                    timer.state(auto_finish=True)
                with at(61_000):
                    timer.state(auto_finish=True)
                self.assertEqual(
                    [command["type"] for command in store.load()["pending"]],
                    ["start", "finish", "start"],
                )
                with at(65_000), closing(Store(store.path)) as reopened:
                    now_ms = physical_ms + 65_000
                    running = reopened.projected_state(now_ms=now_ms).canonical_timer
                    self.assertEqual(
                        (running["phase"], running["status"], elapsed_ms(running, now_ms)),
                        ("short_break", "running", 5_000),
                    )

    def test_completion_advances_through_repeating_pomodoro_cycle(self) -> None:
        expected_breaks = [
            "short_break",
            "short_break",
            "short_break",
            "long_break",
            "short_break",
        ]
        now_ms = 1_000
        self.timer.issue("start", now_ms=now_ms)

        for index, expected_break in enumerate(expected_breaks):
            now_ms += 1_000
            self.timer.issue("finish", now_ms=now_ms)
            self.assertEqual(self.timer.selected_phase, expected_break)

            now_ms += 1_000
            self.timer.primary(now_ms=now_ms)
            self.assertEqual(self.timer.state(now_ms=now_ms)["phase"], expected_break)
            now_ms += 1_000
            self.timer.issue("finish", now_ms=now_ms)
            self.assertEqual(self.timer.selected_phase, "focus")

            if index < len(expected_breaks) - 1:
                now_ms += 1_000
                self.timer.primary(now_ms=now_ms)

        completed_focus = [
            item
            for item in self.timer.completed_history()
            if item["phase"] == "focus"
        ]
        self.assertEqual(len(completed_focus), 5)

    def test_signed_in_terminal_auto_starts_break_without_sync(self) -> None:
        self.store.set_user({"id": "user-1"})
        self.store.set_auto_start_breaks(True, now_ms=100)

        self.timer.issue("start", minutes=1, now_ms=1_000)
        self.timer.issue("finish", now_ms=61_000)

        state = self.timer.state(now_ms=61_000)
        self.assertEqual((state["phase"], state["status"]), ("short_break", "running"))
        self.assertEqual(
            [command["type"] for command in self.store.load()["pending"]],
            ["start", "finish", "start"],
        )

    def test_cancel_resets_timer_and_preserves_cancelled_history(self) -> None:
        self.timer.issue("start", minutes=1, now_ms=1_000)
        self.timer.issue("pause", now_ms=31_000)
        self.timer.issue("cancel", now_ms=31_000)

        state = self.timer.state(now_ms=31_000)

        self.assertEqual(state["status"], "idle")
        self.assertIsNone(state["timerId"])
        self.assertEqual(state["elapsedMs"], 0)
        self.assertEqual(state["remaining"], "25:00")
        self.assertEqual(state["progress"], 0)
        self.assertEqual([item["status"] for item in self.timer.history], ["cancelled"])
        self.assertEqual(
            [command["type"] for command in self.store.load()["pending"]],
            ["start", "pause", "cancel", "clear"],
        )

    def test_retained_history_includes_every_status_and_task_context(self) -> None:
        retained = task_from_title("Retained title")
        self.timer.known_tasks = {retained["id"]: retained}
        self.timer.history = [
            {
                "id": "completed",
                "status": "completed",
                "taskId": retained["id"],
            },
            {"id": "cancelled", "status": "cancelled", "taskId": "missing"},
            {"id": "superseded", "status": "superseded", "taskId": None},
            {"id": "running", "status": "running", "taskId": None},
        ]

        with patch.object(self.timer, "reload"):
            retained_history = self.timer.retained_history()
            compatibility_history = self.timer.completed_history()

        self.assertEqual(
            [item["status"] for item in retained_history],
            ["completed", "cancelled", "superseded"],
        )
        self.assertEqual(
            [item["taskContext"] for item in retained_history],
            ["retained", "deleted", "unassigned"],
        )
        self.assertEqual(
            [item["taskTitle"] for item in retained_history],
            ["Retained title", "Deleted task", "Unassigned"],
        )
        self.assertEqual(compatibility_history, retained_history)

    def test_dismiss_clears_terminal_timer(self) -> None:
        self.timer.issue("start", minutes=1, now_ms=1_000)
        self.timer.issue("finish", now_ms=31_000)

        self.timer.issue("dismiss", now_ms=31_001)

        self.assertEqual(self.timer.state(now_ms=31_001)["status"], "idle")
        self.assertEqual(
            [command["type"] for command in self.store.load()["pending"]],
            ["start", "finish", "clear"],
        )

    def test_focus_start_keeps_selected_task(self) -> None:
        task = task_from_title("Write release notes")
        self.store.queue_task_operation("upsert", task, now_ms=500)
        self.store.set_selected_task_id(task["id"], now_ms=501)

        self.timer.issue("start", now_ms=1_000)

        current = self.timer.state(now_ms=1_000)
        self.assertEqual(current["taskId"], task["id"])
        self.assertEqual(current["taskTitle"], task["title"])

    def test_break_start_hides_selected_task(self) -> None:
        task = task_from_title("Swift")
        self.store.queue_task_operation("upsert", task, now_ms=500)
        self.store.set_selected_task_id(task["id"], now_ms=501)

        self.timer.issue("start", phase="short-break", now_ms=1_000)

        current = self.timer.state(now_ms=31_000)
        self.assertEqual(current["phase"], "short_break")
        self.assertEqual(current["status"], "running")
        self.assertIsNone(current["taskId"])
        self.assertIsNone(current["taskTitle"])
        self.assertIsNone(current["display"]["taskId"])
        self.assertIsNone(current["display"]["taskTitle"])

    def test_invalid_action_does_not_queue_command(self) -> None:
        with self.assertRaises(InvalidAction):
            self.timer.issue("pause")
        self.assertEqual(self.store.load()["pending"], [])

    def test_pending_resolution_reports_status_and_blocks_with_domain_errors(
        self,
    ) -> None:
        self.store.prepare_resolution({"id": "user-1"}, 4, "merge")
        before = self.store.load()

        state = self.timer.state(auto_finish=True)

        self.assertTrue(state["historyResolutionPending"])
        rendered = "\n".join(build_lines(state, [], 80))
        self.assertIn("history resolution pending", rendered)
        actions = (
            lambda: self.timer.issue("start"),
            lambda: self.timer.select_phase("short-break"),
            lambda: self.timer.adjust_duration(1),
            lambda: handle_key(self.timer, ord("+")),
        )
        for action in actions:
            with self.subTest(action=action):
                with self.assertRaisesRegex(InvalidAction, "pending account history"):
                    action()
                self.assertEqual(self.store.load(), before)

    def test_pending_resolution_projects_deadline_but_does_not_claim_finish(
        self,
    ) -> None:
        self.timer.issue("start", minutes=1, now_ms=1_000)
        self.store.prepare_resolution({"id": "user-1"}, 4, "merge")

        state = self.timer.state(now_ms=61_000, auto_finish=True)

        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["remainingMs"], 0)
        self.assertTrue(state["historyResolutionPending"])
        self.assertEqual(len(self.store.load()["pending"]), 1)

    def test_pending_resolution_status_uses_projected_selection(self) -> None:
        task = task_from_title("Pending selection")
        self.store.queue_task_operation("upsert", task, now_ms=1)
        self.store.set_selected_task_id(task["id"], now_ms=2)
        self.store.queue_task_operation("delete", task, now_ms=3)
        self.store.prepare_resolution({"id": "user-1"}, 4, "merge")

        state = self.timer.state()

        self.assertTrue(state["historyResolutionPending"])
        self.assertIsNone(self.timer.settings["selectedTaskId"])
        self.assertEqual(
            self.store.load()["settings"]["selectedTaskId"], task["id"]
        )
        self.assertEqual(
            [
                operation["taskId"]
                for operation in self.store.load()["pendingSelectedTasks"]
            ],
            [task["id"]],
        )

    def test_tui_duration_adjustment_queues_compacted_preference(self) -> None:
        self.store.set_user({"id": "user-1"})
        handle_key(self.timer, ord("+"))
        handle_key(self.timer, ord("+"))

        loaded = self.store.load()
        self.assertEqual(loaded["settings"]["durations"]["focus"], 27)
        self.assertEqual(loaded["settings"]["durationsMs"]["focus"], 27 * 60_000)
        self.assertEqual(len(loaded["pendingDurations"]), 1)
        self.assertEqual(loaded["pendingDurations"][0]["durationMs"], 27 * 60_000)
        rendered = "\n".join(
            build_lines(self.timer.state(now_ms=1_000), [], 80)
        )
        # Quiet sync (DESIGN §4): the queued change stays off the TUI screen.
        self.assertNotIn("pending sync", rendered)

    def test_duration_edit_does_not_change_active_timer_plan(self) -> None:
        self.timer.issue("start", now_ms=1_000)
        planned = self.timer.state(now_ms=1_000)["plannedDurationMs"]

        self.timer.adjust_duration(1)

        self.assertEqual(
            self.timer.state(now_ms=1_000)["plannedDurationMs"], planned
        )
        self.assertEqual(self.store.load()["settings"]["durations"]["focus"], 26)

    def test_tui_lines_include_timer_and_history(self) -> None:
        self.store.set_user({"id": "user-1"})
        self.timer.issue("start", minutes=1, now_ms=1_000)
        self.timer.issue("finish", now_ms=31_000)
        state = self.timer.state(now_ms=31_000)
        lines = build_lines(state, self.timer.retained_history(), 80)
        rendered = "\n".join(lines)
        self.assertIn("05:00", rendered)
        self.assertIn("SHORT BREAK", rendered)
        self.assertIn("Focus", rendered)
        # Quiet sync (DESIGN §4): the queued arrival carries no mark on screen.
        self.assertTrue(self.timer.retained_history()[0]["pending"])
        self.assertNotIn("pending sync", rendered)


if __name__ == "__main__":
    unittest.main()
