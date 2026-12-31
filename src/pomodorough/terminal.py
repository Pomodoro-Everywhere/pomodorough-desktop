from __future__ import annotations

import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from .core import (
    ACTIVE_STATUSES,
    BREAK_PHASES,
    PHASES,
    TERMINAL_STATUSES,
    elapsed_ms,
    empty_timer,
    flow_lap_progress,
    format_flow_overtime,
    format_remaining,
    in_flow_overtime,
    is_open_ended,
    timer_for_display,
)
from .day_plan import local_today_iso
from .localization import Strings
from .shared_core import StartParseResult
from .storage import Store
from .storage_completion import presented_timer
from .storage_model import _default_shared_core
from .sync_route import sync_route_active
from .typed_start import (
    next_break_phase_for,
    parse_start_text,
    preview_start_result,
)

PHASE_ALIASES = {
    "focus": "focus",
    "short": "short_break",
    "short-break": "short_break",
    "short_break": "short_break",
    "long": "long_break",
    "long-break": "long_break",
    "long_break": "long_break",
}


class InvalidAction(ValueError):
    pass


def normalize_phase(value: str, strings: Strings | None = None) -> str:
    try:
        return PHASE_ALIASES[value.lower()]
    except KeyError as error:
        strings = strings or Strings()
        raise InvalidAction(strings.text("error.unknown_phase", value=value)) from error


