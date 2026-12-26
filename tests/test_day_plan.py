from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from PySide6.QtWidgets import QApplication

from pomodorough.core import task_from_title
from pomodorough.network_session import TimedDocument
from pomodorough.storage import Store
from test_real_breaks import _window


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _upsert(store: Store, title: str, now_ms: int = 1_800_000_000_000) -> dict[str, str]:
    task = task_from_title(title)
    store.queue_task_operation("upsert", task, now_ms=now_ms)
    return task


class DayPlanStorageAndSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = Store(self.root / "store.db")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_plan_unplan_retains_cleared_day_null_and_estimate(self) -> None:
        taxes = _upsert(self.store, "Taxes")
        milk = _upsert(self.store, "Milk")
        tasks = [taxes, milk]
        self.store.apply_day_plan_action(
            {"type": "plan", "taskId": taxes["id"], "position": "first", "anchorTaskId": None},
            tasks=tasks,
            today="2026-12-23",
            now_ms=1_800_000_000_100,
        )
        self.store.apply_day_plan_action(
            {"type": "estimate", "taskId": taxes["id"], "estimate": 3},
            tasks=tasks,
            today="2026-12-23",
            now_ms=1_800_000_000_200,
        )
        unplanned = self.store.apply_day_plan_action(
            {"type": "unplan", "taskId": taxes["id"]},
            tasks=tasks,
            today="2026-12-23",
            now_ms=1_800_000_000_300,
        )
        self.assertEqual(unplanned.today, [])
        stored = {p["taskId"]: p for p in self.store.stored_task_plans()}
        self.assertIn(taxes["id"], stored)
        self.assertIsNone(stored[taxes["id"]]["day"])
        self.assertEqual(stored[taxes["id"]]["estimate"], 3)
        pending = self.store.pending_task_plan_edits()
        self.assertIsNone(pending[taxes["id"]]["day"])

    def test_rename_queues_both_edits_together(self) -> None:
        old = _upsert(self.store, "Draft")
        new = task_from_title("Publish")
        self.store.apply_day_plan_action(
            {"type": "plan", "taskId": old["id"], "position": "first", "anchorTaskId": None},
            tasks=[old],
            today="2026-12-23",
            now_ms=1_800_000_000_100,
        )
        self.store.queue_task_operation("upsert", new, now_ms=1_800_000_000_200)
        self.store.queue_task_rename(old, new, now_ms=1_800_000_000_201)
        result = self.store.apply_day_plan_action(
            {"type": "rename", "taskId": old["id"], "newTaskId": new["id"]},
            today="2026-12-23",
            now_ms=1_800_000_000_300,
        )
        self.assertEqual(len(result.edits), 2)
        pending = self.store.pending_task_plan_edits()
        self.assertIn(old["id"], pending)
        self.assertIn(new["id"], pending)
        self.assertIsNone(pending[old["id"]]["day"])
        self.assertEqual(pending[new["id"]]["day"], "2026-12-23")

    def test_adopt_runs_once_and_shared_plan_wins(self) -> None:
        a = _upsert(self.store, "Alpha")
        b = _upsert(self.store, "Beta")
        tasks = [a, b]
        # Pre-existing shared plan on Alpha
        self.store.apply_day_plan_action(
            {"type": "plan", "taskId": a["id"], "position": "first", "anchorTaskId": None},
            tasks=tasks,
            today="2026-12-23",
            now_ms=1_800_000_000_100,
        )
        self.store.apply_day_plan_action(
            {"type": "estimate", "taskId": a["id"], "estimate": 5},
            tasks=tasks,
            today="2026-12-23",
            now_ms=1_800_000_000_200,
        )
        adopted = self.store.adopt_local_day_plan(
            [b["id"], a["id"]],
            {a["id"]: 2, b["id"]: 4},
            tasks=tasks,
            today="2026-12-23",
            now_ms=1_800_000_000_300,
        )
        assert adopted is not None
        by_id = {p["taskId"]: p for p in adopted.plans}
        # Shared plan on Alpha (estimate 5) wins over adopted estimate 2!
        self.assertEqual(by_id[a["id"]]["estimate"], 5)
        self.assertEqual(by_id[b["id"]]["estimate"], 4)
        self.assertEqual(by_id[b["id"]]["day"], "2026-12-23")
        # Second adopt is a no-op.
        second = self.store.adopt_local_day_plan(
            [a["id"]], {a["id"]: 1}, tasks=tasks, today="2026-12-23"
        )
        self.assertIsNone(second)

    def test_batch_limits_to_256_server_known_tasks_and_merges_inflight_edits(self) -> None:
        incarnation = "a" * 64
        server_tasks = [_upsert(self.store, f"Task {i:03d}") for i in range(260)]
        local_only = _upsert(self.store, "Local only")
        all_tasks = [*server_tasks, local_only]
        for idx, task in enumerate(all_tasks):
            self.store.apply_day_plan_action(
                {"type": "plan", "taskId": task["id"], "position": "last", "anchorTaskId": None},
                tasks=all_tasks,
                today="2026-12-23",
                now_ms=1_800_000_000_000 + idx,
            )
        snapshot = {"accountIncarnation": incarnation, "tasks": server_tasks}
        batch = self.store.prepare_task_plan_batch(
            snapshot, local_task_ids={t["id"] for t in all_tasks}
        )
        assert batch is not None
        self.assertEqual(len(batch.changes), 256)
        self.assertNotIn(local_only["id"], batch.changes)

        # Simulate an in-flight local edit while the request was out.
        edited_task = server_tasks[0]
        self.store.apply_day_plan_action(
            {"type": "estimate", "taskId": edited_task["id"], "estimate": 7},
            tasks=all_tasks,
            today="2026-12-23",
            now_ms=1_800_000_010_000,
        )
        more = self.store.apply_task_plan_response(
            batch,
            {"plans": list(batch.changes.values())},
            now_ms=1_800_000_005_000,
        )
        self.assertTrue(more)
        pending = self.store.pending_task_plan_edits()
        # Local-only task stays queued; in-flight edited task stays queued with estimate 7.
        self.assertIn(local_only["id"], pending)
        self.assertIn(edited_task["id"], pending)
        self.assertEqual(pending[edited_task["id"]]["estimate"], 7)
        # Stored winner keeps estimate 7 via Core task.plans.v1 merge.
        stored = {p["taskId"]: p for p in self.store.stored_task_plans()}
        self.assertEqual(stored[edited_task["id"]]["estimate"], 7)

    def test_sync_gates_on_header_and_rooms_stay_local(self) -> None:
        _app()
        with _window(self.root / "win") as window:
            task = _upsert(window.store, "Taxes")
            window._load_state()
            window.store.apply_day_plan_action(
                {"type": "plan", "taskId": task["id"], "position": "first", "anchorTaskId": None},
                tasks=window.tasks,
                today="2026-12-23",
            )
            window.user = {"id": "user-1"}
            window.replication_mode = "centralized"
            window.cloud.exchange_task_plans = MagicMock()

            # Without X-Pomodorough-Task-Plans: 1 header -> do NOT send, keep queue!
            no_header = TimedDocument(
                {"accountIncarnation": "b" * 64, "tasks": [task]}, {}
            )
            no_header.supports_task_plans = False
            window._exchange_task_plans(no_header)
            window.cloud.exchange_task_plans.assert_not_called()
            self.assertEqual(window.store.pending_task_plan_count(), 1)

            # With header -> sends!
            with_header = TimedDocument(
                {"accountIncarnation": "b" * 64, "tasks": [task]}, {}
            )
            with_header.supports_task_plans = True
            window._exchange_task_plans(with_header)
            window.cloud.exchange_task_plans.assert_called_once()

            # In Iroh room mode -> never sends!
            window.cloud.exchange_task_plans.reset_mock()
            window.replication_mode = "iroh"
            window._exchange_task_plans(with_header)
            window.cloud.exchange_task_plans.assert_not_called()

    def test_keep_remote_and_workspace_switching_isolate_day_plans(self) -> None:
        task = _upsert(self.store, "Taxes")
        self.store.apply_day_plan_action(
            {"type": "plan", "taskId": task["id"], "position": "first", "anchorTaskId": None},
            tasks=[task],
            today="2026-12-23",
        )
        self.assertEqual(self.store.pending_task_plan_count(), 1)
        captured = self.store._workspace_storage.capture()
        self.assertEqual(len(captured["tables"]["task_plans"]), 1)
        self.assertEqual(len(captured["tables"]["pending_task_plan_edits"]), 1)

        # keep_remote clears local offline plans and pending edits.
        self.store._canonical_storage._clear_keep_remote_queues(
            {"commands": [], "taskOperations": [], "durationOperations": []}
        )
        self.assertEqual(self.store.stored_task_plans(), [])
        self.assertEqual(self.store.pending_task_plan_edits(), {})

        # Restoring saved workspace restores centralized plans; without_account clears them.
        self.store._workspace_storage.restore(captured)
        self.assertEqual(len(self.store.stored_task_plans()), 1)
        self.assertEqual(self.store.pending_task_plan_count(), 1)
        cleared = self.store._workspace_storage.without_account(captured, preserve_domain=False)
        self.assertEqual(cleared["tables"]["task_plans"], [])
        self.assertEqual(cleared["tables"]["pending_task_plan_edits"], [])
        self.assertEqual(cleared["metadata"]["taskPlansIncarnation"], "")


if __name__ == "__main__":
    unittest.main()
