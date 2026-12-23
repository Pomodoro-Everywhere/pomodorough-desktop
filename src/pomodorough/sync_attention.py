"""Decide the one sync message the window shows, if any.

A healthy app says nothing about sync: synced, syncing, waiting to retry and
offline with queued changes all stay quiet outside the Sync screen. Only the
six cases below interrupt, one at a time, highest first.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

WAIT_LIMIT_MS = 24 * 60 * 60 * 1000


class SyncAttention(Enum):
    """Cases in priority order; the value is the string key stem."""

    SIGN_IN_EXPIRED = "sign_in_expired"
    CHOICE_NEEDED = "choice_needed"
    CHANGE_REFUSED = "change_refused"
    STORAGE_FAILED = "storage_failed"
    VERSION_TOO_OLD = "version_too_old"
    WAITING_TOO_LONG = "waiting_too_long"


@dataclass(frozen=True, slots=True)
class SyncSignals:
    sign_in_expired: bool = False
    choice_needed: bool = False
    change_refused: bool = False
    storage_failed: bool = False
    version_too_old: bool = False
    queued_since_ms: int | None = None
    now_ms: int = 0


def choose_attention(signals: SyncSignals) -> SyncAttention | None:
    """Return the highest case that needs the user, or None when healthy."""
    waited = signals.queued_since_ms is not None and (
        signals.now_ms - signals.queued_since_ms > WAIT_LIMIT_MS
    )
    active = (
        (SyncAttention.SIGN_IN_EXPIRED, signals.sign_in_expired),
        (SyncAttention.CHOICE_NEEDED, signals.choice_needed),
        (SyncAttention.CHANGE_REFUSED, signals.change_refused),
        (SyncAttention.STORAGE_FAILED, signals.storage_failed),
        (SyncAttention.VERSION_TOO_OLD, signals.version_too_old),
        (SyncAttention.WAITING_TOO_LONG, waited),
    )
    return next((case for case, on in active if on), None)


def next_queued_since(
    queued_since_ms: int | None, waiting: int, now_ms: int
) -> int | None:
    """Keep the time the queue first filled; forget it once the queue empties."""
    if waiting <= 0:
        return None
    return now_ms if queued_since_ms is None else queued_since_ms
