from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .core import PHASES
from .event_log_sync import EventLogSyncStore
from .storage_model import _default_shared_core
from .storage_projection_checkpoint import delete_projection_checkpoint

_EVENT_LOG_TABLES = (
    "event_log_meta",
    "event_log_synced",
    "event_log_pending",
    "event_log_displaced",
    "event_log_peers",
)

_LEGACY_QUEUE_TABLES = (
    "pending_commands",
    "pending_task_operations",
    "pending_duration_operations",
    "pending_auto_start_operations",
    "pending_selected_task_operations",
    "pending_task_plan_edits",
)

_PENDING_SYNC_DOMAINS = (
    "commands",
    "taskOperations",
    "durationOperations",
    "autoStartOperations",
    "selectedTaskOperations",
)


def _valid_int(value: Any) -> bool:
    return type(value) is int and 0 <= value < 2**53


def validate_v2_page(page: dict[str, Any], request: dict[str, Any]) -> None:
    if not isinstance(page, dict):
        raise ValueError("Invalid event log response.")
    log_epoch = page.get("logEpoch")
    base_seq = page.get("baseSeq")
    head_seq = page.get("headSeq")
    server_time_ms = page.get("serverTimeMs")
    has_more = page.get("hasMore")
    reset = page.get("reset")
    if (
        not _valid_int(log_epoch)
        or log_epoch == 0
        or not _valid_int(base_seq)
        or not _valid_int(head_seq)
        or base_seq > head_seq
        or not _valid_int(server_time_ms)
        or server_time_ms == 0
        or type(has_more) is not bool
        or type(reset) is not bool
        or reset != (log_epoch != request.get("expectedLogEpoch"))
    ):
        raise ValueError("Invalid event log cursor.")
    if reset and not _valid_int(page.get("originHead", 0)):
        raise ValueError("Invalid event log cursor.")
    after_seq = int(request.get("afterSeq", 0))
    has_snap = page.get("snapshot") is not None
    if not reset and (base_seq < after_seq or (base_seq > after_seq and not has_snap)):
        raise ValueError("Invalid event log cursor.")
    _validate_page_events_and_acks(page, request, base_seq, head_seq, has_more, has_snap)


def _validate_page_events_and_acks(
    page: dict[str, Any],
    request: dict[str, Any],
    base_seq: int,
    head_seq: int,
    has_more: bool,
    has_snap: bool,
) -> None:
    cursor = base_seq
    for event in page.get("events") or ():
        seq = event.get("seq") if isinstance(event, dict) else None
        if not _valid_int(seq) or seq == 0 or seq > head_seq:
            raise ValueError("Invalid event log sequence.")
        if seq <= cursor and not (has_snap and seq <= base_seq):
            raise ValueError("Invalid event log sequence.")
        cursor = max(cursor, seq)
    if has_more != (cursor < head_seq) or (has_more and cursor == base_seq):
        raise ValueError("Incomplete event log page.")
    pending = {ev["id"] for ev in (request.get("push") or ())}
    for ack in page.get("acks") or ():
        ack_id = ack.get("id") if isinstance(ack, dict) else None
        status = ack.get("status") if isinstance(ack, dict) else None
        if ack_id not in pending or status not in ("accepted", "duplicate", "rejected"):
            raise ValueError("Unexpected event receipt.")
        pending.remove(ack_id)
    if pending:
        raise ValueError("Missing event receipt.")


def clear_event_log_tables(connection: sqlite3.Connection) -> None:
    existing = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'event_log_%'"
        )
    }
    for table in _EVENT_LOG_TABLES:
        if table in existing:
            connection.execute(f"DELETE FROM {table}")


def _account_owner_id(user: Any) -> str | None:
    if not isinstance(user, dict):
        return None
    for key in ("accountIncarnation", "id"):
        value = user.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _pending_sync_is_empty(claim: Any) -> bool:
    if claim is None:
        return True
    if not isinstance(claim, dict):
        return False
    return all(not claim.get(domain) for domain in _PENDING_SYNC_DOMAINS)


