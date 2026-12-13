"""R55-D10: owns the signed-out and on-device projection checkpoint.

A profile with no account and no Iroh room keeps every pending row for a
later bootstrap upload or room capture, so this class never deletes or
rewrites a pending row. It asks Shared Core to fold the oldest rows into a
checkpoint base, stores which rows it folded, and hands the checkpoint to
projections that :meth:`ProjectionCheckpoint.reduce` accepts. Every other
projection replays the full queue.

A fold runs inside the caller's local mutation transaction, so the stored
checkpoint commits or rolls back together with the rows it describes.
Account, room and workspace transitions delete it in their own transaction
through :func:`delete_projection_checkpoint`.

A stored checkpoint that does not decode, or whose base Shared Core rejects,
fails closed: it is reported as :class:`StaleProjectionCheckpoint`, ignored
from then on, and deleted by the next fold, and the full queue replays.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from . import projection_checkpoint_record as record
from .projection_checkpoint import (
    FOLD_CHUNK,
    FOLD_THRESHOLD,
    FOLDS_PER_MUTATION,
    ProjectionCheckpoint,
    empty_queues,
    minus,
    oldest_chunk,
    pick,
    plus,
    queue_size,
)
from .projection_checkpoint_record import ProjectionCheckpointRow
from .sentry_monitoring import add_domain_breadcrumb, capture_exception
from .shared_core import (
    ProjectionCheckpointV1,
    SharedCoreABIError,
    SharedCoreDispatcher,
    SharedCoreError,
    SharedCoreOperationError,
    checkpoint_projection_v1,
)

ProjectionRequest = dict[str, Any]
Projection = TypeVar("Projection")


class StaleProjectionCheckpoint(Exception):
    """A stored checkpoint no longer applies, so the full queue replays.

    Only reported, never raised to callers. ``__cause__`` is the decode or
    Shared Core error.
    """


def delete_projection_checkpoint(connection: sqlite3.Connection) -> None:
    connection.execute("DELETE FROM projection_checkpoint")


@dataclass(frozen=True)
class ProjectionCheckpointDependencies:
    connection: sqlite3.Connection
    shared_core: Callable[[], SharedCoreDispatcher]
    # Whether nothing will sync the pending rows: no account, no Iroh room,
    # no canonical head and no sync or resolution in flight.
    eligible: Callable[[], bool]


@dataclass(frozen=True)
class _FoldPlan:
    previous: ProjectionCheckpoint | None
    source: dict[str, Any]
    chunk: dict[str, list[dict[str, Any]]]
    core_input: ProjectionRequest
    retained: int
    # Whether the chunk holds every retained row.
    whole: bool


class ProjectionCheckpointStorage:
    def __init__(self, dependencies: ProjectionCheckpointDependencies) -> None:
        self._dependencies = dependencies
        self._decoded: tuple[ProjectionCheckpointRow, ProjectionCheckpoint] | None = None
        # The newest stored row that failed to decode or that Core rejected.
        # It is ignored for good: a fold deletes it, and the memo outlives a
        # rollback of that delete.
        self._rejected: ProjectionCheckpointRow | None = None
        # Retained row count below which a fold is not tried again after
        # Core folded nothing or failed. A successful fold resets it.
        self._next_fold_at = 0
        # Retained rows of the newest fold attempt, for back-off on failure.
        self._attempted = 0
        # Rows in the next fold window. It doubles after a call that folds
        # nothing, so a window with no boundary Core accepts cannot stall
        # folding: the last try holds every retained row. A successful fold
        # resets it.
        self._window = FOLD_CHUNK

    def reduce(self, request: ProjectionRequest) -> ProjectionRequest:
        """The projection request to send to Core in place of ``request``."""
        covered = self._covered(request)
        return request if covered is None else covered[1]

    def project(
        self,
        request: ProjectionRequest,
        apply: Callable[[ProjectionRequest], Projection],
    ) -> Projection:
        """``apply`` to the reduced request, or to ``request`` when the
        checkpoint does not cover it.

        If Core rejects the reduced request, the full queue replays in this
        call. Only when that replay succeeds is the stored checkpoint stale:
        it is then reported and ignored from then on. An error from the full
        replay means Core rejects the request itself; it reaches the caller
        unreported, and the checkpoint stays in use.
        """
        covered = self._covered(request)
        if covered is None:
            return apply(request)
        row, reduced = covered
        try:
            return apply(reduced)
        except (SharedCoreOperationError, SharedCoreABIError) as error:
            rejection = error
        projection = apply(request)
        self._reject(
            row,
            "Shared Core rejected the stored projection checkpoint",
            rejection,
            reason_code="core_reject",
        )
        return projection

    def fold_locked(self, request: Callable[[], ProjectionRequest | None]) -> None:
        """Fold until the retained queue is short.

        ``request`` returns the full projection request, or None when the
        profile may not fold. The caller holds a write transaction.
        """
        connection = self._dependencies.connection
        connection.execute("SAVEPOINT projection_checkpoint")
        try:
            # Each call folds rows or grows the window up to the whole
            # retained queue, so the loop ends; the bound also caps how long
            # one mutation may spend in Core. A later mutation continues.
            for _ in range(FOLDS_PER_MUTATION):
                current = request()
                if current is None or not self._fold_once(current):
                    break
        except sqlite3.Error as error:
            # The local mutation that triggered the fold must still commit:
            # undo only the checkpoint write, report it, and back off.
            connection.execute("ROLLBACK TO projection_checkpoint")
            connection.execute("RELEASE projection_checkpoint")
            self._decoded = None
            self._next_fold_at = self._attempted + FOLD_THRESHOLD
            add_domain_breadcrumb(
                "projection.checkpoint",
                "checkpoint fold storage error",
                data={"outcome": "rollback"},
                level="error",
            )
            capture_exception(error)
            return
        connection.execute("RELEASE projection_checkpoint")

    def _fold_once(self, request: ProjectionRequest) -> bool:
        """One Core call. True when the caller should call again."""
        plan = self._plan(request)
        if plan is None:
            return False
        self._attempted = plan.retained
        try:
            result = checkpoint_projection_v1(
                self._dependencies.shared_core(), plan.core_input)
        except (SharedCoreError, ValueError) as error:
            # The fold is an optimization: report it and keep replaying the
            # full queue. fold_locked handles storage errors. A rejected
            # fold may come from the stored base, so the next fold starts
            # again from the source base.
            add_domain_breadcrumb(
                "projection.checkpoint",
                "checkpoint fold core error",
                data={"had_previous": plan.previous is not None},
                level="error",
            )
            capture_exception(error)
            if plan.previous is not None:
                self._discard()
            self._next_fold_at = plan.retained + FOLD_THRESHOLD
            return False
        return self._commit(plan, result, request)

    def _plan(self, request: ProjectionRequest) -> _FoldPlan | None:
        row = self._stored_row()
        previous = self._checkpoint_for(row, request["pending"]) if row else None
        reduced = previous.reduce(request) if previous is not None else None
        if row is not None and reduced is None:
            self._discard()
            previous = None
        parts = reduced or request
        retained = queue_size(parts["pending"])
        if retained <= FOLD_THRESHOLD or retained < self._next_fold_at:
            return None
        chunk = oldest_chunk(
            parts["pending"], previous.kept if previous else empty_queues(), self._window)
        core_input = {"base": parts["base"],
                      "pending": {**chunk, "durationOperations": []},
                      "now": request["now"]}
        source = previous.source if previous else request["base"]
        whole = queue_size(chunk) >= retained
        return _FoldPlan(previous, source, chunk, core_input, retained, whole)

    def _commit(
        self, plan: _FoldPlan, result: ProjectionCheckpointV1, request: ProjectionRequest
    ) -> bool:
        folded = pick(plan.chunk, result.folded)
        candidate = ProjectionCheckpoint(
            source=plan.source,
            base=result.checkpoint,
            folded=plus(plan.previous.folded if plan.previous else empty_queues(), folded),
            kept=minus(plan.chunk, folded),
        )
        # A checkpoint that does not cover the request counts as no fold.
        if queue_size(folded) == 0 or candidate.reduce(request) is None:
            return self._after_empty_fold(plan)
        row = record.encode(candidate)
        self._dependencies.connection.execute(
            "INSERT INTO projection_checkpoint"
            "(slot, source_base, checkpoint_base, item_ids, items_sha256) "
            "VALUES (1, ?, ?, ?, ?) ON CONFLICT(slot) DO UPDATE SET "
            "source_base = excluded.source_base, "
            "checkpoint_base = excluded.checkpoint_base, "
            "item_ids = excluded.item_ids, items_sha256 = excluded.items_sha256",
            (row.source_base, row.checkpoint_base, row.item_ids, row.items_sha256),
        )
        self._decoded = (row, candidate)
        self._next_fold_at = 0
        self._window = FOLD_CHUNK
        add_domain_breadcrumb(
            "projection.checkpoint",
            "checkpoint folded",
            data={"retained": plan.retained},
        )
        return True

    def _after_empty_fold(self, plan: _FoldPlan) -> bool:
        """Grow the window and return True to call again. Once a window that
        held every retained row folds nothing, back off, start small again,
        and return False."""
        if plan.whole:
            self._window = FOLD_CHUNK
            self._next_fold_at = plan.retained + FOLD_THRESHOLD
            return False
        self._window *= 2
        return True

    def _covered(
        self, request: ProjectionRequest
    ) -> tuple[ProjectionCheckpointRow, ProjectionRequest] | None:
        row = self._stored_row()
        if row is None or not self._dependencies.eligible():
            return None
        checkpoint = self._checkpoint_for(row, request["pending"])
        reduced = checkpoint.reduce(request) if checkpoint is not None else None
        return None if reduced is None else (row, reduced)

    def _discard(self) -> None:
        # ``_rejected`` stays set: a rollback of the fold savepoint or of the
        # caller's transaction undoes this delete and brings the rejected row
        # back, and it must not be decoded and reported a second time. The
        # memo matches only that exact row, which stays stale anyway.
        self._decoded = None
        delete_projection_checkpoint(self._dependencies.connection)

    def _reject(
        self,
        row: ProjectionCheckpointRow,
        reason: str,
        error: Exception,
        *,
        reason_code: str,
    ) -> None:
        self._rejected = row
        self._decoded = None
        add_domain_breadcrumb(
            "projection.checkpoint",
            "stored checkpoint rejected",
            data={"reason": reason_code},
            level="warning",
        )
        try:
            raise StaleProjectionCheckpoint(reason) from error
        except StaleProjectionCheckpoint as stale:
            capture_exception(stale)

    def _stored_row(self) -> ProjectionCheckpointRow | None:
        row = self._dependencies.connection.execute(
            "SELECT source_base, checkpoint_base, item_ids, items_sha256 "
            "FROM projection_checkpoint WHERE slot = 1"
        ).fetchone()
        return None if row is None else ProjectionCheckpointRow(*row)

    def _checkpoint_for(
        self, row: ProjectionCheckpointRow, pending: dict[str, list[dict[str, Any]]]
    ) -> ProjectionCheckpoint | None:
        if row == self._rejected:
            return None
        if self._decoded is not None and self._decoded[0] == row:
            return self._decoded[1]
        try:
            checkpoint = record.decode(row, pending)
        except (ValueError, TypeError, KeyError) as error:
            # A row that does not decode is stale: report it once and replay
            # the full queue. The next fold deletes it.
            self._reject(
                row,
                "stored projection checkpoint does not decode",
                error,
                reason_code="decode",
            )
            return None
        if checkpoint is not None:
            self._decoded = (row, checkpoint)
        return checkpoint
