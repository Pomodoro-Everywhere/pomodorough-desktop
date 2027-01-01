"""Moves the selected phase after a peer ended the session both devices show.

``metadata`` holds ``settings``, ``selectedPhaseVersion`` and
``automaticPhaseAdvance``. The functions change it in place.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .storage_replication_projection import GeneratedBreakPlanner


def return_to_focus_after_peer_clear(
    planner: GeneratedBreakPlanner,
    metadata: dict[str, Any],
    before: Any,
    projection: dict[str, Any],
) -> None:
    settings = metadata["settings"]
    settings["selectedPhase"] = planner.phase_after_peer_clear(
        before, projection, settings, explicit=not _selection_is_automatic(metadata)
    )


def advance_after_peer_finish(
    planner: GeneratedBreakPlanner,
    metadata: dict[str, Any],
    projection: dict[str, Any],
    previous_history: Sequence[dict[str, Any]],
    device_id: str,
) -> None:
    auto_advanced = _selection_is_automatic(metadata)
    decision = planner.plan_remote_finish(
        projection,
        previous_history,
        metadata["settings"],
        device_id,
        auto_advanced=auto_advanced,
    )
    if decision is None:
        if auto_advanced:
            _undo_cancelled_advance(metadata, projection)
        return
    timer_id, source_phase, derived = decision
    metadata["settings"]["selectedPhase"] = derived
    metadata["automaticPhaseAdvance"] = {
        "timer_id": timer_id,
        "source_phase": source_phase,
        "advanced_phase": derived,
        "selected_phase_version": int(metadata.get("selectedPhaseVersion", 0)),
    }


def _selection_is_automatic(metadata: dict[str, Any]) -> bool:
    """Whether the last phase change was an advance, not the user's choice."""
    advance = metadata.get("automaticPhaseAdvance")
    version = int(metadata.get("selectedPhaseVersion", 0))
    return isinstance(advance, dict) and advance.get("selected_phase_version") == version


def _undo_cancelled_advance(metadata: dict[str, Any], projection: dict[str, Any]) -> None:
    advance = metadata["automaticPhaseAdvance"]
    timer_id = advance.get("timer_id")
    source_phase = advance.get("source_phase")
    if (
        not isinstance(timer_id, str)
        or not isinstance(source_phase, str)
        or metadata["settings"].get("selectedPhase") != advance.get("advanced_phase")
    ):
        return
    cancelled = any(
        isinstance(item, dict)
        and item.get("timerId") == timer_id
        and item.get("status") == "cancelled"
        for item in projection.get("history", ())
    )
    if cancelled:
        metadata["settings"]["selectedPhase"] = source_phase
        metadata["automaticPhaseAdvance"] = None
