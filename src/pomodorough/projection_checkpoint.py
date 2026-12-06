"""R55-D10: a Shared Core ``projection.checkpoint.v1`` result for a local queue.

A signed-out or on-device profile never receives acknowledgements, so every
pending row stays for a later bootstrap upload or Iroh capture. Without a
checkpoint each projection replays every row and each change costs more than
the last. ``base`` already contains the ``folded`` rows, so a projection that
passes the check in :meth:`ProjectionCheckpoint.reduce` replays only the other
rows.

Core keeps the projection equal only under two premises for rows that were
not part of a checkpoint call: (P) they sort after every folded row of their
domain, and timer commands and task operations do not happen before a folded
one; (P2) timer commands name the checkpoint's canonical timer or a timer no
folded session used. ``kept`` rows were passed to Core but not folded, so Core
already covers them. Any row outside these rules, any changed or missing
folded or kept row, or a base that no longer matches ``source`` makes
``reduce`` return None, and the caller replays the full queue.

Duration operations are never folded, so ``reduce`` passes them through and
takes ``durationsMs`` from the current base. This mirrors the Android
adoption in R55-AV18.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

PendingQueues = dict[str, list[dict[str, Any]]]

#: Every pending domain of a ``projection.apply.v2`` request.
PENDING_DOMAINS = (
    "commands",
    "taskOperations",
    "durationOperations",
    "autoStartOperations",
    "selectedTaskOperations",
)
#: Domains Core may fold. Duration operations always stay in the request.
FOLDABLE_DOMAINS = (
    "commands",
    "taskOperations",
    "autoStartOperations",
    "selectedTaskOperations",
)
#: Domains whose ``occurredAt`` Core reads for deadlines and rename carry.
_TIMED_DOMAINS = frozenset({"commands", "taskOperations"})
_SOURCE_KEYS = ("canonicalTimer", "history", "tasks", "autoStartBreaks")

#: A fold starts only when more retained rows than this remain.
FOLD_THRESHOLD = 8
#: Rows in the first window of a fold. A window bounds how long one call
#: holds Shared Core; see :func:`oldest_chunk` for how it grows.
FOLD_CHUNK = 32
#: Core calls one local mutation may make, so a fold can never loop.
FOLDS_PER_MUTATION = 64


class _NotCovered(Exception):
    """The checkpoint does not cover the request; replay the full queue."""


def empty_queues() -> PendingQueues:
    return {domain: [] for domain in FOLDABLE_DOMAINS}


def item_clock(item: dict[str, Any]) -> tuple[int, int, str, str]:
    """Core's ``(hlcWallMs, hlcCounter, deviceId, id)`` order.

    Python compares strings by code point, which is the same order as
    Core's UTF-8 byte comparison.
    """
    return (
        int(item["hlcWallMs"]),
        int(item["hlcCounter"]),
        str(item["deviceId"]),
        str(item["id"]),
    )


def queue_size(queues: PendingQueues, domains: tuple[str, ...] = FOLDABLE_DOMAINS) -> int:
    return sum(len(queues.get(domain, [])) for domain in domains)


@dataclass(frozen=True)
class ProjectionCheckpoint:
    source: dict[str, Any]
    base: dict[str, Any]
    folded: PendingQueues = field(default_factory=empty_queues)
    kept: PendingQueues = field(default_factory=empty_queues)

    def reduce(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """The request to project instead of ``request``, or None when this
        checkpoint does not cover it."""
        current, pending = request["base"], request["pending"]
        if not self._source_matches(current, bool(pending["selectedTaskOperations"])):
            return None
        try:
            latest = self._latest_folded_time()
            reduced = {
                domain: self._retained(domain, pending[domain], latest)
                for domain in FOLDABLE_DOMAINS
            }
        except (_NotCovered, KeyError, TypeError, ValueError):
            # A malformed row is not covered: the full replay reaches Core,
            # which rejects it with its own error.
            return None
        if not self._commands_name_live_timers(reduced["commands"]):
            return None
        reduced["durationOperations"] = pending["durationOperations"]
        base = dict(self.base)
        base["durationsMs"] = current["durationsMs"]
        return {"base": base, "pending": reduced, "now": request["now"]}

    def covered_count(self) -> int:
        """Folded plus kept rows: what a later checkpoint call must cover again."""
        return queue_size(self.folded) + queue_size(self.kept)

    def _source_matches(self, current: dict[str, Any], selection_queued: bool) -> bool:
        if any(current.get(key) != self.source.get(key) for key in _SOURCE_KEYS):
            return False
        # With no selection row at all, both replays keep the base
        # selection, so it must not have moved since the fold.
        return selection_queued or current.get("selectedTaskId") == self.source.get(
            "selectedTaskId")

    def _retained(
        self, domain: str, pending: list[dict[str, Any]], latest: datetime | None
    ) -> list[dict[str, Any]]:
        """Rows of one domain after removing folded rows.

        Raises when a folded or kept row changed or is missing, or when
        another row breaks (P).
        """
        by_id = {item.get("id"): item for item in pending}
        folded, kept = self.folded[domain], self.kept[domain]
        if len(by_id) != len(pending):
            raise _NotCovered
        if any(by_id.get(item["id"]) != item for item in (*folded, *kept)):
            raise _NotCovered
        folded_ids = {item["id"] for item in folded}
        covered_ids = folded_ids | {item["id"] for item in kept}
        newest = max((item_clock(item) for item in folded), default=None)
        timed = domain in _TIMED_DOMAINS
        for item in pending:
            if item["id"] not in covered_ids and not _follows(item, newest, latest, timed):
                raise _NotCovered
        return [item for item in pending if item["id"] not in folded_ids]

    def _commands_name_live_timers(self, retained: list[dict[str, Any]]) -> bool:
        kept_ids = {command["id"] for command in self.kept["commands"]}
        folded_timers = {command.get("timerId") for command in self.folded["commands"]}
        # The checkpoint history holds only sessions of the source history
        # and of folded commands, so both sets above already name them.
        folded_timers.update(item.get("timerId") for item in self.source["history"])
        if isinstance(self.source.get("canonicalTimer"), dict):
            folded_timers.add(self.source["canonicalTimer"].get("id"))
        timer = self.base.get("canonicalTimer")
        canonical = timer.get("id") if isinstance(timer, dict) else None
        return all(
            command["id"] in kept_ids
            or command.get("timerId") == canonical
            or command.get("timerId") not in folded_timers
            for command in retained
        )

    def _latest_folded_time(self) -> datetime | None:
        """The newest ``occurredAt`` among folded timer commands and task
        operations."""
        times = [
            _parse_time(item.get("occurredAt"))
            for domain in _TIMED_DOMAINS
            for item in self.folded[domain]
        ]
        return max(times, default=None)


def _follows(
    item: dict[str, Any],
    newest_folded: tuple[int, int, str, str] | None,
    latest: datetime | None,
    timed: bool,
) -> bool:
    if newest_folded is not None and item_clock(item) <= newest_folded:
        return False
    if not timed or latest is None:
        return True
    return _parse_time(item.get("occurredAt")) >= latest


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise _NotCovered
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise _NotCovered from error
    if parsed.tzinfo is None:
        raise _NotCovered
    return parsed


def oldest_chunk(
    pending: PendingQueues, kept: PendingQueues, window: int = FOLD_CHUNK
) -> PendingQueues:
    """The rows to pass to one checkpoint call.

    Every ``kept`` row, then the oldest other rows in Core order until the
    chunk holds ``window`` rows. Duration operations are never folded. Each
    domain keeps its list order.

    Core tries only the newest few boundaries inside a chunk, so one window
    can fold nothing while a larger one folds. The caller grows the window
    after a call that folds nothing.
    """
    kept_ids = {item["id"] for domain in FOLDABLE_DOMAINS for item in kept[domain]}
    others = sorted(
        (item for domain in FOLDABLE_DOMAINS for item in pending[domain]
         if item["id"] not in kept_ids),
        key=item_clock,
    )
    room = max(window - len(kept_ids), 0)
    chosen = kept_ids | {item["id"] for item in others[:room]}
    return {
        domain: [item for item in pending[domain] if item["id"] in chosen]
        for domain in FOLDABLE_DOMAINS
    }


def pick(queues: PendingQueues, ids: dict[str, list[str]]) -> PendingQueues:
    """The rows of ``queues`` that ``ids`` names, in queue order."""
    wanted = {domain: set(ids[domain]) for domain in FOLDABLE_DOMAINS}
    return {
        domain: [item for item in queues[domain] if item["id"] in wanted[domain]]
        for domain in FOLDABLE_DOMAINS
    }


def plus(left: PendingQueues, right: PendingQueues) -> PendingQueues:
    return {domain: [*left[domain], *right[domain]] for domain in FOLDABLE_DOMAINS}


def minus(queues: PendingQueues, removed: PendingQueues) -> PendingQueues:
    removed_ids = {item["id"] for domain in FOLDABLE_DOMAINS for item in removed[domain]}
    return {
        domain: [item for item in queues[domain] if item["id"] not in removed_ids]
        for domain in FOLDABLE_DOMAINS
    }
