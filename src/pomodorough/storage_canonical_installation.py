from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from copy import deepcopy
from typing import Any, Protocol

from .core import ACTIVE_STATUSES, PHASES, parse_timestamp_ms
from .shared_core import SharedCoreOperationError, plan_timer_completion_v1
from .storage_canonical_acknowledgements import superseded_finish_notices
from .storage_canonical_reconciliation import generated_break_day_bounds
from .storage_canonical_validation import (
    reports_canonical_head,
    response_canonical_head,
)
from .storage_model import (
    MAX_CLOCK_SKEW_MS,
    _default_shared_core,
    utc_timestamp,
)

_RESOLUTION_QUEUE_DELETIONS = (
    ("commands", "DELETE FROM pending_commands WHERE id = ?"),
    (
        "taskOperations",
        "DELETE FROM pending_task_operations WHERE id = ?",
    ),
    (
        "durationOperations",
        "DELETE FROM pending_duration_operations WHERE id = ?",
    ),
    (
        "autoStartOperations",
        "DELETE FROM pending_auto_start_operations WHERE id = ?",
    ),
    (
        "selectedTaskOperations",
        "DELETE FROM pending_selected_task_operations WHERE id = ?",
    ),
)


class CanonicalInstallationDependencies(Protocol):
    @property
    def connection(self) -> sqlite3.Connection: ...

    def _clock_sample_for_response(
        self,
        server_time_ms: int,
        request_physical_ms: int | None,
        received_physical_ms: int | None,
        request_monotonic_ms: int | None,
        received_monotonic_ms: int | None,
    ) -> tuple[dict[str, int] | None, dict[str, int] | None]: ...

    def _display_minutes(self, duration_ms: int) -> int: ...

    def _ensure_no_pending_resolution(self) -> None: ...

    def _immediate_transaction(self) -> Any: ...

    def _logical_clock(
        self, value: Any, *, allow_legacy_zero: bool = False
    ) -> tuple[int, int]: ...

    def _normalize_settings(self, settings: Any) -> dict[str, Any]: ...

    def _physical_time_ms(self, value: Any) -> int: ...

    def _preflight_pending_queues(
        self, *, require_clock_coverage: bool = True
    ) -> dict[str, list[dict[str, Any]]]: ...

    def _project_operation(
        self,
        settings: dict[str, Any],
        *,
        duration_operation: dict[str, Any] | None = None,
        auto_start_operation: dict[str, Any] | None = None,
        selected_task_operation: dict[str, Any] | None = None,
        command_operation: dict[str, Any] | None = None,
        task_operation: dict[str, Any] | None = None,
        now: str | None = None,
        base: dict[str, Any] | None = None,
        state: dict[str, Any] | None = None,
        pending_commands: list[dict[str, Any]] | None = None,
    ) -> Any: ...

    def _prune_command_physical_times(self) -> None: ...

    def _set_meta(self, key: str, value: Any) -> None: ...

    def _retire_delivery_proof(self, retired: dict[str, list[str]]) -> None: ...

    def _set_canonical_head(self, wall_ms: int, counter: int) -> None: ...

    def canonical_head(self) -> tuple[int, int] | None: ...

    def _project_canonical_with_pending(
        self,
        canonical: dict[str, Any],
        pending: dict[str, list[dict[str, Any]]],
        trusted_response_ms: int,
    ) -> Any: ...

    def _set_trusted_time_anchor(self, anchor: dict[str, int]) -> None: ...

    def get_meta(self, key: str, default: Any = None) -> Any: ...

    def pending_resolution(
        self, user_id: str | None = None
    ) -> dict[str, Any] | None: ...

    def pending_sync(self) -> dict[str, Any] | None: ...

    @property
    def device_id(self) -> str: ...

    def shared_core(self) -> Any: ...


