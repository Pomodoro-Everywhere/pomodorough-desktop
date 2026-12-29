from __future__ import annotations

import copy
import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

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
    CREATE TABLE IF NOT EXISTS event_log_peers (
        peer_device_id TEXT PRIMARY KEY,
        vector_clock_json TEXT NOT NULL,
        last_seen_at_ms INTEGER NOT NULL
    )
    """,
)


class EventLogSyncStore:
    """SQLite-backed append-only event log shared by HTTP Sync v2 and Iroh v3."""

    def __init__(self, conn: sqlite3.Connection, device_id: str, core_call: CoreCall) -> None:
        self._conn = conn
        self._conn.row_factory = sqlite3.Row
        self._core_call = core_call
        self._init_schema(device_id)

    @contextmanager
    def _tx(self) -> Iterator[None]:
        if not self._conn.in_transaction:
            with self._conn:
                yield
            return
        sp = f"evlog_{uuid.uuid4().hex}"
        self._conn.execute(f"SAVEPOINT {sp}")
        try:
            yield
        except BaseException:
            self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            self._conn.execute(f"RELEASE SAVEPOINT {sp}")
            raise
        self._conn.execute(f"RELEASE SAVEPOINT {sp}")

    def _init_schema(self, device_id: str) -> None:
        with self._tx():
            for stmt in _SCHEMA_STATEMENTS:
                self._conn.execute(stmt)
            self._conn.execute(
                "INSERT OR IGNORE INTO event_log_meta(singleton, device_id) VALUES (1, ?)",
                (device_id,),
            )

    def _meta(self) -> sqlite3.Row:
        return self._conn.execute(
            "SELECT * FROM event_log_meta WHERE singleton = 1"
        ).fetchone()

    def snapshot(self) -> dict[str, Any] | None:
        raw = self._meta()["snapshot_json"]
        return json.loads(raw) if raw else None

    def record_local_action(
        self,
        action: dict[str, Any],
        wall_now_ms: int,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        with self._tx():
            meta = self._meta()
            at_ms = max(int(wall_now_ms), int(meta["max_at_ms"]) + 1, 1)
            origin_seq = int(meta["next_origin_seq"])
            device_id = str(meta["device_id"])
            eid = event_id or str(uuid.uuid4())
            action_json = json.dumps(action, separators=(",", ":"), sort_keys=True)
            self._conn.execute(
                "INSERT INTO event_log_pending(id, device_id, origin_seq, at_ms, action_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (eid, device_id, origin_seq, at_ms, action_json),
            )
            self._conn.execute(
                "UPDATE event_log_meta SET next_origin_seq = ?, max_at_ms = ? WHERE singleton = 1",
                (origin_seq + 1, at_ms),
            )
        return {
            "id": eid,
            "deviceId": device_id,
            "originSeq": origin_seq,
            "atMs": at_ms,
            "action": copy.deepcopy(action),
        }

    def pending_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, device_id, origin_seq, at_ms, action_json "
            "FROM event_log_pending ORDER BY origin_seq ASC"
        ).fetchall()
        return [_row_to_event(row, include_seq=False) for row in rows]

    def displaced_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT event_json FROM event_log_displaced ORDER BY position")
        return [json.loads(row["event_json"]) for row in rows]

    def synced_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT seq, id, device_id, origin_seq, at_ms, action_json "
            "FROM event_log_synced ORDER BY at_ms ASC, id ASC"
        ).fetchall()
        return [_row_to_event(row, include_seq=True) for row in rows]

    def vector_clock(self) -> dict[str, int]:
        snap = self.snapshot()
        clock: dict[str, int] = {str(dev): int(seq) for dev, seq in (snap or {}).get("vectorClock", {}).items()}
        by_device: dict[str, set[int]] = {}
        for table in ("event_log_synced", "event_log_pending"):
            rows = self._conn.execute(f"SELECT device_id, origin_seq FROM {table}").fetchall()
            for row in rows:
                by_device.setdefault(str(row["device_id"]), set()).add(int(row["origin_seq"]))
        for dev, seqs in by_device.items():
            head = clock.get(dev, 0)
            while head + 1 in seqs:
                head += 1
            if head > 0:
                clock[dev] = head
        return clock

    def build_sync_request(self, limit: int = DEFAULT_PULL_LIMIT) -> dict[str, Any]:
        meta = self._meta()
        return {
            "deviceId": str(meta["device_id"]),
            "afterSeq": int(meta["last_seq"]),
            "expectedLogEpoch": int(meta["log_epoch"]),
            "limit": limit,
            "push": self.pending_events()[:500],
        }

    def apply_sync_response(self, response: dict[str, Any]) -> dict[str, Any]:
        with self._tx():
            meta = self._meta()
            device_id = str(meta["device_id"])
            log_epoch = int(meta["log_epoch"])
            last_seq = int(meta["last_seq"])
            complete_reset = response.get("reset") and not response.get("hasMore")
            replaced = response.get("reset") and int(response.get("logEpoch", log_epoch)) != log_epoch
            displaced = self._replace_epoch(response) if replaced else {}
            next_origin_seq = (int(response.get("originHead", 0)) + 1
                               if complete_reset or replaced else int(meta["next_origin_seq"]))
            max_at_ms = int(meta["max_at_ms"])
            snapshot_json = meta["snapshot_json"]
            if response.get("reset") or response.get("snapshot") is not None:
                snap = response.get("snapshot")
                snapshot_json = json.dumps(snap, separators=(",", ":")) if snap else None
                self._conn.execute("DELETE FROM event_log_synced")
                if snap:
                    self._prune_covered(snap.get("vectorClock", {}), server_confirmed=True)
                log_epoch = int(response.get("logEpoch", log_epoch))
                last_seq = int(response.get("baseSeq", 0))
                if snap and int(snap.get("compactedAtMs") or 0) > max_at_ms:
                    max_at_ms = int(snap["compactedAtMs"])
            for ev in response.get("events", []):
                self._upsert_synced_event(ev)
                self._conn.execute(
                    "DELETE FROM event_log_pending WHERE id = ? AND device_id = ? AND origin_seq = ?",
                    (ev["id"], ev["deviceId"], ev["originSeq"]),
                )
                last_seq = max(last_seq, int(ev.get("seq") or 0))
                max_at_ms = max(max_at_ms, int(ev["atMs"]))
            rejected = self._apply_receipts(response, bool(complete_reset and response.get("headSeq") == 0))
            next_origin_seq = max(next_origin_seq, self._max_own_origin_seq(device_id, snapshot_json) + 1)
            self._conn.execute(
                "UPDATE event_log_meta SET log_epoch = ?, last_seq = ?, next_origin_seq = ?, "
                "max_at_ms = ?, snapshot_json = ? WHERE singleton = 1",
                (log_epoch, last_seq, next_origin_seq, max_at_ms, snapshot_json),
            )
        return {
            "rejected": self._rejections(rejected, displaced),
            "hasMore": bool(response.get("hasMore", False)),
            "headSeq": int(response.get("headSeq", last_seq)),
        }

    def _replace_epoch(self, response: dict[str, Any]) -> dict[str, Any]:
        accepted = {ack["id"] for ack in response.get("acks", []) if ack["status"] == "accepted"}
        self._conn.execute("DELETE FROM event_log_peers")
        displaced = {ev["id"]: ev for ev in self.pending_events() if ev["id"] not in accepted}
        epoch = self._meta()["log_epoch"]
        self._conn.executemany(
            "INSERT INTO event_log_displaced(log_epoch, event_json) VALUES (?, ?)",
            ((epoch, json.dumps(event, separators=(",", ":"))) for event in displaced.values()),
        )
        self._conn.executemany("DELETE FROM event_log_pending WHERE id = ?", [(key,) for key in displaced])
        return displaced

    @staticmethod
    def _rejections(rejected: list[dict[str, Any]], displaced: dict[str, Any]) -> list[dict[str, Any]]:
        receipts = {ack["id"]: ack for ack in rejected}
        for key, event in displaced.items():
            ack = receipts.get(key, {"id": key, "status": "rejected", "reason": "log epoch mismatch"})
            receipts[key] = {**ack, "event": event}
        return list(receipts.values())

    def _apply_receipts(self, response: dict[str, Any], empty_reset: bool) -> list[dict[str, Any]]:
        rejected = []
        for ack in response.get("acks", []):
            status = ack.get("status")
            if status == "rejected":
                rejected.append(ack)
            elif status == "duplicate" or (status == "accepted" and not empty_reset):
                # A push can be acknowledged several pages before its delta arrives.
                continue
            elif status != "accepted":
                raise ValueError("Unknown sync acknowledgement")
            self._conn.execute("DELETE FROM event_log_pending WHERE id = ?", (ack["id"],))
        return rejected

    def reduce(self, now_ms: int) -> dict[str, Any]:
        merged: dict[str, dict[str, Any]] = {ev["id"]: ev for ev in self.synced_events()}
        for ev in self.pending_events():
            merged[ev["id"]] = ev
        payload: dict[str, Any] = {"events": list(merged.values()), "nowMs": int(now_ms)}
        snap = self.snapshot()
        if snap is not None:
            payload["snapshot"] = snap
        return self._core_call("eventLog.reduce.v1", payload)

    def build_iroh_hello(self, room_id: str) -> dict[str, Any]:
        snap = self.snapshot()
        return {
            "type": "event_log_hello",
            "roomId": room_id,
            "deviceId": str(self._meta()["device_id"]),
            "vectorClock": self.vector_clock(),
            "compactedClock": dict((snap or {}).get("vectorClock", {})),
        }

    def build_iroh_delta(self, room_id: str, remote_hello: dict[str, Any]) -> dict[str, Any]:
        snap = self.snapshot()
        local_clock = self.vector_clock()
        local_compacted = dict((snap or {}).get("vectorClock", {}))
        plan = self._core_call(
            "eventLog.planPeerDelta.v1",
            {
                "localClock": local_clock,
                "localCompactedClock": local_compacted,
                "remoteClock": remote_hello.get("vectorClock", {}),
                "remoteCompactedClock": remote_hello.get("compactedClock", {}),
            },
        )
        send_after: dict[str, int] = plan.get("sendAfter", {})
        all_events = {ev["id"]: ev for ev in self.synced_events()}
        for ev in self.pending_events():
            all_events[ev["id"]] = ev
        delta_events = sorted(
            (
                ev
                for ev in all_events.values()
                if ev["deviceId"] in send_after and ev["originSeq"] > send_after[ev["deviceId"]]
            ),
            key=lambda ev: (str(ev["deviceId"]), int(ev["originSeq"]), str(ev["id"])),
        )
        return {
            "type": "event_log_delta",
            "roomId": room_id,
            "deviceId": str(self._meta()["device_id"]),
            "snapshot": snap if plan.get("sendSnapshot") else None,
            "events": delta_events,
            "vectorClock": local_clock,
            "compactedClock": local_compacted,
        }

    def apply_iroh_delta(self, delta: dict[str, Any], now_ms: int) -> None:
        with self._tx():
            meta = self._meta()
            device_id = str(meta["device_id"])
            max_at_ms = int(meta["max_at_ms"])
            next_origin_seq = int(meta["next_origin_seq"])
            snapshot_json = meta["snapshot_json"]
            snap = json.loads(snapshot_json) if snapshot_json else None
            incoming_snap = delta.get("snapshot")
            if incoming_snap is not None:
                snap = (
                    self._core_call("eventLog.mergeSnapshots.v1", {"left": snap, "right": incoming_snap})["snapshot"]
                    if snap is not None
                    else incoming_snap
                )
                snapshot_json = json.dumps(snap, separators=(",", ":"))
                self._conn.execute(
                    "UPDATE event_log_meta SET snapshot_json = ? WHERE singleton = 1",
                    (snapshot_json,),
                )
                self._prune_covered(snap.get("vectorClock", {}))
            if snap is not None:
                max_at_ms = max(max_at_ms, int(snap.get("compactedAtMs") or 0))
            compacted = (snap or {}).get("vectorClock", {})
            for ev in delta.get("events", []):
                if int(ev["originSeq"]) <= int(compacted.get(ev["deviceId"], 0)):
                    continue
                self._upsert_synced_event(ev)
                max_at_ms = max(max_at_ms, int(ev["atMs"]))
            peer_id = delta.get("deviceId")
            if peer_id:
                self._conn.execute(
                    "INSERT INTO event_log_peers(peer_device_id, vector_clock_json, last_seen_at_ms) "
                    "VALUES (?, ?, ?) ON CONFLICT(peer_device_id) DO UPDATE SET "
                    "vector_clock_json = excluded.vector_clock_json, last_seen_at_ms = excluded.last_seen_at_ms",
                    (peer_id, json.dumps(delta.get("vectorClock", {})), int(now_ms)),
                )
            next_origin_seq = max(next_origin_seq, self._max_own_origin_seq(device_id, snapshot_json) + 1)
            self._conn.execute(
                "UPDATE event_log_meta SET next_origin_seq = ?, max_at_ms = ? WHERE singleton = 1",
                (next_origin_seq, max_at_ms),
            )

    def maybe_compact_local(self, now_ms: int, policy: CompactionPolicy | None = None) -> bool:
        pol = policy or CompactionPolicy()
        synced = self.synced_events()
        if len(synced) < pol.trigger_row_count or len(synced) <= pol.min_tail_events:
            return False
        force = len(synced) >= pol.max_uncompacted_rows
        safe_clock = None if force else self._peer_safe_clock(now_ms, pol.active_window_ms)
        candidates = [
            ev
            for ev in synced[: len(synced) - pol.min_tail_events]
            if force or int(ev["originSeq"]) <= int((safe_clock or {}).get(ev["deviceId"], 0))
        ]
        if not candidates:
            return False
        meta = self._meta()
        payload: dict[str, Any] = {
            "events": candidates,
            "compactedUpToSeq": int(meta["last_seq"]),
            "nowMs": int(now_ms),
        }
        snap = self.snapshot()
        if snap is not None:
            payload["snapshot"] = snap
        new_snap = self._core_call("eventLog.compact.v1", payload)["snapshot"]
        with self._conn:
            self._conn.execute(
                "UPDATE event_log_meta SET snapshot_json = ? WHERE singleton = 1",
                (json.dumps(new_snap, separators=(",", ":")),),
            )
            self._prune_covered(new_snap.get("vectorClock", {}))
        return True

    def _peer_safe_clock(self, now_ms: int, active_window_ms: int) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT vector_clock_json FROM event_log_peers WHERE last_seen_at_ms >= ?",
            (int(now_ms) - int(active_window_ms),),
        ).fetchall()
        peer_clocks = [json.loads(row["vector_clock_json"]) for row in rows]
        safe: dict[str, int] = {}
        for dev, seq in self.vector_clock().items():
            bound = seq
            for peer_clock in peer_clocks:
                bound = min(bound, int(peer_clock.get(dev, 0)))
            safe[dev] = bound
        return safe

    def _max_own_origin_seq(self, device_id: str, snapshot_json: str | None) -> int:
        snap = json.loads(snapshot_json) if snapshot_json else None
        max_seq = int((snap or {}).get("vectorClock", {}).get(device_id, 0))
        for table in ("event_log_synced", "event_log_pending"):
            row = self._conn.execute(
                f"SELECT MAX(origin_seq) AS max_seq FROM {table} WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            if row and row["max_seq"] is not None:
                max_seq = max(max_seq, int(row["max_seq"]))
        return max_seq

    def _upsert_synced_event(self, ev: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO event_log_synced(id, seq, device_id, origin_seq, at_ms, action_json) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET seq = MAX(seq, excluded.seq)",
            (
                ev["id"],
                int(ev.get("seq") or 0),
                ev["deviceId"],
                int(ev["originSeq"]),
                int(ev["atMs"]),
                json.dumps(ev["action"], separators=(",", ":"), sort_keys=True),
            ),
        )

    def _prune_covered(self, compacted_clock: dict[str, int], *, server_confirmed: bool = False) -> None:
        for dev, seq in compacted_clock.items():
            self._conn.execute(
                "DELETE FROM event_log_synced WHERE device_id = ? AND origin_seq <= ?",
                (dev, int(seq)),
            )
            if server_confirmed:
                self._conn.execute(
                    "DELETE FROM event_log_pending WHERE device_id = ? AND origin_seq <= ?",
                    (dev, int(seq)),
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
