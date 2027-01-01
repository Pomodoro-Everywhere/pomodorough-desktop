from __future__ import annotations

import copy
import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .sealed_history import SEGMENTS_SCHEMA, SealedHistory, SealedRows

CoreCall = Callable[[str, dict[str, Any]], dict[str, Any]]

DEFAULT_PULL_LIMIT = 500
DEFAULT_COMPACT_TRIGGER = 1000
DEFAULT_MIN_TAIL = 200
DEFAULT_MAX_UNCOMPACTED = 5000
DEFAULT_ACTIVE_WINDOW_MS = 30 * 24 * 60 * 60 * 1000


@dataclass(frozen=True, slots=True)
class CompactionPolicy:
    trigger_row_count: int = DEFAULT_COMPACT_TRIGGER
    min_tail_events: int = DEFAULT_MIN_TAIL
    max_uncompacted_rows: int = DEFAULT_MAX_UNCOMPACTED
    active_window_ms: int = DEFAULT_ACTIVE_WINDOW_MS


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS event_log_meta (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        device_id TEXT NOT NULL,
        log_epoch INTEGER NOT NULL DEFAULT 1,
        last_seq INTEGER NOT NULL DEFAULT 0,
        next_origin_seq INTEGER NOT NULL DEFAULT 1,
        max_at_ms INTEGER NOT NULL DEFAULT 0,
        snapshot_json TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_log_synced (
        id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL DEFAULT 0,
        device_id TEXT NOT NULL,
        origin_seq INTEGER NOT NULL,
        at_ms INTEGER NOT NULL,
        action_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_log_pending (
        id TEXT PRIMARY KEY,
        device_id TEXT NOT NULL,
        origin_seq INTEGER NOT NULL UNIQUE,
        at_ms INTEGER NOT NULL,
        action_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_log_displaced (
        position INTEGER PRIMARY KEY,
        log_epoch INTEGER NOT NULL,
        event_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_log_rejected (
        position INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        payload_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_log_restamp (
        id TEXT PRIMARY KEY,
        attempts INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_log_peers (
        peer_device_id TEXT PRIMARY KEY,
        vector_clock_json TEXT NOT NULL,
        last_seen_at_ms INTEGER NOT NULL
    )
    """,
    SEGMENTS_SCHEMA,
)


_EVENT_COLUMNS = ("id", "device_id", "origin_seq", "at_ms", "action_json")


def _normalize_snapshot(snap: Any) -> Any:
    if not isinstance(snap, dict):
        return snap
    if "version" in snap and "compactedUpToSeq" in snap and "compactedAtMs" in snap:
        return snap
    return {
        "version": 2,
        "compactedUpToSeq": 0,
        "compactedAtMs": 0,
        **snap,
    }


class EventLogSyncStore:
    """SQLite-backed append-only event log delegating state transitions to Core."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        device_id: str,
        core_call: CoreCall,
        sealed_rows: SealedRows | None = None,
    ) -> None:
        self._conn = conn
        self._conn.row_factory = sqlite3.Row
        self._core_call = core_call
        self.sealed_history = SealedHistory(conn, core_call, sealed_rows or SealedRows())
        self._init_schema(device_id)

    @contextmanager
    def _tx(self) -> Iterator[None]:
        if not self._conn.in_transaction:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            return
        sp = f"evlog_{uuid.uuid4().hex}"
        self._conn.execute(f"SAVEPOINT {sp}")
        try:
            yield
            self._conn.execute(f"RELEASE SAVEPOINT {sp}")
        except BaseException:
            self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            self._conn.execute(f"RELEASE SAVEPOINT {sp}")
            raise

    def _init_schema(self, device_id: str) -> None:
        with self._tx():
            for stmt in _SCHEMA_STATEMENTS:
                self._conn.execute(stmt)
            self._conn.execute(
                "INSERT OR IGNORE INTO event_log_meta(singleton, device_id) VALUES (1, ?)",
                (device_id,),
            )

    def _meta(self) -> sqlite3.Row:
        return self._conn.execute("SELECT * FROM event_log_meta WHERE singleton = 1").fetchone()

    def snapshot(self) -> dict[str, Any] | None:
        raw = self._meta()["snapshot_json"]
        return json.loads(raw) if raw else None

    def _load_engine_state(self) -> dict[str, Any]:
        meta = self._meta()
        peers = {
            str(r["peer_device_id"]): {
                "vectorClock": json.loads(r["vector_clock_json"]),
                "lastSeenAtMs": int(r["last_seen_at_ms"]),
            }
            for r in self._conn.execute("SELECT * FROM event_log_peers").fetchall()
        }
        rejected = [
            json.loads(r["payload_json"])
            for r in self._conn.execute("SELECT payload_json FROM event_log_rejected ORDER BY position").fetchall()
        ]
        restamps = {
            str(r["id"]): int(r["attempts"])
            for r in self._conn.execute("SELECT id, attempts FROM event_log_restamp").fetchall()
        }
        return {
            "deviceId": str(meta["device_id"]),
            "logEpoch": int(meta["log_epoch"]),
            "lastSeq": int(meta["last_seq"]),
            "nextOriginSeq": int(meta["next_origin_seq"]),
            "maxAtMs": int(meta["max_at_ms"]),
            **self._log_contents(),
            "rejectedEvents": rejected,
            "peerCursors": peers,
            "restampAttempts": restamps,
        }

    def _log_contents(self) -> dict[str, Any]:
        return {
            "snapshot": _normalize_snapshot(self.snapshot()),
            "syncedEvents": {ev["id"]: ev for ev in self.synced_events()},
            "pendingEvents": {ev["id"]: ev for ev in self.pending_events()},
        }

    def _save_engine_state(self, state: dict[str, Any]) -> None:
        snap = state.get("snapshot")
        snap_json = json.dumps(snap, separators=(",", ":")) if snap is not None else None
        self._conn.execute(
            "UPDATE event_log_meta SET device_id = ?, log_epoch = ?, last_seq = ?, "
            "next_origin_seq = ?, max_at_ms = ?, snapshot_json = ? WHERE singleton = 1",
            (
                str(state["deviceId"]),
                int(state["logEpoch"]),
                int(state["lastSeq"]),
                int(state["nextOriginSeq"]),
                int(state["maxAtMs"]),
                snap_json,
            ),
        )
        self._save_events(state)
        self._save_rejected(state.get("rejectedEvents") or ())
        self._save_rows(
            "event_log_restamp",
            ("id", "attempts"),
            [(eid, int(cnt)) for eid, cnt in (state.get("restampAttempts") or {}).items()],
        )
        self._save_rows(
            "event_log_peers",
            ("peer_device_id", "vector_clock_json", "last_seen_at_ms"),
            [
                (pid, json.dumps(cur.get("vectorClock") or {}), int(cur.get("lastSeenAtMs") or 0))
                for pid, cur in (state.get("peerCursors") or {}).items()
            ],
        )

    def _save_events(self, state: dict[str, Any]) -> None:
        synced = (state.get("syncedEvents") or {}).values()
        self._save_rows(
            "event_log_synced",
            (*_EVENT_COLUMNS, "seq"),
            [(*_event_values(ev), int(ev.get("seq") or 0)) for ev in synced],
        )
        pending = (state.get("pendingEvents") or {}).values()
        self._save_rows("event_log_pending", _EVENT_COLUMNS, [_event_values(ev) for ev in pending])

    def _save_rows(self, table: str, columns: tuple[str, ...], rows: list[tuple[Any, ...]]) -> None:
        """Make the table hold exactly these rows, writing only the differences.

        The first column is the primary key. Rows that go or change are deleted before
        any insert, because renumbered pending events may trade unique origin numbers.
        """
        names = ", ".join(columns)
        stored = {row[0]: tuple(row) for row in self._conn.execute(f"SELECT {names} FROM {table}")}
        wanted = {row[0]: row for row in rows}
        self._conn.executemany(
            f"DELETE FROM {table} WHERE {columns[0]} = ?",
            [(key,) for key, row in stored.items() if wanted.get(key) != row],
        )
        self._conn.executemany(
            f"INSERT INTO {table}({names}) VALUES ({', '.join('?' * len(columns))})",
            [row for key, row in wanted.items() if stored.get(key) != row],
        )

    def _save_rejected(self, rejected: Any) -> None:
        """Rewrite the list when it changed: its order is the insertion order."""
        rows = [(item["id"], json.dumps(item, separators=(",", ":"))) for item in rejected]
        stored = self._conn.execute("SELECT id, payload_json FROM event_log_rejected ORDER BY position")
        if [tuple(row) for row in stored] == rows:
            return
        self._conn.execute("DELETE FROM event_log_rejected")
        self._conn.executemany("INSERT INTO event_log_rejected(id, payload_json) VALUES (?, ?)", rows)

    def install_seed(self, snapshot: dict[str, Any]) -> None:
        """Starts an empty log from a checkpoint. Later events are dated after it."""
        with self._tx():
            self._conn.execute(
                "UPDATE event_log_meta SET snapshot_json = ?, max_at_ms = MAX(max_at_ms, ?) "
                "WHERE singleton = 1",
                (json.dumps(snapshot, separators=(",", ":")), int(snapshot["compactedAtMs"])),
            )

    def record_local_action(
        self,
        action: dict[str, Any],
        wall_now_ms: int,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        with self._tx():
            eid = event_id or str(uuid.uuid4())
            meta = self._meta()
            # Core only needs identity/counters to mint and validate a local event (O(1)).
            slice_state = {
                "deviceId": str(meta["device_id"]),
                "logEpoch": int(meta["log_epoch"]),
                "lastSeq": int(meta["last_seq"]),
                "nextOriginSeq": int(meta["next_origin_seq"]),
                "maxAtMs": int(meta["max_at_ms"]),
            }
            if action.get("afterTimerId"):
                # An automatic break starts when its focus ended, which the log tells.
                slice_state.update(self._log_contents())
            out = self._core_call(
                "eventLog.engine.recordAction.v1",
                {
                    "state": slice_state,
                    "action": copy.deepcopy(action),
                    "nowMs": max(int(wall_now_ms), 1),
                    "eventId": eid,
                },
            )
            ev = out["event"]
            next_state = out["state"]
            self._conn.execute(
                "INSERT INTO event_log_pending(id, device_id, origin_seq, at_ms, action_json) "
                "VALUES (?, ?, ?, ?, ?)",
                _event_values(ev),
            )
            self._conn.execute(
                "UPDATE event_log_meta SET next_origin_seq = ?, max_at_ms = ? WHERE singleton = 1",
                (int(next_state["nextOriginSeq"]), int(next_state["maxAtMs"])),
            )
            return ev

    def pending_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, device_id, origin_seq, at_ms, action_json "
            "FROM event_log_pending ORDER BY origin_seq ASC"
        ).fetchall()
        return [_row_to_event(row, include_seq=False) for row in rows]

    def displaced_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT event_json FROM event_log_displaced ORDER BY position")
        return [json.loads(row["event_json"]) for row in rows]

    def rejected_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT payload_json FROM event_log_rejected ORDER BY position")
        return [json.loads(row["payload_json"]) for row in rows]

    def synced_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT seq, id, device_id, origin_seq, at_ms, action_json "
            "FROM event_log_synced ORDER BY at_ms ASC, id ASC"
        ).fetchall()
        return [_row_to_event(row, include_seq=True) for row in rows]

    def vector_clock(self) -> dict[str, int]:
        out = self._core_call("eventLog.engine.vectorClock.v1", {"state": self._load_engine_state()})
        return {str(k): int(v) for k, v in (out.get("vectorClock") or {}).items()}

    def build_sync_request(
        self, limit: int = DEFAULT_PULL_LIMIT, *, include_fingerprint: bool = False
    ) -> dict[str, Any]:
        meta = self._meta()
        req: dict[str, Any] = {
            "deviceId": str(meta["device_id"]),
            "afterSeq": int(meta["last_seq"]),
            "expectedLogEpoch": int(meta["log_epoch"]),
            "limit": limit,
            "push": self.pending_events()[:500],
        }
        if include_fingerprint:
            req["includeFingerprint"] = True
        return req

    def apply_sync_response(self, response: dict[str, Any]) -> dict[str, Any]:
        with self._tx():
            state = self._load_engine_state()
            prev_epoch = int(state["logEpoch"])
            normalized = _normalize_response(response, state)
            out = self._core_call(
                "eventLog.engine.applySyncResponse.v1",
                {"state": state, "response": normalized},
            )
            self._save_engine_state(out["state"])
            outcome = out["outcome"]
            self.archive_displaced(prev_epoch, outcome.get("displaced") or ())
        return outcome

    def archive_displaced(self, prev_epoch: int, displaced: Any) -> None:
        if not displaced:
            return
        self._conn.executemany(
            "INSERT INTO event_log_displaced(log_epoch, event_json) VALUES (?, ?)",
            ((prev_epoch, json.dumps(ev, separators=(",", ":"))) for ev in displaced),
        )

    def restore_rejected_edit(self, event_id: str, wall_now_ms: int) -> dict[str, Any]:
        with self._tx():
            out = self._core_call(
                "eventLog.engine.restoreRejected.v1",
                {
                    "state": self._load_engine_state(),
                    "eventId": event_id,
                    "newEventId": str(uuid.uuid4()),
                    "nowMs": max(int(wall_now_ms), 1),
                },
            )
            self._save_engine_state(out["state"])
            return out["restoredEvent"]

    def dismiss_rejected_edit(self, event_id: str) -> bool:
        with self._tx():
            out = self._core_call(
                "eventLog.engine.dismissRejected.v1",
                {"state": self._load_engine_state(), "eventId": event_id},
            )
            self._save_engine_state(out["state"])
            return bool(out["dismissed"])

    def rotate_device_id(self, new_device_id: str) -> int:
        with self._tx():
            out = self._core_call(
                "eventLog.engine.rotateDeviceId.v1",
                {"state": self._load_engine_state(), "newDeviceId": new_device_id},
            )
            self._save_engine_state(out["state"])
            return int(out["rebasedCount"])

    def reset_confirmed_cursor_for_heal(self) -> None:
        with self._tx():
            self._conn.execute("DELETE FROM event_log_synced")
            self._conn.execute(
                "UPDATE event_log_meta SET last_seq = 0, snapshot_json = NULL WHERE singleton = 1"
            )

    def reduce(self, now_ms: int, *, include_fingerprint: bool = False) -> dict[str, Any]:
        merged: dict[str, dict[str, Any]] = {ev["id"]: ev for ev in self.synced_events()}
        for ev in self.pending_events():
            merged[ev["id"]] = ev
        payload: dict[str, Any] = {"events": list(merged.values()), "nowMs": int(now_ms)}
        if include_fingerprint:
            payload["includeFingerprint"] = True
        snap = self.snapshot()
        if snap is not None:
            payload["snapshot"] = snap
        projection = self._core_call("eventLog.reduce.v1", payload)
        return self.sealed_history.complete(payload, projection)

    def build_iroh_hello(self, room_id: str, *, key_epoch: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"state": self._load_engine_state(), "roomId": room_id}
        if key_epoch is not None:
            payload["keyEpoch"] = int(key_epoch)
        return self._core_call("eventLog.engine.buildIrohHello.v1", payload)["hello"]

    def build_iroh_delta(
        self, room_id: str, remote_hello: dict[str, Any], *, key_epoch: int | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "state": self._load_engine_state(),
            "roomId": room_id,
            "remoteHello": remote_hello,
        }
        if key_epoch is not None:
            payload["keyEpoch"] = int(key_epoch)
        return self._core_call("eventLog.engine.buildIrohDelta.v1", payload)["delta"]

    def apply_iroh_delta(self, delta: dict[str, Any], now_ms: int) -> int:
        """Returns the number of changes: new events, and one for a new snapshot."""
        with self._tx():
            state = self._load_engine_state()
            normalized = {
                "type": delta.get("type") or "event_log_delta",
                "roomId": delta.get("roomId") or "",
                "deviceId": delta.get("deviceId") or "",
                "snapshot": _normalize_snapshot(delta.get("snapshot")),
                "events": list(delta.get("events") or ()),
                "vectorClock": dict(delta.get("vectorClock") or {}),
                "compactedClock": dict(delta.get("compactedClock") or {}),
            }
            out = self._core_call(
                "eventLog.engine.applyIrohDelta.v1",
                {
                    "state": state,
                    "delta": normalized,
                    "nowMs": max(int(now_ms), 1),
                },
            )
            self._save_engine_state(out["state"])
            new_snapshot = out["state"].get("snapshot") != state.get("snapshot")
            return int(out["acceptedCount"]) + int(new_snapshot)

    def maybe_compact_local(self, now_ms: int, policy: CompactionPolicy | None = None) -> bool:
        pol = policy or CompactionPolicy()
        with self._tx():
            out = self._core_call(
                "eventLog.engine.maybeCompact.v1",
                {
                    "state": self._load_engine_state(),
                    "nowMs": max(int(now_ms), 1),
                    "policy": {
                        "triggerRowCount": pol.trigger_row_count,
                        "minTailEvents": pol.min_tail_events,
                        "maxUncompactedRows": pol.max_uncompacted_rows,
                        "activeWindowMs": pol.active_window_ms,
                    },
                },
            )
            if out.get("compacted"):
                self._save_engine_state(out["state"])
                return True
            return False


def _normalize_response(response: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    return {
        "serverTimeMs": max(int(response.get("serverTimeMs") or state.get("maxAtMs") or 1), 1),
        "logEpoch": int(response.get("logEpoch") or state["logEpoch"]),
        "reset": bool(response.get("reset", False)),
        "headSeq": int(response.get("headSeq", state["lastSeq"])),
        "baseSeq": int(response.get("baseSeq", 0)),
        "hasMore": bool(response.get("hasMore", False)),
        "originHead": response.get("originHead"),
        "snapshot": _normalize_snapshot(response.get("snapshot")),
        "acks": list(response.get("acks") or ()),
        "events": list(response.get("events") or ()),
        "fingerprint": response.get("fingerprint"),
        # Core folds the same confirmed events as the server and compares afterwards.
        "compactedSeq": response.get("compactedSeq"),
    }


def _event_values(event: dict[str, Any]) -> tuple[Any, ...]:
    """Values for _EVENT_COLUMNS."""
    return (
        event["id"],
        event["deviceId"],
        int(event["originSeq"]),
        int(event["atMs"]),
        json.dumps(event["action"], separators=(",", ":"), sort_keys=True),
    )


def _row_to_event(row: sqlite3.Row, include_seq: bool) -> dict[str, Any]:
    event: dict[str, Any] = {
        "id": str(row["id"]),
        "deviceId": str(row["device_id"]),
        "originSeq": int(row["origin_seq"]),
        "atMs": int(row["at_ms"]),
        "action": json.loads(row["action_json"]),
    }
    if include_seq and int(row["seq"]) > 0:
        event["seq"] = int(row["seq"])
    return event