class CanonicalInstallationHooks(Protocol):
    def _merged_install_clock(
        self,
        canonical: dict[str, Any],
        pending: dict[str, list[dict[str, Any]]],
        trusted_response_ms: int,
    ) -> tuple[int, int]: ...

    def _clear_stale_timer_ownership(
        self,
        canonical: dict[str, Any],
        pending: dict[str, list[dict[str, Any]]],
    ) -> None: ...

    def _install_projection(
        self,
        canonical: dict[str, Any],
        trusted_response_ms: int,
        expected: dict[str, Any] | None,
        safe_pending: dict[str, list[dict[str, Any]]] | None = None,
    ) -> Any: ...

    def _install_projected_settings(self, projection: Any) -> None: ...

    def _install_snapshot(
        self,
        canonical: dict[str, Any],
        user: dict[str, Any] | None,
        preserve_known_tasks: bool,
    ) -> None: ...

    def _validated_sync_response(
        self,
        response: dict[str, Any],
        request: dict[str, Any],
    ) -> dict[str, Any]: ...

    def _response_clock_context(
        self,
        canonical: dict[str, Any],
        request_physical_ms: int | None,
        received_physical_ms: int | None,
        request_monotonic_ms: int | None,
        received_monotonic_ms: int | None,
    ) -> tuple[dict[str, int] | None, dict[str, int] | None, int]: ...

    def _reconcile_selected_phase_advances(
        self,
        canonical: dict[str, Any],
        discarded_command_ids: set[str] | None = None,
    ) -> None: ...

    def _reconcile_unmaterialized_auto_break_triggers(
        self,
        canonical: dict[str, Any],
        discarded_command_ids: set[str] | None = None,
    ) -> None: ...

    def _apply_acknowledgements(
        self,
        canonical: dict[str, Any],
        *,
        delete: bool = True,
    ) -> list[str]: ...

    def _reconcile_with_shared_core(
        self,
        canonical: dict[str, Any],
        request: dict[str, Any],
    ) -> dict[str, Any]: ...

    def _install_canonical(
        self,
        canonical: dict[str, Any],
        user: dict[str, Any] | None,
        *,
        preserve_known_tasks: bool,
        clock_sample: dict[str, int] | None,
        trusted_response_ms: int,
        expected_projection: dict[str, Any] | None = None,
        safe_pending: dict[str, list[dict[str, Any]]] | None = None,
        canonical_head: tuple[int, int] | None = None,
    ) -> None: ...

    def _validated_pending_resolution_apply(
        self,
        pending: dict[str, Any],
        request_id: str | None,
    ) -> tuple[dict[str, Any], str, dict[str, list[str]]]: ...

    def _prepare_resolution_reconciliation(
        self,
        canonical: dict[str, Any],
        request: dict[str, Any],
        strategy: str,
        queue_ids: dict[str, list[str]],
    ) -> list[str]: ...

    def _clear_keep_remote_queues(self, queue_ids: dict[str, list[str]]) -> None: ...

    def _delete_resolution_queue_ids(self, queue_ids: dict[str, list[str]]) -> None: ...


def validated_pending_resolution_apply(
    pending: dict[str, Any],
    request_id: str | None,
) -> tuple[dict[str, Any], str, dict[str, list[str]]]:
    request = pending["request"]
    if request_id is not None and request.get("requestId") != request_id:
        raise ValueError("History resolution response matched a stale request.")
    strategy = request.get("strategy")
    if strategy not in {"keep_remote", "replace_remote", "merge"}:
        raise ValueError("Pending history resolution has an invalid strategy.")
    queue_ids = pending["queueIds"]
    request_ids = {
        key: [item.get("id") for item in request.get(key, [])] for key in queue_ids
    }
    if strategy == "keep_remote" and any(request_ids.values()):
        raise ValueError("Keep-remote resolution contains local operations.")
    if strategy != "keep_remote" and request_ids != queue_ids:
        raise ValueError(
            "Pending history resolution does not match captured queue IDs."
        )
    return request, strategy, queue_ids