class LocalTimer:
    """Terminal-facing timer operations backed by the shared local store."""

    def __init__(self, store: Store, *, strings: Strings | None = None) -> None:
        self.store = store
        self.strings = strings or Strings()
        self.settings: dict[str, Any] = {}
        self.timer: dict[str, Any] | None = None
        self.board_timer_id: str | None = None
        self.history: list[dict[str, Any]] = []
        self.tasks: list[dict[str, Any]] = []
        self.known_tasks: dict[str, dict[str, Any]] = {}
        self.pending: list[dict[str, Any]] = []
        self.pending_durations: list[dict[str, Any]] = []
        self.pending_auto_starts: list[dict[str, Any]] = []
        self.resolution_pending = False
        self.sync_route_active = False
        self.reload()

    def reload(self, *, now_ms: int | None = None) -> None:
        if now_ms is None:
            physical_now_ms = int(time.time() * 1_000)
            now_ms = self.store.effective_timer_now_ms(
                self.timer,
                physical_ms=physical_now_ms,
            )
        self.shown_at_ms = now_ms
        state = self.store.load(projection=True)
        projection = self.store.timer_action_projection(state, now_ms)
        self.settings = self.store.projected_settings(state, projection)
        snapshot = state["snapshot"]
        self.pending = state["pending"]
        self.pending_durations = state["pendingDurations"]
        self.pending_auto_starts = state["pendingAutoStarts"]
        self.resolution_pending = state["pendingResolution"] is not None
        # The terminal has no cloud session. The stored account stands for
        # one, and so does an account whose history still waits for resolution.
        self.sync_route_active = sync_route_active(
            self.store.replication_mode,
            signed_in=snapshot.get("user") is not None or self.resolution_pending,
        )
        self.tasks = projection.tasks
        self.known_tasks = {
            task["id"]: task
            for task in snapshot.get("knownTasks", [])
            if task.get("id") and task.get("title")
        }
        for task in self.tasks:
            self.known_tasks[task["id"]] = task
        self.timer = projection.canonical_timer
        # A skip clears the ended timer even after history hides it here.
        pending = state.get("projectionPending", state["pending"])
        self.board_timer_id = (
            presented_timer(projection, snapshot, pending) or {}
        ).get("id")
        self.history = self.store.projected_history(projection, state)

    @property
    def selected_phase(self) -> str:
        phase = self.settings.get("selectedPhase", "focus")
        return phase if phase in PHASES else "focus"

    def current_timer(self) -> dict[str, Any]:
        phase = self.selected_phase
        duration_ms = int(self.settings["durationsMs"][phase])
        return self.timer or empty_timer(phase, duration_ms)

    def state(
        self, now_ms: int | None = None, auto_finish: bool = False
    ) -> dict[str, Any]:
        supplied_now_ms, physical_now_ms, projection_now_ms = self._state_clock(
            now_ms
        )
        self.reload(now_ms=projection_now_ms)
        self._process_pending_auto_break(
            supplied_now_ms,
            physical_now_ms,
            projection_now_ms,
        )
        timer = self.current_timer()
        status = timer.get("status", "idle")
        display_phase = self._display_phase(timer, status, projection_now_ms)
        display_durations = dict(self.settings["durationsMs"])
        if display_phase in BREAK_PHASES and status in {"idle", "completed"}:
            display_durations[display_phase] = self.store.break_length_ms(
                display_phase, display_durations, self.history
            )
        display_timer = timer_for_display(
            timer,
            display_phase,
            display_durations,
        )
        if status == "idle" and display_phase in BREAK_PHASES:
            display_timer = {
                **display_timer,
                "plannedDurationMs": display_durations[display_phase],
            }
        canonical_elapsed = elapsed_ms(timer, projection_now_ms)
        if status == "cancelled":
            canonical_elapsed = 0
        canonical_planned = max(1, int(timer["plannedDurationMs"]))
        completed_state = self._finish_completed_timer(
            timer,
            projection_now_ms,
            auto_finish,
        )
        if completed_state is not None:
            return completed_state
        return self._state_document(
            timer,
            display_timer,
            projection_now_ms,
            canonical_elapsed,
            canonical_planned,
        )

    def _state_clock(self, now_ms: int | None) -> tuple[bool, int, int]:
        supplied_now_ms = now_ms is not None
        physical_now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        projection_now_ms = (
            physical_now_ms
            if supplied_now_ms
            else self.store.effective_timer_now_ms(
                self.timer,
                physical_ms=physical_now_ms,
            )
        )
        return supplied_now_ms, physical_now_ms, projection_now_ms

    def _process_pending_auto_break(
        self,
        supplied_now_ms: bool,
        physical_now_ms: int,
        projection_now_ms: int,
    ) -> None:
        # D55: infra bubbles to the CLI/TUI capture boundary
        # (cli._run_with_store, tui._run); this helper never captures,
        # so one failure reports exactly once. Validation surfaces as
        # InvalidAction via _store_action.
        if not self.resolution_pending and self.store.has_pending_auto_break():
            self._store_action(
                lambda: self.store.process_auto_break(
                    require_canonical=False,
                    now_ms=physical_now_ms if supplied_now_ms else None,
                )
            )
            self.reload(now_ms=projection_now_ms)

    def _display_phase(
        self,
        timer: dict[str, Any],
        status: str,
        now_ms: int,
    ) -> str:
        selected_phase = self.selected_phase
        if status != "completed" or selected_phase != timer.get("phase"):
            return selected_phase
        if (timer.get("lastIntent") or {}).get("type") == "finish":
            return selected_phase
        previewed = self.store.preview_selected_phase(
            timer,
            self.history,
            bool(self.settings.get("autoStartBreaks")),
            now_ms,
        )
        if previewed not in PHASES:
            return selected_phase
        return previewed

    def _finish_completed_timer(
        self,
        timer: dict[str, Any],
        projection_now_ms: int,
        auto_finish: bool,
    ) -> dict[str, Any] | None:
        status = timer.get("status", "idle")
        should_finish = (
            auto_finish
            and not self.resolution_pending
            and status == "completed"
            and timer.get("lastIntent", {}).get("type") != "finish"
        )
        if not should_finish:
            return None
        if self.store.replication_mode == "iroh" and not self.store.is_event_log_active():
            self._store_action(
                lambda: self.store.project_iroh_expiry(projection_now_ms)
            )
            return self.state(now_ms=projection_now_ms)
        self.issue(
            "finish",
            now_ms=projection_now_ms,
            automatic=True,
        )
        return self.state(now_ms=projection_now_ms)

    def _timer_metrics(
        self,
        timer: dict[str, Any],
        now_ms: int,
        *,
        elapsed: int | None = None,
        planned: int | None = None,
    ) -> dict[str, Any]:
        elapsed = elapsed_ms(timer, now_ms) if elapsed is None else elapsed
        planned = (
            max(1, int(timer["plannedDurationMs"]))
            if planned is None
            else planned
        )
        remaining = max(0, planned - elapsed)
        in_flow = in_flow_overtime(timer, elapsed)
        task_id = self._resolved_timer_task_id(timer)
        task = self.known_tasks.get(task_id) if isinstance(task_id, str) else None
        if timer.get("phase") in BREAK_PHASES:
            task_id, task = None, None
        return {
            "phase": timer["phase"],
            "phaseLabel": "Flow" if in_flow else PHASES[timer["phase"]]["label"],
            "openEnded": is_open_ended(timer),
            "inFlow": in_flow,
            "taskId": task_id,
            "taskTitle": task.get("title") if task else None,
            "plannedDurationMs": planned,
            "elapsedMs": elapsed,
            "remainingMs": remaining,
            "remaining": (
                format_flow_overtime(elapsed - planned)
                if in_flow
                else format_remaining(remaining)
            ),
            "progress": (
                flow_lap_progress(elapsed, planned)
                if in_flow
                else min(1.0, elapsed / planned)
            ),
        }

    @staticmethod
    def _resolved_timer_task_id(timer: dict[str, Any]) -> str | None:
        """Task attribution comes from the Core projection (immutable retarget)."""
        task_id = timer.get("taskId")
        if timer.get("phase") in BREAK_PHASES:
            return None
        return task_id if isinstance(task_id, str) else None

    def _state_document(
        self,
        timer: dict[str, Any],
        display_timer: dict[str, Any],
        projection_now_ms: int,
        canonical_elapsed: int,
        canonical_planned: int,
    ) -> dict[str, Any]:
        metrics = self._timer_metrics(
            timer,
            projection_now_ms,
            elapsed=canonical_elapsed,
            planned=canonical_planned,
        )
        return {
            "timerId": timer.get("id") or None,
            "phase": metrics["phase"],
            "phaseLabel": metrics["phaseLabel"],
            "status": timer.get("status", "idle"),
            "taskId": metrics["taskId"],
            "taskTitle": metrics["taskTitle"],
            "plannedDurationMs": metrics["plannedDurationMs"],
            "elapsedMs": metrics["elapsedMs"],
            "remainingMs": metrics["remainingMs"],
            "remaining": metrics["remaining"],
            "progress": metrics["progress"],
            "display": self._timer_metrics(display_timer, projection_now_ms),
            "pendingCommands": self._pending_sync_count(self.pending),
            "pendingDurationOperations": self._pending_sync_count(
                self.pending_durations
            ),
            "pendingAutoStartOperations": self._pending_sync_count(
                self.pending_auto_starts
            ),
            "historyResolutionPending": self.resolution_pending,
        }

    def _pending_sync_count(self, queued: list[dict[str, Any]]) -> int:
        # Nothing waits for a sync that has no route: an "On device" timer
        # with no account would otherwise show a counter that only grows.
        return len(queued) if self.sync_route_active else 0

    def _store_action(self, action: Callable[[], Any]) -> Any:
        # D55: boundary-capture contract — infra (OSError/sqlite3.Error)
        # bubbles raw to the CLI/TUI capture boundary; only validation
        # maps to InvalidAction here. Capturing here would double-report
        # with tui._run / cli._run_with_store.
        try:
            return action()
        except ValueError as error:
            self.reload()
            raise InvalidAction(str(error)) from error

    def issue(
        self,
        command_type: str,
        phase: str | None = None,
        minutes: int | None = None,
        now_ms: int | None = None,
        automatic: bool = False,
        *,
        open_ended: bool = False,
        planned_duration_ms: int | None = None,
    ) -> dict[str, Any] | None:
        self.reload(now_ms=now_ms)
        timer = self.current_timer()
        command_type = self._validated_command(command_type, timer)
        selected_phase, durations_ms = self._command_settings(phase, minutes)
        self._select_start_phase(command_type, selected_phase)
        command = self._queue_command(
            command_type,
            selected_phase,
            durations_ms,
            now_ms,
            automatic,
            open_ended=open_ended,
            planned_duration_ms=planned_duration_ms,
        )
        self.reload(now_ms=now_ms)
        return command

    def _validated_command(
        self, command_type: str, timer: dict[str, Any]
    ) -> str:
        requested_action = command_type
        command_type = "clear" if command_type == "dismiss" else command_type
        status = timer.get("status", "idle")
        valid = {
            "start": status == "idle",
            "pause": status == "running",
            "resume": status == "paused",
            "finish": status in ACTIVE_STATUSES
            or status == "completed"
            and timer.get("lastIntent", {}).get("type") != "finish",
            "cancel": status in ACTIVE_STATUSES,
            "clear": status in TERMINAL_STATUSES,
        }
        if command_type not in valid:
            raise InvalidAction(
                self.strings.text("error.unknown_action", action=command_type)
            )
        if not valid[command_type]:
            raise InvalidAction(
                self.strings.text(
                    "error.invalid_transition", action=requested_action, status=status
                )
            )
        return command_type

    def _command_settings(
        self, phase: str | None, minutes: int | None
    ) -> tuple[str, dict[str, Any]]:
        selected_phase = (
            normalize_phase(phase, self.strings) if phase else self.selected_phase
        )
        durations_ms = deepcopy(self.settings["durationsMs"])
        if minutes is not None:
            if not 1 <= minutes <= 180:
                raise InvalidAction(self.strings.text("error.duration_range"))
            durations_ms[selected_phase] = minutes * 60_000
        return selected_phase, durations_ms

    def _select_start_phase(self, command_type: str, selected_phase: str) -> None:
        if command_type == "start" and selected_phase != self.selected_phase:
            self._store_action(
                lambda: self.store.set_selected_phase(selected_phase)
            )
            self.settings["selectedPhase"] = selected_phase

    def _queue_command(
        self,
        command_type: str,
        selected_phase: str,
        durations_ms: dict[str, Any],
        now_ms: int | None,
        automatic: bool,
        *,
        open_ended: bool = False,
        planned_duration_ms: int | None = None,
    ) -> dict[str, Any] | None:
        if command_type == "cancel":
            commands = self._store_action(
                lambda: self.store.queue_cancel_and_clear(
                    self.timer,
                    selected_phase,
                    durations_ms,
                    self.settings.get("selectedTaskId"),
                    now_ms=now_ms,
                )
            )
            command = commands[-1]
        else:
            command = self._store_action(
                lambda: self.store.queue_command(
                    command_type,
                    self.timer,
                    selected_phase,
                    durations_ms,
                    self.settings.get("selectedTaskId"),
                    now_ms=now_ms,
                    generate_auto_break=command_type == "finish",
                    automatic=automatic,
                    # A start is stamped with server time, so an automatic
                    # finish must be too.
                    use_server_clock=True if automatic else None,
                    open_ended=open_ended,
                    planned_duration_ms=planned_duration_ms,
                )
            )
        return command

    def primary(self, now_ms: int | None = None) -> None:
        self.reload(now_ms=now_ms)
        status = self.current_timer().get("status", "idle")
        if status == "running":
            self.issue("pause", now_ms=now_ms)
        elif status == "paused":
            self.issue("resume", now_ms=now_ms)
        elif status == "idle":
            self.issue("start", now_ms=now_ms)
        elif status in TERMINAL_STATUSES:
            self._claim_unfinished_completion(now_ms)
            commands = self._store_action(
                lambda: self.store.queue_restart(
                    self.timer,
                    self.selected_phase,
                    deepcopy(self.settings["durationsMs"]),
                    self.settings.get("selectedTaskId"),
                    now_ms=now_ms,
                )
            )
            self.reload()
            return commands[-1]

    def parse_typed_start(
        self, text: str, *, done_ids: set[str] | frozenset[str] = frozenset()
    ) -> tuple[StartParseResult, str]:
        core = getattr(self.store, "_shared_core", None) or _default_shared_core()
        timer = self.current_timer()
        next_break = next_break_phase_for(self.selected_phase, self.history)
        result = parse_start_text(
            core,
            text=text,
            tasks=self.tasks,
            done_ids=done_ids,
            selected_task_id=self.settings.get("selectedTaskId"),
            next_break_phase=next_break,
            timer_status=str(timer.get("status", "idle")),
        )
        break_ms = self.store.break_length_ms(
            result.phase or next_break, self.settings["durationsMs"], self.history
        )
        preview = preview_start_result(
            self.strings,
            result,
            flow_preference=False,
            durations_ms=self.settings["durationsMs"],
            break_duration_ms=break_ms,
        )
        return result, preview

    def typed_start(
        self,
        text: str,
        *,
        minutes: int | None = None,
        flow: bool = False,
        now_ms: int | None = None,
        done_ids: set[str] | frozenset[str] = frozenset(),
        on_reopen: Callable[[str], None] | None = None,
        on_plan: Callable[[str, str], None] | None = None,
    ) -> StartParseResult:
        self.reload(now_ms=now_ms)
        result, preview = self.parse_typed_start(text, done_ids=done_ids)
        if result.action == "none":
            raise InvalidAction(preview or self.strings.text("typed_start.reason_missing_title"))
        self._execute_typed_action(
            result, minutes=minutes, flow=flow, now_ms=now_ms,
            done_ids=done_ids, on_reopen=on_reopen, on_plan=on_plan,
        )
        self.reload(now_ms=now_ms)
        return result

    def _execute_typed_action(
        self,
        result: StartParseResult,
        *,
        minutes: int | None,
        flow: bool,
        now_ms: int | None,
        done_ids: set[str] | frozenset[str],
        on_reopen: Callable[[str], None] | None,
        on_plan: Callable[[str, str], None] | None,
    ) -> None:
        action = result.action
        if action in {"pause", "resume", "finish", "cancel"}:
            self.issue(action, now_ms=now_ms)
            return
        if action == "skip":
            self._skip_typed_phase(now_ms)
            return
        task_id = self._prepare_typed_task(result.task, done_ids, on_reopen, now_ms)
        if action == "plan":
            if task_id is not None:
                position = result.position if result.position in {"first", "last"} else "last"
                if on_plan is not None:
                    on_plan(task_id, position)
                else:
                    self._store_action(
                        lambda: self.store.apply_day_plan_action(
                            {
                                "type": "plan",
                                "taskId": task_id,
                                "position": position,
                                "anchorTaskId": None,
                            },
                            done_ids=done_ids,
                            now_ms=now_ms,
                        )
                    )
            return
        self._start_typed_phase(
            result,
            task_id,
            minutes=minutes,
            flow=flow,
            done_ids=done_ids,
            now_ms=now_ms,
        )

    def _skip_typed_phase(self, now_ms: int | None) -> None:
        effective = now_ms if now_ms is not None else int(time.time() * 1000)
        destination = self.store.skip_destination(
            self.selected_phase, self.history, effective
        )
        if destination not in PHASES:
            return
        if self.current_timer().get("status") in ACTIVE_STATUSES:
            raise InvalidAction(self.strings.text("error.phase_active"))
        self._store_action(
            lambda: self.store.skip_phase(
                self.selected_phase,
                self.board_timer_id,
                now_ms,
                shown_at_ms=self.shown_at_ms,
            )
        )
        self.reload(now_ms=now_ms)

    def _prepare_typed_task(
        self,
        task: dict[str, Any] | None,
        done_ids: set[str] | frozenset[str],
        on_reopen: Callable[[str], None] | None,
        now_ms: int | None,
    ) -> str | None:
        if task is None:
            return None
        task_id = str(task["taskId"])
        if task.get("isNew"):
            self._store_action(
                lambda: self.store.queue_task_operation(
                    "upsert", {"id": task_id, "title": str(task["title"])}, now_ms=now_ms
                )
            )
        if task_id.lower() in {item.lower() for item in done_ids} and on_reopen is not None:
            on_reopen(task_id)
        return task_id

    def _ensure_typed_task_planned_today(
        self, task_id: str, done_ids: set[str] | frozenset[str], now_ms: int | None
    ) -> None:
        today = local_today_iso(now_ms)
        if any(
            isinstance(plan, dict)
            and plan.get("taskId") == task_id
            and plan.get("day") == today
            for plan in self.store.stored_task_plans()
        ):
            return
        self._store_action(
            lambda: self.store.apply_day_plan_action(
                {
                    "type": "plan",
                    "taskId": task_id,
                    "position": "last",
                    "anchorTaskId": None,
                },
                done_ids=done_ids,
                now_ms=now_ms,
            )
        )

    def _start_typed_phase(
        self,
        result: StartParseResult,
        task_id: str | None,
        *,
        minutes: int | None,
        flow: bool,
        done_ids: set[str] | frozenset[str] = frozenset(),
        now_ms: int | None,
    ) -> None:
        is_focus = result.action == "startFocus"
        phase = "focus" if is_focus else (result.phase or "short_break")
        if is_focus and task_id is not None:
            self._store_action(
                lambda: self.store.set_selected_task_id(task_id, now_ms=now_ms)
            )
            self._ensure_typed_task_planned_today(task_id, done_ids, now_ms)
        planned_ms = result.planned_duration_ms
        if planned_ms is None and minutes is not None:
            planned_ms = minutes * 60_000
        open_ended = bool(is_focus and (result.open_ended or flow))
        self.reload(now_ms=now_ms)
        status = self.current_timer().get("status", "idle")
        if status in TERMINAL_STATUSES:
            self._claim_unfinished_completion(now_ms)
            self._select_start_phase("start", phase)
            self._store_action(
                lambda: self.store.queue_restart(
                    self.timer,
                    phase,
                    self.settings["durationsMs"],
                    task_id if is_focus else None,
                    now_ms=now_ms,
                    open_ended=open_ended,
                    planned_duration_ms=planned_ms,
                )
            )
            return
        self.issue(
            "start",
            phase=phase,
            now_ms=now_ms,
            open_ended=open_ended,
            planned_duration_ms=planned_ms,
        )

    def _claim_unfinished_completion(self, now_ms: int | None) -> None:
        timer = self.current_timer()
        if timer.get("status") != "completed":
            return
        if (timer.get("lastIntent") or {}).get("type") == "finish":
            return
        try:
            self.issue("finish", now_ms=now_ms)
        except InvalidAction:
            self.reload(now_ms=now_ms)

    def select_phase(self, phase: str) -> None:
        self.reload()
        if self.current_timer().get("status") in ACTIVE_STATUSES:
            raise InvalidAction(self.strings.text("error.phase_active"))
        selected_phase = normalize_phase(phase, self.strings)
        self._store_action(lambda: self.store.set_selected_phase(selected_phase))
        self.reload()

    def adjust_duration(self, delta: int) -> int:
        self.reload()
        phase = self.selected_phase
        current = int(self.settings["durations"][phase])
        updated = min(180, max(1, current + delta))
        if updated == current:
            return current
        self._store_action(
            lambda: self.store.queue_duration_operation(phase, updated * 60_000)
        )
        self.reload()
        return updated

    def _task_context(self, task_id: object) -> tuple[str, str]:
        if isinstance(task_id, str) and task_id:
            task = self.known_tasks.get(task_id)
            if task:
                return "retained", str(task["title"])
            return "deleted", self.strings.text("task.deleted")
        return "unassigned", self.strings.text("task.unassigned")

    def day_overview(
        self,
        *,
        done_ids: set[str] | frozenset[str] = frozenset(),
        now_ms: int | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Today's day order for CLI/TUI: finished (oldest first), today, later."""
        plan = self.store.day_plan(self.tasks, done_ids)
        by_id = {str(t["id"]): str(t["title"]) for t in self.tasks if t.get("id")}
        today_rows = [
            {
                "taskId": row["taskId"],
                "title": by_id[row["taskId"]],
                "estimate": row.get("estimate"),
                "carried": bool(row.get("carried", False)),
            }
            for row in plan.today
            if row["taskId"] in by_id
        ]
        later_rows = [
            {
                "taskId": row["taskId"],
                "title": by_id[row["taskId"]],
                "estimate": row.get("estimate"),
                "day": row.get("day"),
            }
            for row in plan.later
            if row["taskId"] in by_id
        ]
        finished = list(reversed(self.retained_history(20, now_ms=now_ms)))
        return {"finished": finished, "today": today_rows, "later": later_rows}

    def retained_history(
        self, limit: int | None = None, *, now_ms: int | None = None
    ) -> list[dict[str, Any]]:
        self.reload(now_ms=now_ms)
        retained = []
        for item in self.history:
            if item.get("status") not in TERMINAL_STATUSES:
                continue
            result = dict(item)
            result["pending"] = bool(item.get("pending")) and self.sync_route_active
            context, title = self._task_context(item.get("taskId"))
            result["taskContext"] = context
            result["taskTitle"] = title
            retained.append(result)
        return retained if limit is None else retained[:limit]

    def completed_history(
        self, limit: int | None = None, *, now_ms: int | None = None
    ) -> list[dict[str, Any]]:
        """Compatibility alias for callers predating retained terminal history."""
        return self.retained_history(limit, now_ms=now_ms)
