from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .core import ACTIVE_STATUSES, PHASES, parse_timestamp_ms
from .shared_core import (
    SharedCoreOperationError,
    plan_timer_completion_v1,
)
from .storage_canonical_reconciliation import generated_break_day_bounds
from .storage_model import _default_shared_core, utc_timestamp
from .storage_workspace import WorkspacePersistence


@dataclass(frozen=True)
class ProjectionDependencies:
    load_state: Callable[[], dict[str, Any]]
    read_meta: Callable[[str, Any], Any]
    normalize_settings: Callable[[Any], dict[str, Any]]
    logical_clock: Callable[..., tuple[int, int]]
    project_operation: Callable[..., Any]
    display_minutes: Callable[[int], int]
    workspace: WorkspacePersistence


class GeneratedBreakPlanner:
    def __init__(self, shared_core: Callable[[], Any]) -> None:
        self._shared_core = shared_core

    def phase_after_peer_clear(
        self,
        before: Any,
        projection: dict[str, Any],
        settings: dict[str, Any],
        *,
        explicit: bool,
    ) -> str:
        """Ask Core which phase stays selected once a peer cleared the timer."""
        core = self._shared_core() or _default_shared_core()
        try:
            state = core.dispatch("timer.completionState.v1", {
                "kind": "peerClear",
                "selection": {
                    "phase": settings["selectedPhase"],
                    "generation": "0",
                    "explicit": explicit,
                },
                "beforeTimer": before if isinstance(before, dict) else None,
                "afterTimer": projection.get("canonicalTimer"),
                "history": projection["history"],
            })
        except SharedCoreOperationError as error:
            # D68: only operation rejection is validation; load/ABI stay infra.
            raise ValueError(str(error)) from error
        phase = state["selection"]["phase"]
        if phase not in PHASES:
            raise ValueError("Shared core returned an invalid selected phase.")
        return phase

    def plan_remote_finish(
        self,
        projection: dict[str, Any],
        previous_history: Sequence[dict[str, Any]],
        settings: dict[str, Any],
        device_id: str,
        *,
        auto_advanced: bool = False,
    ) -> tuple[str, str, str] | None:
        timer = projection.get("canonicalTimer")
        if isinstance(timer, dict) and timer.get("status") in ACTIVE_STATUSES:
            return None
        located = _latest_new_completed_source(
            projection.get("history", ()),
            previous_history,
            auto_advanced=auto_advanced,
        )
        if located is None:
            return None
        source, day_start, day_end = located
        current = settings.get("selectedPhase", "focus")
        # With no timer left, the peer already skipped the session it finished, so
        # the break is over too.
        derived = "focus" if timer is None else self._finish_selected_phase(
            projection, source, device_id, day_start, day_end
        )
        if derived not in PHASES or derived == current:
            return None
        if current != source["phase"] and not auto_advanced:
            return None
        return source["timerId"], source["phase"], derived

    def _finish_selected_phase(
        self,
        projection: dict[str, Any],
        source: dict[str, Any],
        device_id: str,
        day_start: str,
        day_end: str,
    ) -> str | None:
        core = self._shared_core() or _default_shared_core()
        try:
            plan = plan_timer_completion_v1(
                core,
                {
                    "kind": "finishApplied",
                    "source": source,
                    "history": projection["history"],
                    "autoStartBreaks": bool(projection.get("autoStartBreaks", False)),
                    "localDeviceId": device_id,
                    "ownership": None,
                    "dayStart": day_start,
                    "dayEnd": day_end,
                },
            )
        except (ValueError, SharedCoreOperationError):
            return None
        return plan.selected_phase


def _completed_source_from_item(
    item: Any, stamp: str | None = None
) -> tuple[int, dict[str, Any]] | None:
    if not isinstance(item, dict) or item.get("status") != "completed":
        return None
    raw_stamp = stamp if stamp is not None else (item.get("completedAt") or item.get("endedAt"))
    if not isinstance(raw_stamp, str):
        return None
    stamp_ms = parse_timestamp_ms(raw_stamp)
    timer_id = item.get("timerId")
    phase = item.get("phase")
    if stamp_ms is None or not isinstance(timer_id, str) or not timer_id or phase not in PHASES:
        return None
    command_id = item.get("commandId")
    if not isinstance(command_id, str) or not command_id:
        command_id = timer_id
    return stamp_ms, {
        "commandId": command_id,
        "timerId": timer_id,
        "phase": phase,
        "occurredAt": raw_stamp,
    }


def _latest_new_completed_source(
    history: Sequence[dict[str, Any]],
    previous_history: Sequence[dict[str, Any]],
    *,
    auto_advanced: bool = False,
) -> tuple[dict[str, Any], str, str] | None:
    completed = [
        entry
        for item in history
        if (entry := _completed_source_from_item(item)) is not None
    ]
    if not completed:
        return None
    completed.sort(key=lambda item: (-item[0], item[1]["timerId"]))
    newest_ms, newest_source = completed[0]
    day_start, day_end = generated_break_day_bounds(newest_ms)
    previous_sources = {
        (entry[1]["timerId"], entry[1]["phase"], entry[1]["occurredAt"])
        for item in previous_history
        if (entry := _completed_source_from_item(item)) is not None
    }
    for stamp_ms, source in completed:
        if stamp_ms != newest_ms:
            break
        if (source["timerId"], source["phase"], source["occurredAt"]) not in previous_sources:
            return source, day_start, day_end
    if auto_advanced:
        has_new_same_day = any(
            day_start <= source["occurredAt"] < day_end
            and (source["timerId"], source["phase"], source["occurredAt"]) not in previous_sources
            for _stamp_ms, source in completed
        )
        if has_new_same_day:
            return newest_source, day_start, day_end
    return None