class EventLogRuntime:
    """Bridges SQLite Store state and Core eventLog.reduce.v1 for Sync v2."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def _core_call(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        core = self._store._shared_core or _default_shared_core()
        return core.dispatch(operation, payload)

    def _log_store(self) -> EventLogSyncStore:
        return EventLogSyncStore(
            self._store.connection,
            self._store.device_id,
            self._core_call,
        )

    def cutover(self) -> dict[str, Any] | None:
        value = self._store.get_meta("eventLogCutover", None)
        return value if isinstance(value, dict) else None

    def is_active(self) -> bool:
        marker = self.cutover()
        return bool(marker and marker.get("active") is True)

    def has_pending(self) -> bool:
        marker = self.cutover()
        if not marker:
            return False
        if marker.get("active") is not True:
            return True
        return len(self._log_store().pending_events()) > 0

    def stream_cursor(self) -> tuple[int, int]:
        if not self.cutover():
            return (1, 0)
        meta = self._log_store()._meta()
        return (int(meta["log_epoch"]), int(meta["last_seq"]))

    def clear_locked(self) -> None:
        clear_event_log_tables(self._store.connection)
        self._store._set_meta("eventLogCutover", None)

    def begin_adoption(self, cutover_revision: int) -> None:
        if not _valid_int(cutover_revision):
            raise ValueError("Invalid cutover revision.")
        with self._store._immediate_transaction():
            marker = self.cutover()
            if marker and marker.get("active") is True:
                return
            snapshot = self._store.get_meta("snapshot", {})
            owner_id = _account_owner_id(snapshot.get("user") if isinstance(snapshot, dict) else None)
            self._assert_legacy_queues_drained_locked()
            self._store._set_meta("pendingSync", None)
            self._store._set_meta(
                "eventLogCutover",
                {"ownerId": owner_id, "revision": cutover_revision, "active": False},
            )

    def _assert_legacy_queues_drained_locked(self) -> None:
        claim = self._store.get_meta("pendingSync", None)
        if not _pending_sync_is_empty(claim):
            raise ValueError("Drain pending changes before cutover.")
        for table in _LEGACY_QUEUE_TABLES:
            count = self._store.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if count > 0:
                raise ValueError("Drain pending changes before cutover.")

    def build_sync_request(self) -> dict[str, Any]:
        marker = self.cutover()
        if not marker:
            raise ValueError("Event log cutover not started.")
        request = self._log_store().build_sync_request()
        if marker.get("active") is not True:
            revision = marker.get("revision")
            if not _valid_int(revision):
                raise ValueError("Missing cutover revision.")
            request["cutoverRevision"] = revision
        return request

    def apply_sync_response(
        self,
        response: dict[str, Any],
        request: dict[str, Any],
    ) -> dict[str, Any]:
        validate_v2_page(response, request)
        marker = self.cutover()
        if not marker:
            raise ValueError("Event log cutover not started.")
        was_active = marker.get("active") is True
        log_store = self._log_store()
        with self._store._immediate_transaction():
            outcome = log_store.apply_sync_response(response)
            has_more = bool(outcome["hasMore"])
            now_ms = int(response["serverTimeMs"])
            projection = log_store.reduce(now_ms)
            next_marker = dict(marker)
            if not has_more:
                next_marker["active"] = True
                next_marker.pop("revision", None)
            self._store._set_meta("eventLogCutover", next_marker)
            self._install_projection_locked(projection)
            pending_count = len(log_store.pending_events())
            log_epoch, last_seq = self.stream_cursor()
        return {
            "hasMore": has_more,
            "pendingCount": pending_count,
            "more": has_more or pending_count > 0,
            "rejected": outcome["rejected"],
            "activated": (not was_active) and (next_marker.get("active") is True),
            "logEpoch": log_epoch,
            "lastSeq": last_seq,
            "projection": projection,
        }

    def record_actions(
        self,
        actions: list[dict[str, Any]],
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        if not self.is_active():
            raise ValueError("Event log cutover incomplete.")
        if not actions:
            raise ValueError("No event log actions provided.")
        wall_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        log_store = self._log_store()
        with self._store._immediate_transaction():
            recorded = [log_store.record_local_action(action, wall_ms) for action in actions]
            projection = log_store.reduce(recorded[-1]["atMs"])
            outcomes = projection.get("outcomes") or {}
            for event in recorded:
                outcome = outcomes.get(event["id"])
                if not isinstance(outcome, dict) or outcome.get("status") != "applied":
                    reason = outcome.get("reason") if isinstance(outcome, dict) else None
                    raise ValueError(reason or "Event was not applied.")
            self._install_projection_locked(projection)
            return projection

    def _install_projection_locked(self, projection: dict[str, Any]) -> None:
        existing_snapshot = self._store.get_meta("snapshot", {})
        user = existing_snapshot.get("user") if isinstance(existing_snapshot, dict) else None
        tasks = list(projection.get("tasks") or [])
        durations_ms = self._durations_ms_from_projection(projection)
        auto_start = projection.get("autoStartBreaks") is True
        selected_task_id = projection.get("selectedTaskId")
        snapshot = {
            "revision": 0,
            "canonicalTimer": projection.get("canonicalTimer"),
            "history": list(projection.get("history") or []),
            "tasks": tasks,
            "knownTasks": tasks,
            "autoStartBreaks": auto_start,
            "selectedTaskId": selected_task_id,
            "user": user,
        }
        settings = self._store._normalize_settings(self._store.get_meta("settings", {}))
        settings["durationsMs"] = dict(durations_ms)
        settings["durations"] = {
            phase: max(1, int(ms) // 60_000) for phase, ms in durations_ms.items()
        }
        settings["autoStartBreaks"] = auto_start
        settings["selectedTaskId"] = selected_task_id
        self._store._set_meta("snapshot", snapshot)
        self._store._set_meta("settings", settings)
        self._store._set_meta("canonicalDurationsMs", dict(durations_ms))
        self._store._set_meta("pendingSync", None)
        self._install_task_plans_locked(projection.get("taskPlans") or [])
        delete_projection_checkpoint(self._store.connection)

    @staticmethod
    def _durations_ms_from_projection(projection: dict[str, Any]) -> dict[str, int]:
        raw = projection.get("durationsMs") or {}
        result: dict[str, int] = {}
        for phase, definition in PHASES.items():
            default_ms = int(definition["default_minutes"]) * 60_000
            value = raw.get(phase, default_ms)
            result[phase] = int(value) if isinstance(value, int) and value > 0 else default_ms
        return result

    def _install_task_plans_locked(self, plans: list[dict[str, Any]]) -> None:
        conn = self._store.connection
        conn.execute("DELETE FROM task_plans")
        conn.execute("DELETE FROM pending_task_plan_edits")
        for plan in plans:
            task_id = plan.get("taskId")
            if isinstance(task_id, str) and task_id:
                conn.execute(
                    "INSERT INTO task_plans(task_id, payload) VALUES (?, ?)",
                    (task_id, json.dumps(plan, separators=(",", ":"))),
                )
