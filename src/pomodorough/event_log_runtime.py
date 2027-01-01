from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from .core import PHASES, parse_timestamp_ms, task_from_title
from .event_log_scopes import EventLogScopes
from .event_log_sync import EventLogSyncStore, _normalize_response
from .sealed_history import DownloadedSegments, HeldSegments, SealedRows, segment_refs
from .selected_phase import advance_after_peer_finish, return_to_focus_after_peer_clear
from .storage_model import DELIVERY_QUEUE_DOMAINS, _default_shared_core
from .storage_projection_checkpoint import delete_projection_checkpoint
from .storage_replication_projection import GeneratedBreakPlanner

_MAX_SAFE_INT = 9_007_199_254_740_991

_LEGACY_QUEUE_TABLES = (
    "pending_commands",
    "pending_task_operations",
    "pending_duration_operations",
    "pending_auto_start_operations",
    "pending_selected_task_operations",
    "pending_task_plan_edits",
)

_AUXILIARY_QUEUE_TABLES = (
    "pending_auto_break_starts",
    "pending_phase_advances",
)

_SEED_STATE_KEYS = (
    "canonicalTimer",
    "history",
    "tasks",
    "durationsMs",
    "autoStartBreaks",
    "selectedTaskId",
)

_PENDING_SYNC_DOMAINS = (
    "commands",
    "taskOperations",
    "durationOperations",
    "autoStartOperations",
    "selectedTaskOperations",
)


def _command_row_to_action(
    cmd: dict[str, Any],
    depends_on: str | None,
    finish_timer_by_cmd_id: dict[str, str],
) -> dict[str, Any]:
    cmd_type = cmd["type"]
    if cmd_type == "start":
        action: dict[str, Any] = {
            "type": "timer.start",
            "timerId": cmd["timerId"],
            "phase": cmd["phase"],
            "plannedDurationMs": int(cmd["plannedDurationMs"]),
        }
        if cmd.get("taskId"):
            action["taskId"] = cmd["taskId"]
        if cmd.get("openEnded") is True:
            action["openEnded"] = True
        after_id = finish_timer_by_cmd_id.get(depends_on or "")
        if after_id:
            action["afterTimerId"] = after_id
        return action
    if cmd_type in ("pause", "resume", "cancel"):
        return {
            "type": f"timer.{cmd_type}",
            "timerId": cmd["timerId"],
            "observedElapsedMs": int(cmd["observedElapsedMs"]),
        }
    if cmd_type in ("finish", "clear"):
        return {"type": f"timer.{cmd_type}", "timerId": cmd["timerId"]}
    if cmd_type == "retarget":
        return {"type": "timer.retarget", "timerId": cmd["timerId"], "taskId": cmd.get("taskId")}
    raise ValueError(f"Unsupported timer command for event log: {cmd_type}")


def _task_row_to_action(op: dict[str, Any]) -> dict[str, Any]:
    op_type = op["type"]
    if op_type == "upsert":
        return {"type": "task.upsert", "taskId": op["taskId"], "title": op["title"]}
    if op_type == "delete":
        return {"type": "task.delete", "taskId": op["taskId"]}
    if op_type == "rename":
        new_id = task_from_title(op["title"])["id"]
        return {"type": "task.rename", "taskId": op["taskId"], "newTaskId": new_id, "title": op["title"]}
    raise ValueError(f"Unsupported task operation for event log: {op_type}")