class AtomicCanonicalInstaller:
    def __init__(
        self,
        dependencies: CanonicalInstallationDependencies,
        hooks: CanonicalInstallationHooks,
    ) -> None:
        self._dependencies = dependencies
        self._hooks = hooks

    def _delete_resolution_queue_ids(self, queue_ids: dict[str, list[str]]) -> None:
        for key, statement in _RESOLUTION_QUEUE_DELETIONS:
            if key not in queue_ids:
                continue
            self._dependencies.connection.executemany(
                statement, ((item_id,) for item_id in queue_ids[key])
            )

    def _install_canonical(
        self,
        canonical: dict[str, Any],
        user: dict[str, Any] | None,
        *,
        preserve_known_tasks: bool,
        clock_sample: dict[str, int] | None,
        trusted_response_ms: int,
        expected_projection: dict[str, Any] | None = None,
        safe_pending: dict[str, list[dict[str, Any]]] | None = None,
        canonical_head: tuple[int, int] | None = None,
    ) -> None:
        pending = self._dependencies._preflight_pending_queues(require_clock_coverage=False)
        merged_clock = self._hooks._merged_install_clock(
            canonical, pending, trusted_response_ms
        )
        self._hooks._clear_stale_timer_ownership(canonical, pending)
        projection = self._hooks._install_projection(
            canonical, trusted_response_ms, expected_projection, safe_pending
        )
        self._hooks._install_projected_settings(projection)
        self._hooks._install_snapshot(canonical, user, preserve_known_tasks)
        self._install_canonical_durations(canonical)
        self._dependencies._set_meta("autoStartLegacyDefaultUnknown", False)
        self._dependencies._set_meta(
            "hlc", {"wallMs": merged_clock[0], "counter": merged_clock[1]}
        )
        if canonical_head is None:
            canonical_head = response_canonical_head(canonical)
        self._dependencies._set_canonical_head(*canonical_head)
        if clock_sample is not None:
            self._dependencies._set_meta("serverClockSample", clock_sample)

    def _install_canonical_durations(self, canonical: dict[str, Any]) -> None:
        """Persist canonical duration base apart from optimistic settings.

        Already validated by _validated_sync_response. Written in the same
        install transaction as snapshot/head. Filtered reopen replays safe
        queues against this 25-minute base, not the optimistic 30. Matches
        workspace.project.v1 base persistence.
        """
        self._dependencies._set_meta(
            "canonicalDurationsMs", dict(canonical["durationsMs"])
        )

    def _clear_stale_timer_ownership(
        self,
        canonical: dict[str, Any],
        pending: dict[str, list[dict[str, Any]]],
    ) -> None:
        ownership = self._dependencies.get_meta("centralizedTimerOwnership")
        owned_timer_id = (
            ownership.get("timerId") if isinstance(ownership, dict) else None
        )
        canonical_timer = canonical["canonicalTimer"]
        retained_timer_ids = {
            operation.get("timerId")
            for operation in pending["commands"]
            if operation.get("type") == "start"
        }
        if (
            owned_timer_id is not None
            and (
                not isinstance(canonical_timer, dict)
                or canonical_timer.get("id") != owned_timer_id
            )
            and owned_timer_id not in retained_timer_ids
        ):
            self._dependencies._set_meta("centralizedTimerOwnership", None)

    def _merged_install_clock(
        self,
        canonical: dict[str, Any],
        pending: dict[str, list[dict[str, Any]]],
        trusted_response_ms: int,
    ) -> tuple[int, int]:
        now_ms = self._dependencies._physical_time_ms(trusted_response_ms)
        local_clock = self._dependencies._logical_clock(
            self._dependencies.get_meta("hlc", {"wallMs": 0, "counter": 0}),
            allow_legacy_zero=True,
        )
        server_clock = (
            canonical["serverHlcWallMs"],
            canonical["serverHlcCounter"],
        )
        retained_clocks = [
            (operation["hlcWallMs"], operation["hlcCounter"])
            for operations in (
                pending["commands"],
                pending["taskOperations"],
                pending["durationOperations"],
                pending["autoStartOperations"],
                pending["selectedTaskOperations"],
            )
            for operation in operations
            if operation["hlcWallMs"] > 0
        ]
        retained_clock = max(retained_clocks, default=(0, 0))
        if retained_clock[0] - now_ms > MAX_CLOCK_SKEW_MS:
            raise ValueError(
                "Retained pending operation exceeds the trusted-time limit."
            )
        candidates = [server_clock, retained_clock]
        local_wall = local_clock[0]
        if local_wall > 0 and local_wall - now_ms <= MAX_CLOCK_SKEW_MS:
            candidates.append(local_clock)
        return max(candidates)

    def _install_projection(
        self,
        canonical: dict[str, Any],
        trusted_response_ms: int,
        expected: dict[str, Any] | None,
        safe_pending: dict[str, list[dict[str, Any]]] | None = None,
    ) -> Any:
        # Replay at the server render time reconcile used. Receipt time
        # (trusted_response_ms) can fall past a timer completion that the
        # server had not yet observed; replaying there is legitimate skew,
        # not divergence.
        # trusted_response_ms is kept for the hooks signature.
        del trusted_response_ms
        if safe_pending is not None:
            projection = self._dependencies._project_canonical_with_pending(
                canonical, safe_pending, canonical["serverTimeMs"]
            )
        else:
            settings = self._dependencies._normalize_settings(
                self._dependencies.get_meta("settings", {}))
            projection_settings = deepcopy(settings)
            projection_settings["durationsMs"] = canonical["durationsMs"]
            projection = self._dependencies._project_operation(
                projection_settings,
                now=utc_timestamp(canonical["serverTimeMs"]),
                base=canonical,
            )
        actual = {
            "canonicalTimer": projection.canonical_timer,
            "history": projection.history,
            "tasks": projection.tasks,
            "durationsMs": projection.durations_ms,
            "autoStartBreaks": projection.auto_start_breaks,
            "selectedTaskId": projection.selected_task_id,
        }
        if expected is not None and actual != expected:
            raise ValueError(
                "Shared core reconciliation disagreed with projection replay."
            )
        return projection

    def _install_projected_settings(self, projection: Any) -> None:
        settings = self._dependencies._normalize_settings(self._dependencies.get_meta("settings", {}))
        projected_durations = projection.durations_ms
        settings["durationsMs"] = projected_durations
        settings["durations"] = {
            phase: self._dependencies._display_minutes(duration_ms)
            for phase, duration_ms in settings["durationsMs"].items()
        }
        settings["autoStartBreaks"] = projection.auto_start_breaks
        settings["selectedTaskId"] = projection.selected_task_id
        self._dependencies._set_meta("settings", settings)

    def _install_snapshot(
        self,
        canonical: dict[str, Any],
        user: dict[str, Any] | None,
        preserve_known_tasks: bool,
    ) -> None:
        previous = self._dependencies.get_meta("snapshot", {})
        known = (
            {
                task["id"]: task
                for task in previous.get("knownTasks", [])
                if task.get("id") and task.get("title")
            }
            if preserve_known_tasks
            else {}
        )
        for task in canonical["tasks"]:
            if task.get("id") and task.get("title"):
                known[task["id"]] = task
        self._dependencies._set_meta(
            "snapshot",
            {
                "revision": canonical["revision"],
                "canonicalTimer": canonical["canonicalTimer"],
                "history": canonical["history"],
                "tasks": canonical["tasks"],
                "knownTasks": sorted(
                    known.values(),
                    key=lambda item: (item["title"].casefold(), item["id"]),
                ),
                "autoStartBreaks": canonical["autoStartBreaks"],
                "selectedTaskId": canonical["selectedTaskId"],
                "user": user,
            },
        )

    def apply_sync(
        self,
        response: dict[str, Any],
        request: dict[str, Any],
        *,
        request_physical_ms: int | None = None,
        received_physical_ms: int | None = None,
        request_monotonic_ms: int | None = None,
        received_monotonic_ms: int | None = None,
    ) -> list[str]:
        with self._dependencies._immediate_transaction():
            self._dependencies._ensure_no_pending_resolution()
            claimed = self._dependencies.pending_sync()
            if claimed != request:
                raise ValueError(
                    "Sync response did not match an active normal sync claim."
                )
            previous = self._dependencies.get_meta("snapshot")
            canonical = self._hooks._validated_sync_response(response, request)
            clock_sample, clock_anchor, trusted_response_ms = (
                self._hooks._response_clock_context(
                    canonical,
                    request_physical_ms,
                    received_physical_ms,
                    request_monotonic_ms,
                    received_monotonic_ms,
                )
            )
            notices = self._finish_sync_install(
                canonical, request, previous, clock_sample, trusted_response_ms
            )
            if claimed is not None:
                self._dependencies._set_meta("pendingSync", None)
        if clock_anchor is not None:
            self._dependencies._set_trusted_time_anchor(clock_anchor)
        return notices

    def _finish_sync_install(
        self,
        canonical: dict[str, Any],
        request: dict[str, Any],
        previous: dict[str, Any],
        clock_sample: dict[str, int] | None,
        trusted_response_ms: int,
    ) -> list[str]:
        if canonical["revision"] < int(previous.get("revision", 0)):
            raise ValueError("Server response would regress canonical revision.")
        self._hooks._reconcile_selected_phase_advances(canonical)
        self._hooks._reconcile_unmaterialized_auto_break_triggers(canonical)
        notices = self._hooks._apply_acknowledgements(canonical, delete=False)
        notices.extend(superseded_finish_notices(canonical, request))
        reconciliation = self._hooks._reconcile_with_shared_core(canonical, request)
        self._hooks._install_canonical(
            canonical,
            previous.get("user"),
            preserve_known_tasks=True,
            clock_sample=clock_sample,
            trusted_response_ms=trusted_response_ms,
            expected_projection=reconciliation["projection"],
            safe_pending=reconciliation["projectionPending"],
            canonical_head=self._covering_head(canonical, previous),
        )
        self._advance_selected_phase_for_remote_finish(canonical, previous.get("history", []))
        self._dependencies._prune_command_physical_times()
        return notices

    def _covering_head(
        self, canonical: dict[str, Any], previous: dict[str, Any]
    ) -> tuple[int, int]:
        """Return the HLC bound that covers the installed canonical snapshot.

        A server that sends canonicalHlc* names the exact head, which never
        includes the server's clock (receiver rule). An older server sends
        only serverHlc*, its HLC at render time. An operation queued while
        that request was in flight is older than that stamp, so projection
        would hide it until the next sync acknowledged it: the user's Start
        blinks back to idle. When the revision did not move, the server
        reduced the same operations as before, so the stored bound still
        covers the snapshot, and the smaller of two covering bounds does too.
        """
        response_head = response_canonical_head(canonical)
        if reports_canonical_head(canonical):
            return response_head
        stored_head = self._dependencies.canonical_head()
        if stored_head is None or canonical["revision"] != int(previous.get("revision", 0)):
            return response_head
        return min(stored_head, response_head)

    def _has_active_canonical_timer(self, canonical: dict[str, Any]) -> bool:
        timer = canonical.get("canonicalTimer")
        return (
            isinstance(timer, dict) and timer.get("status") in ACTIVE_STATUSES
        )

    def _has_local_phase_advance(self) -> bool:
        return (
            self._dependencies.connection.execute(
                "SELECT 1 FROM pending_phase_advances LIMIT 1"
            ).fetchone()
            is not None
        )

    def _has_sendable_pending(self) -> bool:
        pending = self._dependencies._preflight_pending_queues(
            require_clock_coverage=False
        )
        return any(
            pending.get(key)
            for key in (
                "sendableCommands",
                "taskOperations",
                "durationOperations",
                "autoStartOperations",
                "selectedTaskOperations",
            )
        )

    @staticmethod
    def _completed_stamp(item: Any) -> tuple[int, str] | None:
        if not isinstance(item, dict):
            return None
        if item.get("status") != "completed":
            return None
        stamp = item.get("completedAt") or item.get("endedAt")
        if not isinstance(stamp, str):
            return None
        stamp_ms = parse_timestamp_ms(stamp)
        if stamp_ms is None:
            return None
        return stamp_ms, stamp

    @staticmethod
    def _source_from_item(item: dict[str, Any], stamp: str) -> dict[str, Any] | None:
        timer_id = item.get("timerId")
        phase = item.get("phase")
        if not isinstance(timer_id, str) or not timer_id:
            return None
        if not isinstance(phase, str) or phase not in PHASES:
            return None
        command_id = item.get("commandId")
        if not isinstance(command_id, str) or not command_id:
            command_id = timer_id
        return {
            "commandId": command_id,
            "timerId": timer_id,
            "phase": phase,
            "occurredAt": stamp,
        }

    def _latest_completed_source(
        self, history: Any, previous_history: Sequence[dict[str, Any]] = ()
    ) -> tuple[dict[str, Any], str, str] | None:
        if not isinstance(history, list) or not history:
            return None
        completed = []
        for item in history:
            located = self._completed_stamp(item)
            if located is None:
                continue
            stamp_ms, stamp = located
            source = self._source_from_item(item, stamp)
            if source is not None:
                completed.append((stamp_ms, source))
        if not completed:
            return None
        # Core timer::projected_history orders terminal time descending, then
        # timer ID ascending. Preserve that tie order, independent of wire order.
        completed.sort(key=lambda item: (-item[0], item[1]["timerId"]))
        newest_ms = completed[0][0]
        for stamp_ms, source in completed:
            if stamp_ms != newest_ms:
                break  # Older backfill is not a new current completion.
            if any(
                item.get("status") == "completed"
                and self._source_from_item(item, source["occurredAt"]) == source
                for item in previous_history
            ):
                continue
            day_start, day_end = generated_break_day_bounds(stamp_ms)
            return source, day_start, day_end
        return None

    def _remote_finish_selected_phase(
        self,
        canonical: dict[str, Any],
        source: dict[str, Any],
        day_start: str,
        day_end: str,
    ) -> str | None:
        history = canonical.get("history", [])
        if not isinstance(history, list):
            return None
        auto_start = bool(canonical.get("autoStartBreaks", False))
        try:
            device_id = self._dependencies.device_id
        except (AttributeError, TypeError, ValueError):
            return None
        if not isinstance(device_id, str) or not device_id:
            return None
        try:
            core = self._dependencies.shared_core()
        except (AttributeError, TypeError, ValueError):
            core = None
        if core is None:
            core = _default_shared_core()
        try:
            plan = plan_timer_completion_v1(
                core,
                {
                    "kind": "finishApplied",
                    "source": source,
                    "history": history,
                    "autoStartBreaks": auto_start,
                    "localDeviceId": device_id,
                    "ownership": None,
                    "dayStart": day_start,
                    "dayEnd": day_end,
                },
            )
        except (ValueError, SharedCoreOperationError):
            return None
        return plan.selected_phase

    def _advance_selected_phase_for_remote_finish(
        self, canonical: dict[str, Any], previous_history: Sequence[dict[str, Any]] = ()
    ) -> None:
        if self._has_active_canonical_timer(canonical):
            return
        if self._has_local_phase_advance():
            return
        if self._has_sendable_pending():
            return
        # The persisted pre-install history consumes identities across restart.
        # Resolution deliberately installs afresh, using the empty default.
        located = self._latest_completed_source(canonical.get("history"), previous_history)
        if located is None:
            return
        source, day_start, day_end = located
        settings = self._dependencies._normalize_settings(
            self._dependencies.get_meta("settings", {})
        )
        current = settings.get("selectedPhase")
        version = int(self._dependencies.get_meta("selectedPhaseVersion", 0))
        if current != source["phase"] and not self._phase_was_automatic(version):
            return
        derived = self._remote_finish_selected_phase(
            canonical, source, day_start, day_end
        )
        if derived is None or derived == current:
            return
        if derived not in PHASES:
            return
        settings["selectedPhase"] = derived
        self._dependencies._set_meta("settings", settings)
        self._dependencies._set_meta("automaticPhaseAdvance", {
            "timer_id": source["timerId"], "source_phase": source["phase"],
            "advanced_phase": derived,
            "selected_phase_version": version,
        })

    def _phase_was_automatic(self, version: int) -> bool:
        """True while nobody has picked a phase since the last automatic one."""
        advance = self._dependencies.get_meta("automaticPhaseAdvance", None)
        return (
            isinstance(advance, dict)
            and advance.get("selected_phase_version") == version
        )

    def apply_resolution(
        self,
        response: dict[str, Any],
        user: dict[str, Any],
        request_id: str | None = None,
        *,
        request_physical_ms: int | None = None,
        received_physical_ms: int | None = None,
        request_monotonic_ms: int | None = None,
        received_monotonic_ms: int | None = None,
    ) -> list[str]:
        user_id = user.get("id") if isinstance(user, dict) else None
        with self._dependencies._immediate_transaction():
            pending = self._dependencies.pending_resolution(user_id)
            if pending is None:
                raise ValueError("No matching history resolution is pending.")
            request, strategy, queue_ids = (
                self._hooks._validated_pending_resolution_apply(pending, request_id)
            )
            canonical = self._hooks._validated_sync_response(response, request)
            clock_sample, clock_anchor, trusted_response_ms = (
                self._hooks._response_clock_context(
                    canonical,
                    request_physical_ms,
                    received_physical_ms,
                    request_monotonic_ms,
                    received_monotonic_ms,
                )
            )
            notices = self._finish_resolution_install(
                canonical,
                request,
                strategy,
                queue_ids,
                user,
                clock_sample,
                trusted_response_ms,
            )
            self._dependencies._set_meta("pendingResolution", None)
        if clock_anchor is not None:
            self._dependencies._set_trusted_time_anchor(clock_anchor)
        return notices

    def _finish_resolution_install(
        self,
        canonical: dict[str, Any],
        request: dict[str, Any],
        strategy: str,
        queue_ids: dict[str, list[str]],
        user: dict[str, Any],
        clock_sample: dict[str, int] | None,
        trusted_response_ms: int,
    ) -> list[str]:
        notices = self._hooks._prepare_resolution_reconciliation(
            canonical, request, strategy, queue_ids
        )
        reconciliation = self._hooks._reconcile_with_shared_core(canonical, request)
        self._hooks._install_canonical(
            canonical,
            user,
            preserve_known_tasks=strategy != "keep_remote",
            clock_sample=clock_sample,
            trusted_response_ms=trusted_response_ms,
            expected_projection=reconciliation["projection"],
            safe_pending=reconciliation["projectionPending"],
        )
        self._advance_selected_phase_for_remote_finish(canonical)
        self._dependencies._prune_command_physical_times()
        return notices

    def _response_clock_context(
        self,
        canonical: dict[str, Any],
        request_physical_ms: int | None,
        received_physical_ms: int | None,
        request_monotonic_ms: int | None,
        received_monotonic_ms: int | None,
    ) -> tuple[dict[str, int] | None, dict[str, int] | None, int]:
        sample, anchor = self._dependencies._clock_sample_for_response(
            canonical["serverTimeMs"],
            request_physical_ms,
            received_physical_ms,
            request_monotonic_ms,
            received_monotonic_ms,
        )
        trusted_response_ms = (
            canonical["serverTimeMs"] if anchor is None else anchor["acquiredTrustedMs"]
        )
        return sample, anchor, trusted_response_ms

    def _prepare_resolution_reconciliation(
        self,
        canonical: dict[str, Any],
        request: dict[str, Any],
        strategy: str,
        queue_ids: dict[str, list[str]],
    ) -> list[str]:
        previous = self._dependencies.get_meta("snapshot", {})
        minimum_revision = max(
            int(previous.get("revision", 0)), int(request["expectedRevision"])
        )
        if canonical["revision"] < minimum_revision:
            raise ValueError("Server response would regress canonical revision.")
        discarded = set(queue_ids["commands"]) if strategy == "keep_remote" else None
        self._hooks._reconcile_selected_phase_advances(canonical, discarded)
        self._hooks._reconcile_unmaterialized_auto_break_triggers(canonical, discarded)
        notices = self._hooks._apply_acknowledgements(canonical, delete=False)
        if strategy != "keep_remote":
            notices.extend(superseded_finish_notices(canonical, request))
        if strategy == "keep_remote":
            self._hooks._clear_keep_remote_queues(queue_ids)
        return notices

    def _clear_keep_remote_queues(self, queue_ids: dict[str, list[str]]) -> None:
        self._hooks._delete_resolution_queue_ids(queue_ids)
        retired = dict(queue_ids)
        if "autoStartOperations" not in queue_ids:
            retired["autoStartOperations"] = self._pending_ids(
                "pending_auto_start_operations"
            )
            self._dependencies.connection.execute("DELETE FROM pending_auto_start_operations")
        if "selectedTaskOperations" not in queue_ids:
            retired["selectedTaskOperations"] = self._pending_ids(
                "pending_selected_task_operations"
            )
            self._dependencies.connection.execute(
                "DELETE FROM pending_selected_task_operations"
            )
        self._dependencies._retire_delivery_proof(retired)
        self._dependencies.connection.execute("DELETE FROM pending_auto_breaks")
        self._dependencies.connection.execute("DELETE FROM pending_auto_break_starts")
        self._dependencies.connection.execute("DELETE FROM task_plans")
        self._dependencies.connection.execute("DELETE FROM pending_task_plan_edits")
        self._dependencies._set_meta("taskPlansIncarnation", "")

    def _pending_ids(self, table: str) -> list[str]:
        return [
            str(row["id"])
            for row in self._dependencies.connection.execute(
                f"SELECT id FROM {table}"
            )
        ]
