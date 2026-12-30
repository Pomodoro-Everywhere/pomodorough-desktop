from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .core import PHASES, TERMINAL_STATUSES, parse_timestamp_ms
from .shared_core import (
    ProjectionApplyV2,
    SharedCoreDispatcher,
    SharedCoreOperationError,
    TimerCompletionPlanV1,
    plan_timer_completion_v1,
)
from .storage_canonical_reconciliation import generated_break_day_bounds
from .storage_model import _default_shared_core

_LOGGER = logging.getLogger(__name__)

_preview_plan_failures = 0


def preview_plan_failure_count() -> int:
    """D74: how many preview plan failures were absorbed as None."""
    return _preview_plan_failures


def reset_preview_plan_failure_count() -> None:
    """D74 test seam: reset the preview plan-failure counter."""
    global _preview_plan_failures
    _preview_plan_failures = 0


def needs_finish(timer: dict[str, Any] | None) -> bool:
    """Whether the timer ran out on its own and no finish was saved for it."""
    return (
        timer is not None
        and timer.get("status") == "completed"
        and (timer.get("lastIntent") or {}).get("type") != "finish"
    )


def presented_timer(
    projection: ProjectionApplyV2,
    snapshot: dict[str, Any],
    pending_commands: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """The board timer, with an ended one kept until its clear applies.

    The projection drops a retained timer once history records it.
    """
    projected = projection.canonical_timer
    if projected is not None:
        return projected
    retained = snapshot.get("canonicalTimer")
    if (
        not isinstance(retained, dict)
        or retained.get("status") not in TERMINAL_STATUSES
    ):
        return None
    retained_id = retained.get("id")
    matching_history = any(
        item.get("timerId") == retained_id
        for item in snapshot.get("history", [])
        if isinstance(item, dict)
    )
    applied_clear = any(
        command.get("type") == "clear"
        and command.get("timerId") == retained_id
        and projection.timer_outcomes.get(command.get("id"), {}).get("outcome")
        == "applied"
        for command in pending_commands
    )
    return retained if matching_history and not applied_clear else None


@dataclass(frozen=True)
class SkipDecision:
    """Where a skip lands, and the ended timer it clears for every replica."""

    phase: str
    clear_timer_id: str | None


class TimerCompletionPolicy:
    """Own completion-plan input construction and typed SharedCore dispatch."""

    def __init__(
        self,
        shared_core: Callable[[], SharedCoreDispatcher | None],
        device_id: Callable[[], str],
        replication_mode: Callable[[], str],
        read_meta: Callable[[str, Any], Any],
    ) -> None:
        self._shared_core = shared_core
        self._device_id = device_id
        self._replication_mode = replication_mode
        self._read_meta = read_meta

    def command_request(
        self,
        command_type: str,
        requested_timer: dict[str, Any] | None,
        projected_timer: dict[str, Any] | None,
        automatic: bool,
        generate_auto_break: bool,
        auto_start_breaks: bool,
    ) -> TimerCompletionPlanV1:
        ownership_timer = projected_timer if automatic else requested_timer
        return self._plan({
            "kind": "commandRequest",
            "commandType": command_type,
            "requestedTimer": requested_timer,
            "projectedTimer": projected_timer,
            "automatic": automatic,
            "generateAutoBreak": generate_auto_break,
            "autoStartBreaks": auto_start_breaks,
            "localDeviceId": self._device_id(),
            "ownership": self._ownership(ownership_timer),
        })

    def finish_applied(
        self,
        command: dict[str, Any],
        timer: dict[str, Any] | None,
        projection: ProjectionApplyV2,
    ) -> TimerCompletionPlanV1:
        day_start, day_end = self._bounds(command["occurredAt"])
        return self._plan({
            "kind": "finishApplied",
            "source": {
                "commandId": command["id"],
                "timerId": command["timerId"],
                "phase": command["phase"],
                "occurredAt": command["occurredAt"],
            },
            "history": projection.history,
            "autoStartBreaks": projection.auto_start_breaks,
            "localDeviceId": self._device_id(),
            "ownership": self._ownership(timer),
            "dayStart": day_start,
            "dayEnd": day_end,
        })

    def preview_selected_phase(
        self,
        timer: dict[str, Any],
        history: list[dict[str, Any]],
        auto_start_breaks: bool,
        occurred_at: str,
    ) -> str | None:
        """Ask Core what phase a finish would advance to, without queuing one."""
        timer_id = timer.get("id")
        phase = timer.get("phase")
        if not isinstance(timer_id, str) or not timer_id:
            return None
        if not isinstance(phase, str) or not phase:
            return None
        day_start, day_end = self._bounds(occurred_at)
        try:
            plan = self._plan({
                "kind": "finishApplied",
                # Preview only: Core keys phase/history here, so the timer
                # identity stands in for the not-yet-queued finish command.
                "source": {
                    "commandId": timer_id,
                    "timerId": timer_id,
                    "phase": phase,
                    "occurredAt": occurred_at,
                },
                "history": history,
                "autoStartBreaks": auto_start_breaks,
                "localDeviceId": self._device_id(),
                "ownership": self._ownership(timer),
                "dayStart": day_start,
                "dayEnd": day_end,
            })
        except ValueError as error:
            # D74: preview is best-effort on hot render paths; count and
            # debug-log plan rejection instead of failing silently.
            global _preview_plan_failures
            _preview_plan_failures += 1
            _LOGGER.debug("preview selected-phase plan rejected: %s", error)
            return None
        return plan.selected_phase

    def skip_destination(
        self,
        source_phase: str,
        history: list[dict[str, Any]],
        reference_time: str,
    ) -> str | None:
        """Ask Core which phase an idle-board skip lands on."""
        if source_phase not in PHASES:
            return None
        try:
            return self._skip(source_phase, history, reference_time, None).phase
        except SharedCoreOperationError as error:
            # Same best-effort contract as preview_selected_phase: the
            # skip button degrades to disabled instead of failing render.
            global _preview_plan_failures
            _preview_plan_failures += 1
            _LOGGER.debug("skip destination rejected: %s", error)
            return None

    def skip(
        self,
        source_phase: str,
        history: list[dict[str, Any]],
        reference_time: str,
        timer: dict[str, Any] | None,
    ) -> SkipDecision:
        """Ask Core what a skip changes while ``timer`` is on the board."""
        if source_phase not in PHASES:
            raise ValueError("Unsupported timer phase.")
        try:
            return self._skip(source_phase, history, reference_time, timer)
        except SharedCoreOperationError as error:
            # D68: only operation rejection is validation; load/ABI stay infra.
            raise ValueError(str(error)) from error

    def _skip(
        self,
        source_phase: str,
        history: list[dict[str, Any]],
        reference_time: str,
        timer: dict[str, Any] | None,
    ) -> SkipDecision:
        day_start, day_end = self._bounds(reference_time)
        core = self._shared_core() or _default_shared_core()
        state = core.dispatch("timer.completionState.v1", {
            "kind": "skip",
            "selection": {
                "phase": source_phase,
                "generation": "0",
                "explicit": False,
            },
            "sourcePhase": source_phase,
            "history": [self._core_history_item(item) for item in history],
            "referenceTime": reference_time,
            "calendarIntervals": [{"start": day_start, "end": day_end}],
            "canonicalTimer": timer,
        })
        selection = state.get("selection") if isinstance(state, dict) else None
        phase = selection.get("phase") if isinstance(selection, dict) else None
        if phase not in PHASES:
            raise ValueError("Shared core returned an invalid skip destination.")
        clear_timer_id = state.get("clearTimerId")
        if clear_timer_id is not None and (
            timer is None or clear_timer_id != timer.get("id")
        ):
            raise ValueError("Shared core returned an invalid skip clear.")
        return SkipDecision(phase, clear_timer_id)

    @staticmethod
    def _core_history_item(item: dict[str, Any]) -> dict[str, Any]:
        # projected_history annotates a client-only pending marker that is
        # not part of the Core history contract.
        return {key: value for key, value in item.items() if key != "pending"}

    def generated_break(
        self,
        source: dict[str, str],
        canonical: dict[str, Any],
        optimistic: ProjectionApplyV2,
        source_pending: bool,
        require_canonical: bool,
        source_timestamp: str,
    ) -> TimerCompletionPlanV1:
        day_start, day_end = self._bounds(source_timestamp)
        return self._plan({
            "kind": "generatedBreak",
            "source": source,
            "canonical": self._projection(
                canonical.get("canonicalTimer"), canonical.get("history", [])
            ),
            "optimistic": self._projection(
                optimistic.canonical_timer, optimistic.history
            ),
            "sourceFinishPending": source_pending,
            "requireCanonical": require_canonical,
            "dayStart": day_start,
            "dayEnd": day_end,
        })

    def _plan(self, input_value: object) -> TimerCompletionPlanV1:
        core = self._shared_core() or _default_shared_core()
        try:
            return plan_timer_completion_v1(core, input_value)
        except SharedCoreOperationError as error:
            # D68: only operation rejection is validation; load/ABI stay infra.
            raise ValueError(str(error)) from error

    def _ownership(self, timer: Any) -> dict[str, str] | None:
        if self._replication_mode() == "iroh":
            timer_id = timer.get("id") if isinstance(timer, dict) else None
            owner = timer.get("startedByDeviceId") if isinstance(timer, dict) else None
        else:
            ownership = self._read_meta("centralizedTimerOwnership", None)
            timer_id = ownership.get("timerId") if isinstance(ownership, dict) else None
            owner = ownership.get("deviceId") if isinstance(ownership, dict) else None
        if not isinstance(timer_id, str) or not isinstance(owner, str):
            return None
        if not timer_id or not owner:
            return None
        return {"timerId": timer_id, "ownerDeviceId": owner}

    @staticmethod
    def _bounds(timestamp: str) -> tuple[str, str]:
        return generated_break_day_bounds(parse_timestamp_ms(timestamp))

    @staticmethod
    def _projection(timer: Any, history: Any) -> dict[str, Any]:
        return {"canonicalTimer": timer, "history": history}