def _collect_legacy_actions(
    connection: sqlite3.Connection,
) -> list[tuple[str | None, dict[str, Any]]]:
    actions: list[tuple[str | None, dict[str, Any]]] = []
    for row in connection.execute("SELECT payload FROM pending_task_operations ORDER BY rowid"):
        op = json.loads(row[0])
        actions.append((op.get("id"), _task_row_to_action(op)))
    for row in connection.execute("SELECT payload FROM pending_duration_operations ORDER BY rowid"):
        op = json.loads(row[0])
        actions.append((op.get("id"), {"type": "pref.duration", "phase": op["phase"], "durationMs": int(op["durationMs"])}))
    for row in connection.execute("SELECT payload FROM pending_auto_start_operations ORDER BY rowid"):
        op = json.loads(row[0])
        actions.append((op.get("id"), {"type": "pref.autoStart", "enabled": op["enabled"] is True}))
    for row in connection.execute("SELECT payload FROM pending_selected_task_operations ORDER BY rowid"):
        op = json.loads(row[0])
        actions.append((op.get("id"), {"type": "pref.selectedTask", "taskId": op.get("taskId")}))
    cmd_rows = [
        (json.loads(row[0]), row[1])
        for row in connection.execute(
            "SELECT payload, depends_on_command_id FROM pending_commands ORDER BY device_sequence, rowid"
        )
    ]
    finish_by_id = {
        str(cmd["id"]): str(cmd["timerId"])
        for cmd, _ in cmd_rows
        if cmd.get("type") == "finish" and cmd.get("id") and cmd.get("timerId")
    }
    for cmd, depends_on in cmd_rows:
        actions.append((cmd.get("id"), _command_row_to_action(cmd, depends_on, finish_by_id)))
    for row in connection.execute("SELECT payload FROM pending_task_plan_edits ORDER BY rowid"):
        plan = json.loads(row[0])
        actions.append((plan.get("editId"), {
            "type": "task.plan",
            "taskId": plan["taskId"],
            "day": plan.get("day"),
            "rank": int(plan["rank"]),
            "estimate": plan.get("estimate"),
        }))
    return actions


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
        if ack_id not in pending or status not in ("accepted", "duplicate", "rejected", "unverified_compacted"):
            raise ValueError("Unexpected event receipt.")
        pending.remove(ack_id)
    if pending:
        raise ValueError("Missing event receipt.")


def _account_owner_id(user: Any) -> str | None:
    if not isinstance(user, dict):
        return None
    for key in ("accountIncarnation", "id"):
        value = user.get(key)
        if isinstance(value, str) and value:
            return value
    return None


_UUID_V4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


