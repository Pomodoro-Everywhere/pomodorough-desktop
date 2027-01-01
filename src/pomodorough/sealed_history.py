"""History that the server sealed into monthly segments outside the event log snapshot."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from .shared_core import SharedCoreInputTooLargeError

CoreCall = Callable[[str, dict[str, Any]], dict[str, Any]]

# Leaves room for the snapshot and the events in each projection call.
MAX_PROJECTED_SEGMENT_CHARS = 4 * 1024 * 1024

SEGMENTS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS event_log_segments (
        segment_id TEXT PRIMARY KEY,
        body_json TEXT NOT NULL
    )
"""


def segment_refs(snapshot: Any) -> dict[str, Any]:
    refs = snapshot.get("historySegments") if isinstance(snapshot, dict) else None
    return refs if isinstance(refs, dict) else {}


def _refs_after_page(page: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    if page.get("reset") or page.get("snapshot") is not None:
        return segment_refs(page.get("snapshot"))
    return current


def _renaming_inputs(snapshot: dict[str, Any], events: list[dict[str, Any]]) -> list[Any] | None:
    """Only renames change sealed rows. They depend on the tasks and on the task events around them."""
    task_events = [
        event for event in events if str(event["action"].get("type")).startswith("task.")
    ]
    renames = snapshot.get("renames")
    if not renames and all(event["action"]["type"] != "task.rename" for event in task_events):
        return None
    return [renames, snapshot.get("tasks"), snapshot.get("vectorClock"), task_events]


@dataclass(frozen=True, slots=True)
class HeldSegments:
    """Lets the network worker choose the segments to download along with a page."""

    segment_ids: frozenset[str]
    current_refs: dict[str, Any]

    def missing_for(self, page: dict[str, Any]) -> list[str]:
        return sorted(_refs_after_page(page, self.current_refs).keys() - self.segment_ids)


@dataclass(frozen=True, slots=True)
class DownloadedSegments:
    """The bodies a page needs, and when the page itself arrived, before their download."""

    bodies: dict[str, Any]
    page_received_monotonic_ms: int


@dataclass(slots=True)
class SealedRows:
    """The last projected rows, kept in memory because sealed months rarely change."""

    key: str = ""
    rows: list[dict[str, Any]] = field(default_factory=list)


class SealedHistory:
    """Stores verified segments and puts their rows in front of the recent history."""

    def __init__(self, conn: sqlite3.Connection, core_call: CoreCall, rows: SealedRows) -> None:
        self._conn = conn
        self._core_call = core_call
        self._rows = rows

    def held_ids(self) -> frozenset[str]:
        return frozenset(
            row[0] for row in self._conn.execute("SELECT segment_id FROM event_log_segments")
        )

    def store_for_page(
        self, page: dict[str, Any], current_refs: dict[str, Any], bodies: dict[str, Any]
    ) -> None:
        """Refuses a page whose sealed history is not complete and verified."""
        held = self.held_ids()
        for segment_id, ref in _refs_after_page(page, current_refs).items():
            if segment_id in held:
                continue
            if segment_id not in bodies:
                raise ValueError("Missing sealed history.")
            self._core_call(
                "eventLog.projectSegments.v1",
                {"segments": [bodies[segment_id]], "expectedRefs": [ref]},
            )
            self._conn.execute(
                "INSERT INTO event_log_segments(segment_id, body_json) VALUES (?, ?)",
                (segment_id, json.dumps(bodies[segment_id], separators=(",", ":"))),
            )

    def keep_only(self, segment_ids: Iterable[str]) -> None:
        self._conn.executemany(
            "DELETE FROM event_log_segments WHERE segment_id = ?",
            [(segment_id,) for segment_id in self.held_ids() - set(segment_ids)],
        )

    def complete(self, reduce_input: dict[str, Any], projection: dict[str, Any]) -> dict[str, Any]:
        """Returns the recent history alone when a segment is missing."""
        refs = segment_refs(reduce_input.get("snapshot"))
        if not projection.get("historySegments") or refs.keys() - self.held_ids():
            return projection
        projection = self._restore_required(reduce_input, projection)
        # Sealing archives only sessions that ended before every retained session started.
        history = self._project(reduce_input, projection.get("historySegments") or [])
        return {**projection, "history": history + projection["history"]}

    def _restore_required(
        self, reduce_input: dict[str, Any], projection: dict[str, Any]
    ) -> dict[str, Any]:
        """Gives Core the sealed months that a late event reaches, until it asks for no more.

        When they do not fit in one request, the last projection stays valid and the event waits.
        """
        required = projection.get("historyRequiredSegmentIds") or []
        while required:
            request = {**reduce_input, "segments": self._bodies(required)}
            supplied = len(required)
            try:
                projection = self._core_call("eventLog.reduce.v1", request)
            except SharedCoreInputTooLargeError:
                return projection
            required = projection.get("historyRequiredSegmentIds") or []
            if required and len(required) <= supplied:
                raise ValueError("Core asks for the same sealed months again.")
        return projection

    def _project(
        self, reduce_input: dict[str, Any], history_segments: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """The rows of the months that are still sealed, oldest first."""
        snapshot, events = reduce_input["snapshot"], reduce_input["events"]
        key = json.dumps([history_segments, _renaming_inputs(snapshot, events)], sort_keys=True)
        if self._rows.key != key:
            batches = list(self._batches(history_segments))
            rows = [
                row
                for refs in batches
                for row in self._core_call(
                    "eventLog.projectSegments.v1",
                    {
                        "segments": self._bodies(ref["segmentId"] for ref in refs),
                        "expectedRefs": refs,
                        "historySegments": history_segments,
                        "snapshot": snapshot,
                        "events": events,
                    },
                )["history"]
            ]
            if len(batches) > 1:
                rows.sort(key=lambda row: (row["endedAt"], row["timerId"]))
            self._rows.key, self._rows.rows = key, rows
        return [dict(row) for row in self._rows.rows]

    def _batches(self, refs: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
        """Splits the months so that each projection call fits in the input limit of Core."""
        sizes = dict(
            self._conn.execute("SELECT segment_id, LENGTH(body_json) FROM event_log_segments")
        )
        batch: list[dict[str, Any]] = []
        batch_size = 0
        for ref in refs:
            size = sizes[ref["segmentId"]]
            if batch and batch_size + size > MAX_PROJECTED_SEGMENT_CHARS:
                yield batch
                batch, batch_size = [], 0
            batch.append(ref)
            batch_size += size
        if batch:
            yield batch

    def _bodies(self, segment_ids: Iterable[str]) -> list[dict[str, Any]]:
        query = "SELECT body_json FROM event_log_segments WHERE segment_id = ?"
        return [
            json.loads(self._conn.execute(query, (segment_id,)).fetchone()[0])
            for segment_id in segment_ids
        ]
