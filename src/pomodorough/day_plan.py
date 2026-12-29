"""Day plan persistence and Core-backed merging (DESIGN §9, DAY_PLAN.md)."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from .shared_core import (
    DayPlanResult,
    SharedCoreDispatcher,
    SharedCoreOperationError,
    task_plan_day_v1,
    task_plans_v1,
)
from .storage_model import _default_shared_core

_MAX_BATCH_EDITS = 256
_INCARNATION_RE = re.compile(r"^[0-9a-f]{64}$")


def local_today_iso(now_ms: int | None = None) -> str:
    if now_ms is None:
        return datetime.now().astimezone().date().isoformat()
    utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=now_ms)
    try:
        return utc.astimezone().date().isoformat()
    except (OSError, OverflowError, ValueError):
        return utc.date().isoformat()


def _plan_tasks_payload(
    tasks: Iterable[Mapping[str, Any]], done_ids: set[str] | frozenset[str]
) -> list[dict[str, Any]]:
    done_lower = {item.lower() for item in done_ids}
    seen: set[str] = set()
    payload: list[dict[str, Any]] = []
    for task in tasks:
        task_id = task.get("id")
        if not isinstance(task_id, str) or not task_id or task_id in seen:
            continue
        seen.add(task_id)
        payload.append({"id": task_id, "done": task_id.lower() in done_lower})
    return payload


@dataclass(frozen=True)
class PlanBatch:
    incarnation: str
    tasks: frozenset[str]
    changes: dict[str, dict[str, Any]]


class DayPlanStorage:
    """Stores task plans and pending edits in SQLite alongside task operations."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        read_meta: Callable[[str, Any], Any],
        write_meta: Callable[[str, Any], None],
        shared_core: Callable[[], SharedCoreDispatcher | None],
        immediate_transaction: Callable[[], AbstractContextManager[None]],
    ) -> None:
        self._connection = connection
        self._read_meta = read_meta
        self._write_meta = write_meta
        self._shared_core = shared_core
        self._immediate_transaction = immediate_transaction

    def _core(self) -> SharedCoreDispatcher:
        return self._shared_core() or _default_shared_core()

    def load_plans(self) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT payload FROM task_plans ORDER BY task_id"
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def load_pending_edits(self) -> dict[str, dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT task_id, payload FROM pending_task_plan_edits ORDER BY task_id"
        ).fetchall()
        return {str(row["task_id"]): json.loads(row["payload"]) for row in rows}

    def pending_count(self) -> int:
        row = self._connection.execute(
            "SELECT COUNT(*) AS count FROM pending_task_plan_edits"
        ).fetchone()
        return int(row["count"]) if row is not None else 0

    def day_plan(
        self,
        tasks: Iterable[Mapping[str, Any]],
        done_ids: set[str] | frozenset[str],
        *,
        today: str | None = None,
    ) -> DayPlanResult:
        try:
            return task_plan_day_v1(
                self._core(),
                today=today or local_today_iso(),
                tasks=_plan_tasks_payload(tasks, done_ids),
                plans=self.load_plans(),
                change=None,
            )
        except SharedCoreOperationError as error:
            raise ValueError(str(error)) from error

    def apply_action(
        self,
        action: dict[str, Any],
        *,
        tasks_provider: Callable[[], Iterable[Mapping[str, Any]]],
        done_ids: set[str] | frozenset[str],
        today: str | None = None,
        now_ms: int | None = None,
        change_id: str | None = None,
        before_plan: Callable[[], None] | None = None,
        after_plan: Callable[[], None] | None = None,
    ) -> DayPlanResult:
        stamp = int(time.time() * 1000) if now_ms is None else now_ms
        day = today or local_today_iso(stamp)
        with self._immediate_transaction():
            if before_plan is not None:
                before_plan()
            result = self._run_plan_action_locked(
                action,
                tasks=tasks_provider(),
                done_ids=done_ids,
                today=day,
                now_ms=stamp,
                change_id=change_id or str(uuid4()),
            )
            if after_plan is not None:
                after_plan()
        return result

    def _run_plan_action_locked(
        self,
        action: dict[str, Any],
        *,
        tasks: Iterable[Mapping[str, Any]],
        done_ids: set[str] | frozenset[str],
        today: str,
        now_ms: int,
        change_id: str,
    ) -> DayPlanResult:
        try:
            result = task_plan_day_v1(
                self._core(),
                today=today,
                tasks=_plan_tasks_payload(tasks, done_ids),
                plans=self.load_plans(),
                change={"changeId": change_id, "nowMs": now_ms, "action": action},
            )
        except SharedCoreOperationError as error:
            raise ValueError(str(error)) from error
        self._store_plans_locked(result.plans)
        self._queue_edits_locked(result.edits)
        return result

    def adopt_local_board(
        self,
        planned_ids: list[str],
        estimates: dict[str, int],
        *,
        tasks: Iterable[Mapping[str, Any]],
        done_ids: set[str] | frozenset[str],
        today: str | None = None,
        now_ms: int | None = None,
        after_plan: Callable[[], None] | None = None,
    ) -> DayPlanResult | None:
        if self._read_meta("taskPlansAdopted", False):
            return None
        stamp = int(time.time() * 1000) if now_ms is None else now_ms
        day = today or local_today_iso(stamp)
        task_list = list(tasks)
        valid_ids = {str(task["id"]) for task in task_list if task.get("id")}
        clean_planned = [tid for tid in planned_ids if tid in valid_ids]
        clean_estimates = [
            {"taskId": tid, "estimate": max(1, min(12, int(est)))}
            for tid, est in estimates.items()
            if tid in valid_ids and isinstance(est, int) and est >= 1
        ]
        with self._immediate_transaction():
            if self._read_meta("taskPlansAdopted", False):
                return None
            result = self._run_plan_action_locked(
                {"type": "adopt", "planned": clean_planned, "estimates": clean_estimates},
                tasks=task_list,
                done_ids=done_ids,
                today=day,
                now_ms=stamp,
                change_id=str(uuid4()),
            )
            self._write_meta("taskPlansAdopted", True)
            if after_plan is not None:
                after_plan()
        return result

    def prepare_batch(
        self,
        snapshot: dict[str, Any],
        *,
        local_task_ids: set[str] | frozenset[str] = frozenset(),
    ) -> PlanBatch | None:
        incarnation = snapshot.get("accountIncarnation")
        if not isinstance(incarnation, str) or not _INCARNATION_RE.fullmatch(incarnation):
            return None
        with self._immediate_transaction():
            current = self._read_meta("taskPlansIncarnation", "")
            if current != incarnation:
                if current:
                    self.clear_all_locked()
                self._write_meta("taskPlansIncarnation", incarnation)
            server_tasks = frozenset(
                str(task["id"])
                for task in snapshot.get("tasks", [])
                if isinstance(task, dict) and isinstance(task.get("id"), str) and task["id"]
            )
            self._prune_orphaned_edits_locked(server_tasks | set(local_task_ids))
            pending = self.load_pending_edits()
            sendable_keys = sorted(set(pending) & server_tasks)[:_MAX_BATCH_EDITS]
            changes = {key: pending[key] for key in sendable_keys}
        return PlanBatch(incarnation, server_tasks, changes)

    def apply_response(
        self,
        batch: PlanBatch,
        response: dict[str, Any],
        *,
        now_ms: int | None = None,
    ) -> bool:
        if not isinstance(response, dict) or not isinstance(response.get("plans"), list):
            raise ValueError("Invalid task plans response.")
        server_plans = response["plans"]
        stamp = int(time.time() * 1000) if now_ms is None else now_ms
        with self._immediate_transaction():
            if self._read_meta("taskPlansIncarnation", "") != batch.incarnation:
                return False
            pending = self.load_pending_edits()
            still_queued = self._unacknowledged_edits(batch, pending)
            all_ids = sorted(
                set(batch.tasks)
                | {str(p["taskId"]) for p in server_plans if isinstance(p, dict) and p.get("taskId")}
                | set(still_queued)
            )
            merged = self._merge_with_core(all_ids, server_plans, still_queued, stamp)
            self._replace_plans_for_tasks_locked(batch.tasks, merged)
            self._replace_pending_edits_locked(still_queued)
            remaining = set(still_queued) & batch.tasks
        return bool(remaining)

    def _merge_with_core(
        self,
        task_ids: list[str],
        server_plans: list[dict[str, Any]],
        still_queued: dict[str, dict[str, Any]],
        now_ms: int,
    ) -> list[dict[str, Any]]:
        if not task_ids:
            return []
        queued_list = list(still_queued.values())
        latest_edit_ms = max(
            (
                int(item["updatedAtMs"])
                for item in (*server_plans, *queued_list)
                if isinstance(item, dict) and type(item.get("updatedAtMs")) is int
            ),
            default=now_ms,
        )
        merge_now_ms = max(now_ms, latest_edit_ms)
        merged = list(server_plans)
        for offset in range(0, max(1, len(queued_list)), _MAX_BATCH_EDITS):
            chunk = queued_list[offset : offset + _MAX_BATCH_EDITS]
            try:
                merged = task_plans_v1(
                    self._core(),
                    task_ids=task_ids,
                    plans=merged,
                    changes=chunk,
                    now_ms=merge_now_ms,
                )
            except SharedCoreOperationError as error:
                raise ValueError(str(error)) from error
        return merged

    @staticmethod
    def _unacknowledged_edits(
        batch: PlanBatch, pending: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        kept: dict[str, dict[str, Any]] = {}
        for task_id, edit in pending.items():
            if task_id not in batch.changes or edit != batch.changes[task_id]:
                kept[task_id] = edit
        return kept

    def _store_plans_locked(self, plans: list[dict[str, Any]]) -> None:
        for plan in plans:
            task_id = str(plan["taskId"])
            self._connection.execute(
                "INSERT INTO task_plans(task_id, payload) VALUES (?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET payload = excluded.payload",
                (task_id, json.dumps(plan, separators=(",", ":"))),
            )

    def _replace_plans_for_tasks_locked(
        self, server_tasks: frozenset[str], merged: list[dict[str, Any]]
    ) -> None:
        merged_ids = {str(plan["taskId"]) for plan in merged}
        for task_id in server_tasks - merged_ids:
            self._connection.execute(
                "DELETE FROM task_plans WHERE task_id = ?", (task_id,)
            )
        self._store_plans_locked(merged)

    def _queue_edits_locked(self, edits: list[dict[str, Any]]) -> None:
        for edit in edits:
            task_id = str(edit["taskId"])
            self._connection.execute(
                "INSERT INTO pending_task_plan_edits(task_id, payload) VALUES (?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET payload = excluded.payload",
                (task_id, json.dumps(edit, separators=(",", ":"))),
            )

    def _replace_pending_edits_locked(
        self, pending: dict[str, dict[str, Any]]
    ) -> None:
        self._connection.execute("DELETE FROM pending_task_plan_edits")
        self._queue_edits_locked(list(pending.values()))

    def _prune_orphaned_edits_locked(self, known_task_ids: set[str]) -> None:
        pending = self.load_pending_edits()
        for task_id in list(pending):
            if task_id not in known_task_ids:
                self._connection.execute(
                    "DELETE FROM pending_task_plan_edits WHERE task_id = ?",
                    (task_id,),
                )

    def clear_all_locked(self) -> None:
        self._connection.execute("DELETE FROM task_plans")
        self._connection.execute("DELETE FROM pending_task_plan_edits")
        self._write_meta("taskPlansIncarnation", "")


def adopt_legacy_board_plan(
    store: Any,
    preferences: Any,
    tasks: Iterable[Mapping[str, Any]],
    done_ids: set[str] | frozenset[str],
    *,
    today: str | None = None,
) -> DayPlanResult | None:
    """One-time adoption of legacy task_board.ini pins, order, and estimates."""
    if store.get_meta("taskPlansAdopted", False):
        return None
    task_list = list(tasks)
    if not task_list:
        return None
    raw_order = preferences.value("order", [], type=list) or []
    order = [str(item) for item in raw_order if isinstance(item, str) and item]
    pin_date = preferences.value("pinDate")
    today_iso = today or local_today_iso()
    raw_pins = (
        preferences.value("pins", [], type=list) or []
        if pin_date == today_iso
        else []
    )
    pins = {str(item) for item in raw_pins if isinstance(item, str) and item}
    planned = [tid for tid in order if tid in pins]
    planned.extend(sorted(pins - set(planned)))
    estimates: dict[str, int] = {}
    for task in task_list:
        tid = str(task.get("id") or "")
        if not tid:
            continue
        raw_est = preferences.value(f"estimates/{tid}", 0)
        try:
            est = int(raw_est)
        except (TypeError, ValueError):
            est = 0
        if 1 <= est <= 12:
            estimates[tid] = est
    return store.adopt_local_day_plan(
        planned, estimates, tasks=task_list, done_ids=done_ids, today=today_iso
    )
