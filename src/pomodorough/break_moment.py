"""What a break shows: the night sky, one suggestion and the return question.

DESIGN §5 fixes these rules for every client, so each device of a room shows
the same suggestion for the same timer.
"""

from __future__ import annotations

from typing import Any

from . import dial_spec as spec
from .core import ACTIVE_STATUSES, BREAK_PHASES
from .dial_spec import DialTheme

# Table order of DESIGN §5; the pick rule indexes into it.
SUGGESTIONS = ("stand", "drink", "lookFar")
_NIGHT_THEMES = {"short_break": spec.SHORT_BREAK, "long_break": spec.LONG_BREAK}


def break_suggestion(timer_id: str) -> str:
    """Suggestion key: UTF-8 byte sum of the timer ID, modulo 3."""
    return SUGGESTIONS[sum(timer_id.encode("utf-8")) % len(SUGGESTIONS)]


def in_break(timer: dict[str, Any]) -> bool:
    """A break timer runs or waits paused."""
    return timer.get("phase") in BREAK_PHASES and timer.get("status") in ACTIVE_STATUSES


def asks_back_to_it(timer: dict[str, Any]) -> bool:
    """A break has ended and the next focus has not started yet."""
    return timer.get("phase") in BREAK_PHASES and timer.get("status") == "completed"


def night_theme(timer: dict[str, Any]) -> DialTheme | None:
    """The break sky that colours the whole window, or None for day.

    Night starts with the break and lasts through the return question; focus
    or a cleared timer brings day back.
    """
    if in_break(timer) or asks_back_to_it(timer):
        return _NIGHT_THEMES[timer["phase"]]
    return None
