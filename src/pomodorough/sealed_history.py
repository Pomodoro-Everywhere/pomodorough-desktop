"""History that the server sealed into monthly segments outside the event log snapshot."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

CoreCall = Callable[[str, dict[str, Any]], dict[str, Any]]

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
        if projection.get("historyRequiredEventIds"):
            return self._core_call(
                "eventLog.reduce.v1", {**reduce_input, "segments": self._bodies(refs)}
            )
        # Sealing archives only sessions that ended before every retained session started.
        history = self._project(reduce_input, refs) + projection["history"]
        return {**projection, "history": history}

    def _project(self, reduce_input: dict[str, Any], refs: dict[str, Any]) -> list[dict[str, Any]]:
        snapshot, events = reduce_input["snapshot"], reduce_input["events"]
        # Only a rename changes sealed rows. A pending one depends on the events around it.
        renaming = any(event["action"].get("type") == "task.rename" for event in events)
        key = json.dumps(
            [refs, snapshot.get("renames"), [snapshot.get("vectorClock"), events] if renaming else None],
            sort_keys=True,
        )
        if self._rows.key != key:
            projected = self._core_call(
                "eventLog.projectSegments.v1",
                {
                    "segments": self._bodies(refs),
                    "expectedRefs": list(refs.values()),
                    "snapshot": snapshot,
                    "events": events,
                },
            )
            self._rows.key, self._rows.rows = key, projected["history"]
        return [dict(row) for row in self._rows.rows]

    def _bodies(self, refs: dict[str, Any]) -> list[dict[str, Any]]:
        rows = dict(
            self._conn.execute("SELECT segment_id, body_json FROM event_log_segments").fetchall()
        )
        return [json.loads(rows[segment_id]) for segment_id in refs]