class ReplicatedStateProjection:
    def __init__(self, dependencies: ProjectionDependencies) -> None:
        self._dependencies = dependencies

    def projected_local_genesis(self, now_ms: int | None = None) -> dict[str, Any]:
        state = self._dependencies.load_state()
        settings = self._dependencies.normalize_settings(state["settings"])
        projection = self._dependencies.project_operation(
            settings,
            now=utc_timestamp(int(time.time() * 1000) if now_ms is None else now_ms),
        )
        wall, counter = self._max_local_clock(state)
        return {
            "canonicalTimer": self._clean_local_timer(projection.canonical_timer),
            "history": self.clean_history(projection.history),
            "tasks": projection.tasks,
            "durationsMs": projection.durations_ms,
            "autoStartBreaks": projection.auto_start_breaks,
            "selectedTaskId": projection.selected_task_id,
            "hlcWallMs": wall,
            "hlcCounter": counter,
        }

    def _max_local_clock(self, state: dict[str, Any]) -> tuple[int, int]:
        clocks = [
            (int(operation.get("hlcWallMs", 0)), int(operation.get("hlcCounter", 0)))
            for operations in (
                state["pending"],
                state["pendingTasks"],
                state["pendingDurations"],
                state["pendingAutoStarts"],
                state["pendingSelectedTasks"],
            )
            for operation in operations
        ]
        clocks.append(
            self._dependencies.logical_clock(
                self._dependencies.read_meta(
                    "hlc",
                    {"wallMs": 0, "counter": 0},
                ),
                allow_legacy_zero=True,
            )
        )
        return max(clocks, default=(0, 0))

    @staticmethod
    def clean_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        clean_history = []
        for item in history:
            cleaned = deepcopy(item)
            cleaned.pop("pending", None)
            cleaned.pop("startEstimated", None)
            for key in (
                "commandId", "taskId", "completedAt", "endedAt", "elapsedMs", "startedAt",
            ):
                if cleaned.get(key) is None:
                    cleaned.pop(key, None)
            if cleaned.get("openEnded") is not True:
                cleaned.pop("openEnded", None)
            clean_history.append(cleaned)
        clean_history.sort(key=ReplicatedStateProjection._history_order)
        return clean_history

    @staticmethod
    def _clean_local_timer(
        timer: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        clean_timer = deepcopy(timer)
        if clean_timer is not None:
            for key in ("taskId", "startedByDeviceId", "lastIntent", "startedAt"):
                if clean_timer.get(key) is None:
                    clean_timer.pop(key, None)
            if clean_timer.get("openEnded") is not True:
                clean_timer.pop("openEnded", None)
            intent = clean_timer.get("lastIntent")
            if isinstance(intent, dict):
                intent.pop("deviceId", None)
        return clean_timer

    @staticmethod
    def _history_order(item: dict[str, Any]) -> tuple[int, bytes]:
        timestamp = item.get("endedAt") or item.get("completedAt")
        milliseconds = (
            parse_timestamp_ms(timestamp) if isinstance(timestamp, str) else None
        )
        return (-(milliseconds or 0), str(item.get("timerId", "")).encode("utf-8"))

    def empty_workspace(self, genesis: dict[str, Any]) -> dict[str, Any]:
        workspace = self._dependencies.workspace.capture()
        settings = self._dependencies.normalize_settings(
            workspace["metadata"]["settings"]
        )
        settings["durationsMs"] = deepcopy(genesis["durationsMs"])
        settings["durations"] = {
            phase: self._dependencies.display_minutes(duration)
            for phase, duration in genesis["durationsMs"].items()
        }
        settings["autoStartBreaks"] = genesis["autoStartBreaks"]
        settings["selectedTaskId"] = genesis["selectedTaskId"]
        workspace["metadata"].update(
            settings=settings,
            snapshot={
                "revision": 0,
                "canonicalTimer": deepcopy(genesis["canonicalTimer"]),
                "history": deepcopy(genesis["history"]),
                # The genesis task list is in the shared Core task list order.
                # Keep it; Desktop does not sort tasks itself.
                "tasks": deepcopy(genesis["tasks"]),
                "knownTasks": deepcopy(genesis["tasks"]),
                "autoStartBreaks": genesis["autoStartBreaks"],
                "selectedTaskId": settings["selectedTaskId"],
                "user": None,
            },
            hlc={"wallMs": genesis["hlcWallMs"], "counter": genesis["hlcCounter"]},
            serverClockSample=None,
            commandPhysicalTimes={},
            pendingSync=None,
            pendingResolution=None,
            deliveryProof={
                "commands": [],
                "taskOperations": [],
                "durationOperations": [],
                "autoStartOperations": [],
                "selectedTaskOperations": [],
            },
            canonicalHead=None,
            canonicalDurationsMs=deepcopy(genesis["durationsMs"]),
        )
        for table in workspace["tables"]:
            workspace["tables"][table] = []
        return workspace

    def empty_joined_workspace(
        self,
        return_workspace: dict[str, Any],
    ) -> dict[str, Any]:
        genesis = {
            "canonicalTimer": None,
            "history": [],
            "tasks": [],
            "durationsMs": self._dependencies.normalize_settings(
                return_workspace["metadata"]["settings"]
            )["durationsMs"],
            "autoStartBreaks": False,
            "selectedTaskId": None,
            "hlcWallMs": 0,
            "hlcCounter": 0,
        }
        return self.empty_workspace(genesis)