def _normalize_plan_edit_id(plan: dict[str, Any]) -> dict[str, Any]:
    edit_id = plan.get("editId")
    if isinstance(edit_id, str) and _UUID_V4_RE.match(edit_id):
        return plan
    raw = str(edit_id or plan.get("taskId") or "")
    digest = bytearray(hashlib.sha256(raw.encode("utf-8")).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    updated = dict(plan)
    updated["editId"] = str(uuid.UUID(bytes=bytes(digest)))
    return updated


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
        self._sealed_rows = SealedRows()
        self._scopes = EventLogScopes(store.connection, store.get_meta, store._set_meta)

    def _core_call(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        core = self._store._shared_core or _default_shared_core()
        return core.dispatch(operation, payload)

    def _log_store(self) -> EventLogSyncStore:
        return EventLogSyncStore(
            self._store.connection,
            self._store.device_id,
            self._core_call,
            self._sealed_rows,
        )

    def cutover(self) -> dict[str, Any] | None:
        value = self._store.get_meta("eventLogCutover", None)
        if not isinstance(value, dict):
            return None
        # A room starts as a copy of the account's workspace, with its marker.
        if value.get("roomId") != self._store.active_iroh_room_id:
            return None
        return value

    def _account_cutover(self) -> dict[str, Any]:
        """The marker for a server exchange. A room's log has no server."""
        marker = self.cutover()
        if not marker or "roomId" in marker:
            raise ValueError("Event log cutover not started.")
        return marker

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
        self._scopes.clear_open_locked()
        self._store._set_meta("eventLogCutover", None)

    def discard_account_log_locked(self) -> None:
        self._scopes.discard_locked(None)

    def begin_adoption(
        self,
        cutover_revision: int,
        *,
        user: dict[str, Any] | None = None,
        require_clean_local: bool = False,
    ) -> None:
        if not _valid_int(cutover_revision):
            raise ValueError("Invalid cutover revision.")
        with self._store._immediate_transaction():
            marker = self.cutover()
            snapshot = self._store.get_meta("snapshot", {})
            existing_user = snapshot.get("user") if isinstance(snapshot, dict) else None
            existing_owner = _account_owner_id(existing_user) or (
                marker.get("ownerId") if isinstance(marker, dict) else None
            )
            target_owner = _account_owner_id(user) if user is not None else existing_owner
            if user is not None and existing_owner and target_owner and existing_owner != target_owner:
                raise ValueError("Sign out before switching accounts.")
            if marker and marker.get("active") is True:
                return
            self._assert_legacy_queues_drained_locked()
            if require_clean_local:
                self._assert_clean_local_workspace_locked(snapshot)
            if user is not None:
                next_snapshot = dict(snapshot) if isinstance(snapshot, dict) else {}
                next_snapshot["user"] = dict(user)
                self._store._set_meta("snapshot", next_snapshot)
            self._store._set_meta("pendingSync", None)
            self._store._set_meta(
                "eventLogCutover",
                {"ownerId": target_owner, "revision": cutover_revision, "active": False},
            )

    def _assert_clean_local_workspace_locked(self, snapshot: Any) -> None:
        if isinstance(snapshot, dict) and (
            snapshot.get("canonicalTimer") is not None
            or snapshot.get("history")
            or snapshot.get("tasks")
        ):
            raise ValueError("Drain pending changes before cutover.")
        plans = self._store.connection.execute("SELECT COUNT(*) FROM task_plans").fetchone()[0]
        if plans > 0:
            raise ValueError("Drain pending changes before cutover.")

    def _assert_legacy_queues_drained_locked(self) -> None:
        claim = self._store.get_meta("pendingSync", None)
        if not _pending_sync_is_empty(claim):
            raise ValueError("Drain pending changes before cutover.")
        for table in _LEGACY_QUEUE_TABLES:
            count = self._store.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if count > 0:
                raise ValueError("Drain pending changes before cutover.")

    def build_sync_request(self) -> dict[str, Any]:
        marker = self._account_cutover()
        log_store = self._log_store()
        want_fp = marker.get("active") is True and len(log_store.pending_events()) == 0
        request = log_store.build_sync_request(include_fingerprint=want_fp)
        staging = self._store.get_meta("eventLogHealingStaging", None)
        if isinstance(staging, dict):
            request["afterSeq"] = int(staging.get("lastSeq") or 0)
        if marker.get("active") is not True:
            revision = marker.get("revision")
            if not _valid_int(revision):
                raise ValueError("Missing cutover revision.")
            request["cutoverRevision"] = revision
        return request

    def held_segments(self) -> HeldSegments:
        log_store = self._log_store()
        return HeldSegments(log_store.sealed_history.held_ids(), self._refs_before_page(log_store))

    def _refs_before_page(self, log_store: EventLogSyncStore) -> dict[str, Any]:
        staging = self._store.get_meta("eventLogHealingStaging", None)
        if isinstance(staging, dict):
            return segment_refs(staging.get("snapshot"))
        return segment_refs(log_store.snapshot())

    def apply_sync_response(
        self,
        response: dict[str, Any],
        request: dict[str, Any],
        segments: DownloadedSegments | None = None,
    ) -> dict[str, Any]:
        validate_v2_page(response, request)
        marker = self._account_cutover()
        was_active = marker.get("active") is True
        log_store = self._log_store()
        with self._store._immediate_transaction():
            now_ms = int(response["serverTimeMs"])
            sample = self._calibrate_clock_locked(
                now_ms, segments.page_received_monotonic_ms if segments else None
            )
            log_store.sealed_history.store_for_page(
                response, self._refs_before_page(log_store), segments.bodies if segments else {}
            )
            outcome, healed = self._apply_page_locked(log_store, response)
            log_store.sealed_history.keep_only(
                {**segment_refs(log_store.snapshot()), **self._refs_before_page(log_store)}
            )
            has_more = bool(outcome["hasMore"])
            projection = log_store.reduce(now_ms)
            next_marker = dict(marker)
            if not has_more:
                next_marker["active"] = True
                next_marker.pop("revision", None)
            self._store._set_meta("eventLogCutover", next_marker)
            self._install_peer_projection_locked(projection)
            pending_count = len(log_store.pending_events())
            log_epoch, last_seq = self.stream_cursor()
        set_anchor = getattr(self._store, "_set_trusted_time_anchor", None)
        if sample is not None and callable(set_anchor):
            set_anchor(sample)
        return {
            "hasMore": has_more,
            "pendingCount": pending_count,
            "more": has_more or healed or bool(outcome.get("retrySuggested")) or pending_count > 0,
            "rejected": outcome["rejected"],
            "restampedCount": int(outcome.get("restampedCount") or 0),
            "divergence": outcome.get("fingerprintMismatch"),
            "deviceId": str(request.get("deviceId") or ""),
            "activated": (not was_active) and (next_marker.get("active") is True),
            "logEpoch": log_epoch,
            "lastSeq": last_seq,
            "projection": projection,
        }

    def _apply_page_locked(
        self,
        log_store: EventLogSyncStore,
        response: dict[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        response = self._page_keeping_own_session(response)
        staging = self._store.get_meta("eventLogHealingStaging", None)
        if isinstance(staging, dict):
            return self._apply_healing_page_locked(log_store, staging, response)
        outcome = log_store.apply_sync_response(response)
        healed = self._handle_divergence_locked(
            outcome.get("fingerprintMismatch"),
            bool(outcome["hasMore"]),
            has_fingerprint=bool(response.get("fingerprint")),
        )
        return outcome, healed

    def _page_keeping_own_session(self, response: dict[str, Any]) -> dict[str, Any]:
        """Folds nothing while a session this device started is running.

        A fold over later events stores the session as completed. This device could then no longer
        finish it. A later page folds the same events.
        """
        timer = self._shown_timer()
        if timer.get("status") == "running" and timer.get("startedByDeviceId") == self._store.device_id:
            return {**response, "compactedSeq": None}
        return response

    def _shown_timer(self) -> dict[str, Any]:
        return (self._store.get_meta("snapshot", {}) or {}).get("canonicalTimer") or {}

    def _apply_healing_page_locked(
        self,
        log_store: EventLogSyncStore,
        staging: dict[str, Any],
        response: dict[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        live_state = log_store._load_engine_state()
        staged_input = {
            **live_state,
            "lastSeq": int(staging.get("lastSeq") or 0),
            "snapshot": staging.get("snapshot"),
            "syncedEvents": dict(staging.get("syncedEvents") or {}),
        }
        out = self._core_call(
            "eventLog.engine.applySyncResponse.v1",
            {"state": staged_input, "response": _normalize_response(response, staged_input)},
        )
        next_state = out["state"]
        outcome = out["outcome"]
        log_store.archive_displaced(int(live_state["logEpoch"]), outcome.get("displaced") or ())
        has_more = bool(outcome.get("hasMore"))
        if not has_more:
            log_store._save_engine_state(next_state)
            self._store._set_meta("eventLogHealingStaging", None)
            still_healing = bool(outcome.get("fingerprintMismatch")) or not bool(response.get("fingerprint"))
            self._store._set_meta("eventLogDivergenceHealing", still_healing)
            return outcome, False
        staged_synced = dict(next_state.get("syncedEvents") or {})
        self._store._set_meta(
            "eventLogHealingStaging",
            {
                "lastSeq": int(next_state["lastSeq"]),
                "snapshot": next_state.get("snapshot"),
                "syncedEvents": staged_synced,
            },
        )
        merged_synced = dict(live_state["syncedEvents"])
        for eid in live_state["pendingEvents"]:
            if eid in staged_synced:
                merged_synced[eid] = staged_synced[eid]
        preserved = {
            **next_state,
            "lastSeq": live_state["lastSeq"],
            "snapshot": live_state["snapshot"],
            "syncedEvents": merged_synced,
        }
        log_store._save_engine_state(preserved)
        return outcome, True

    def _calibrate_clock_locked(
        self, server_time_ms: int, received_monotonic_ms: int | None = None
    ) -> dict[str, int] | None:
        physical_ms = int(time.time() * 1000)
        monotonic_ms = time.monotonic_ns() // 1_000_000
        if received_monotonic_ms is not None:
            server_time_ms += max(0, monotonic_ms - received_monotonic_ms)
        offset_ms = int(server_time_ms) - physical_ms
        if physical_ms < 1 or abs(offset_ms) > _MAX_SAFE_INT or server_time_ms > _MAX_SAFE_INT:
            return None
        sample = {
            "offsetMs": offset_ms,
            "uncertaintyMs": 0,
            "acquiredPhysicalMs": physical_ms,
            "acquiredMonotonicMs": monotonic_ms,
            "acquiredTrustedMs": int(server_time_ms),
        }
        self._store._set_meta("serverClockSample", sample)
        return sample

    def _handle_divergence_locked(
        self,
        divergence: Any,
        has_more: bool,
        *,
        has_fingerprint: bool = False,
    ) -> bool:
        if divergence and not self._store.get_meta("eventLogDivergenceHealing", False):
            # Keep confirmed snapshot/events intact while replacement catch-up stages.
            self._store._set_meta("eventLogLastDivergence", divergence)
            self._store._set_meta("eventLogDivergenceHealing", True)
            self._store._set_meta(
                "eventLogHealingStaging",
                {"lastSeq": 0, "snapshot": None, "syncedEvents": {}},
            )
            return True
        if not divergence and not has_more and has_fingerprint:
            self._store._set_meta("eventLogDivergenceHealing", False)
        return False

    def rejected_events(self) -> list[dict[str, Any]]:
        if not self.cutover():
            return []
        return self._log_store().rejected_events()

    def restore_rejected_edit(self, event_id: str) -> dict[str, Any]:
        now_ms = self._trusted_now_ms()
        with self._store._immediate_transaction():
            log_store = self._log_store()
            restored = log_store.restore_rejected_edit(event_id, now_ms)
            projection = log_store.reduce(restored["atMs"])
            self._install_projection_locked(projection)
            return restored

    def dismiss_rejected_edit(self, event_id: str) -> bool:
        with self._store._immediate_transaction():
            return self._log_store().dismiss_rejected_edit(event_id)

    def rotate_device_id(self, new_device_id: str) -> int:
        if (
            not isinstance(new_device_id, str)
            or not (1 <= len(new_device_id) <= 128)
            or new_device_id.strip() != new_device_id
            or new_device_id.startswith("mig-")
        ):
            raise ValueError("Invalid new deviceId.")
        with self._store._immediate_transaction():
            self._store._set_meta("deviceId", new_device_id)
            if not self.cutover():
                return 0
            log_store = self._log_store()
            rebased = log_store.rotate_device_id(new_device_id)
            if rebased > 0:
                projection = log_store.reduce(self._trusted_now_ms())
                self._install_projection_locked(projection)
            return rebased

    def _trusted_now_ms(self) -> int:
        trusted = getattr(self._store, "_trusted_now_ms", None)
        if callable(trusted):
            return int(trusted())
        return int(time.time() * 1000)

    def record_actions(
        self,
        actions: list[dict[str, Any]],
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        if not self.is_active():
            raise ValueError("Event log cutover incomplete.")
        if not actions:
            raise ValueError("No event log actions provided.")
        wall_ms = int(now_ms if now_ms is not None else self._trusted_now_ms())
        with self._store._immediate_transaction():
            return self._record_actions_locked([(None, action) for action in actions], wall_ms)

    def _record_actions_locked(
        self,
        actions: list[tuple[str | None, dict[str, Any]]],
        wall_ms: int,
    ) -> dict[str, Any]:
        log_store = self._log_store()
        recorded = [
            log_store.record_local_action(action, wall_ms, event_id=event_id)
            for event_id, action in actions
        ]
        # Core can date a late break back to the end of its focus.
        projection = log_store.reduce(max(wall_ms, recorded[-1]["atMs"]))
        outcomes = projection.get("outcomes") or {}
        for event in recorded:
            outcome = outcomes.get(event["id"])
            if not isinstance(outcome, dict) or outcome.get("status") != "applied":
                reason = outcome.get("reason") if isinstance(outcome, dict) else None
                raise ValueError(reason or "Event was not applied.")
        self._install_projection_locked(projection)
        last_action = actions[-1][1]
        if last_action.get("afterTimerId"):
            self._leave_ended_auto_break_locked(last_action["timerId"], projection)
        return projection

    def _leave_ended_auto_break_locked(
        self, timer_id: str, projection: dict[str, Any]
    ) -> None:
        """Selects focus after a break that ran out before the app was opened."""
        timer = projection.get("canonicalTimer") or {}
        if timer.get("id") != timer_id or timer.get("status") != "completed":
            return
        settings = self._store._normalize_settings(self._store.get_meta("settings", {}))
        settings["selectedPhase"] = "focus"
        self._store._set_meta("settings", settings)
        self._store._set_meta("automaticPhaseAdvance", None)

    def capture_local_mutation_locked(
        self, after_timer_ids: Mapping[str, str] | None = None
    ) -> None:
        """Moves the queued edits to the log.

        ``after_timer_ids`` names, by start command, the focus each break follows
        when the finish of that focus already left the queue.
        """
        marker = self.cutover()
        if marker is None:
            return
        if marker.get("active") is not True:
            raise ValueError("Event log cutover incomplete.")
        actions = _collect_legacy_actions(self._store.connection)
        if not actions:
            return
        for command_id, action in actions:
            if after_timer_ids and command_id in after_timer_ids:
                action["afterTimerId"] = after_timer_ids[command_id]
        self._clear_legacy_queues_locked()
        self._record_actions_locked(actions, self._trusted_now_ms())

    def _clear_legacy_queues_locked(self) -> None:
        for table in (*_LEGACY_QUEUE_TABLES, *_AUXILIARY_QUEUE_TABLES):
            self._store.connection.execute(f"DELETE FROM {table}")
        self._store._set_meta(
            "deliveryProof", {domain: [] for domain in DELIVERY_QUEUE_DOMAINS}
        )
        self._store._set_meta("commandPhysicalTimes", {})

    def start_room_log_locked(self, completions: Sequence[dict[str, Any]] = ()) -> None:
        """Moves the open room to its own log, from the state it shows now.

        The state includes the queued edits, so their queues are emptied.
        ``completions`` are the room's board marks, which live outside the store.
        """
        room_id = self._store.active_iroh_room_id
        if room_id is None:
            raise ValueError("No Iroh room is active.")
        if self.is_active():
            return
        snapshot = self._core_call(
            "eventLog.seedSnapshot.v1", {"state": self._room_seed_state(completions)}
        )["snapshot"]
        self._clear_legacy_queues_locked()
        self._open_empty_room_log_locked(room_id).install_seed(snapshot)
        self._install_projection_locked(self._room_projection())

    def join_room_log_locked(
        self,
        delta: dict[str, Any],
        completions: Sequence[dict[str, Any]],
        *,
        has_saved_state: bool,
    ) -> None:
        """Adds a peer's copy of the open room to this device's log of it.

        A room saved before its event log keeps its state. A new room starts empty.
        """
        room_id = self._store.active_iroh_room_id
        if room_id is None or delta.get("roomId") != room_id:
            raise ValueError("The peer's copy is of another room.")
        if not self.is_active():
            if has_saved_state:
                self.start_room_log_locked(completions)
            else:
                self._open_empty_room_log_locked(room_id)
        self._log_store().apply_iroh_delta(delta, self._trusted_now_ms())
        self._install_peer_projection_locked(self._room_projection())

    def _open_empty_room_log_locked(self, room_id: str) -> EventLogSyncStore:
        # A room opened by an older version still has the account's log in the tables.
        self._scopes.open_locked(room_id)
        self._scopes.clear_open_locked()
        self._store._set_meta(
            "eventLogCutover",
            {"ownerId": None, "revision": 0, "active": True, "roomId": room_id},
        )
        return self._log_store()

    def _room_projection(self) -> dict[str, Any]:
        log_store = self._log_store()
        snapshot = log_store.snapshot() or {}
        return log_store.reduce(
            max(self._trusted_now_ms(), int(snapshot.get("compactedAtMs") or 0))
        )

    def _room_seed_state(self, completions: Sequence[dict[str, Any]]) -> dict[str, Any]:
        genesis = self._room_genesis()
        rows = self._store.connection.execute("SELECT payload FROM task_plans ORDER BY task_id")
        return {
            **{key: genesis[key] for key in _SEED_STATE_KEYS},
            "taskPlans": [json.loads(row[0]) for row in rows],
            "taskCompletions": list(completions),
        }

    def _room_genesis(self) -> dict[str, Any]:
        """The room's state, with a session of this device open until it is finished.

        The room ends a session that ran out by the clock alone. The device that
        started it still has to finish it, start its break and announce its end.
        """
        genesis = self._store._projected_local_genesis()
        shown = genesis["canonicalTimer"] or {}
        ended = genesis["history"][0] if genesis["history"] else {}
        ended_ms = parse_timestamp_ms(ended.get("completedAt"))
        if shown.get("status") in ("running", "paused") or ended_ms is None:
            return genesis
        before_end = self._store._projected_local_genesis(ended_ms - 1)
        timer = before_end["canonicalTimer"] or {}
        ran_out = timer.get("status") == "running" and timer["id"] == ended["timerId"]
        own = timer.get("startedByDeviceId") == self._store.device_id
        return before_end if ran_out and own else genesis

    def task_completions(self) -> list[dict[str, Any]]:
        if not self.is_active():
            return []
        projection = self._log_store().reduce(self._trusted_now_ms())
        return list(projection.get("taskCompletions") or [])

    def install_current_projection(self) -> None:
        if not self.is_active():
            return
        with self._store._immediate_transaction():
            projection = self._log_store().reduce(self._trusted_now_ms())
            self._install_peer_projection_locked(projection)

    def _install_peer_projection_locked(self, projection: dict[str, Any]) -> None:
        """Installs a state that may hold a session a peer ended, and follows it."""
        shown = self._store.get_meta("snapshot", {})
        projection = self._install_projection_locked(projection)
        metadata = {
            "settings": self._store._normalize_settings(self._store.get_meta("settings", {})),
            "selectedPhaseVersion": self._store.get_meta("selectedPhaseVersion", 0),
            "automaticPhaseAdvance": self._store.get_meta("automaticPhaseAdvance", None),
        }
        planner = GeneratedBreakPlanner(lambda: self._store._shared_core)
        return_to_focus_after_peer_clear(
            planner, metadata, shown.get("canonicalTimer"), projection
        )
        advance_after_peer_finish(
            planner, metadata, projection, shown.get("history") or [], self._store.device_id
        )
        self._store._set_meta("settings", metadata["settings"])
        self._store._set_meta("automaticPhaseAdvance", metadata["automaticPhaseAdvance"])

    def _with_own_session_open(self, projection: dict[str, Any]) -> dict[str, Any]:
        """Shows a session this device started as running until it finishes it.

        The log shows a session that ran out as completed. The device that
        started it still has to finish it, start its break and announce its end.
        """
        timer = projection.get("canonicalTimer")
        if not isinstance(timer, dict) or timer.get("status") != "completed":
            return projection
        intent = timer.get("lastIntent") or {}
        set_going_ms = parse_timestamp_ms(intent.get("occurredAt"))
        if (
            timer.get("startedByDeviceId") != self._store.device_id
            or intent.get("type") not in ("start", "resume")
            or set_going_ms is None
        ):
            return projection
        # An automatic break that was over when it was recorded is already finished. After its focus
        # is folded into the snapshot, the log at the break's start would show it running again.
        shown = self._shown_timer()
        if shown.get("id") == timer.get("id") and shown.get("status") == "completed":
            return projection
        # A compaction may be later than the end, so its time must not count here.
        return self._log_store().reduce(set_going_ms)

    def _install_projection_locked(self, projection: dict[str, Any]) -> dict[str, Any]:
        """Stores the state the app shows, and returns it."""
        projection = self._with_own_session_open(projection)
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
        self._prune_auto_breaks_locked(projection)
        delete_projection_checkpoint(self._store.connection)
        return projection

    def _prune_auto_breaks_locked(self, projection: dict[str, Any]) -> None:
        conn = self._store.connection
        timer = projection.get("canonicalTimer")
        if (
            projection.get("autoStartBreaks") is True
            and isinstance(timer, dict)
            and timer.get("phase") == "focus"
            and timer.get("status") == "completed"
            and isinstance(timer.get("id"), str)
        ):
            conn.execute(
                "DELETE FROM pending_auto_breaks WHERE timer_id != ?",
                (timer["id"],),
            )
            return
        conn.execute("DELETE FROM pending_auto_breaks")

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
                normalized = _normalize_plan_edit_id(plan)
                conn.execute(
                    "INSERT INTO task_plans(task_id, payload) VALUES (?, ?)",
                    (task_id, json.dumps(normalized, separators=(",", ":"))),
                )
