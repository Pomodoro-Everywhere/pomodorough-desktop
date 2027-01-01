from __future__ import annotations

import copy
import sqlite3
from pathlib import Path
from typing import Any

from pomodorough.event_log_sync import CompactionPolicy, EventLogSyncStore
from pomodorough.shared_core import SharedCore


def _make_core() -> SharedCore:
    return SharedCore()


def _make_store(device_id: str, core: SharedCore) -> EventLogSyncStore:
    conn = sqlite3.connect(":memory:")
    return EventLogSyncStore(conn, device_id, core.dispatch)


def test_delivery_without_repeated_ack_and_paginated_reset() -> None:
    store = _make_store("desktop", _make_core())
    action = {"type": "pref.autoStart", "enabled": True}
    event = store.record_local_action(action, 1_766_728_800_000)
    store.apply_sync_response({"acks": [{"id": event["id"], "status": "duplicate"}]})
    assert store.pending_events() == [event]
    store.apply_sync_response({"events": [{**event, "seq": 1}]})
    assert store.pending_events() == []
    store.apply_sync_response({"reset": True, "hasMore": True, "headSeq": 2})
    second = store.record_local_action(action, 1_766_728_800_001)
    assert second["originSeq"] == 2
    store.apply_sync_response({"baseSeq": 2, "snapshot": {"vectorClock": {"desktop": 2}}})
    assert store.pending_events() == []


def test_epoch_change_rejects_overflow_and_restarts_origin(tmp_path: Path) -> None:
    core = _make_core()
    path = tmp_path / "events.db"
    conn = sqlite3.connect(path)
    store = EventLogSyncStore(conn, "desktop", core.dispatch)
    action = {"type": "pref.autoStart", "enabled": True}
    events = [store.record_local_action(action, 1000) for _ in range(501)]
    result = store.apply_sync_response({
        "reset": True, "logEpoch": 2, "hasMore": True, "headSeq": 2,
        "acks": [{"id": event["id"], "status": "rejected"} for event in events[:500]],
    })
    assert {ack["id"] for ack in result["rejected"]} == {event["id"] for event in events}
    conn.close()
    conn = sqlite3.connect(path)
    store = EventLogSyncStore(conn, "desktop", core.dispatch)
    assert store.displaced_events() == events
    assert store.build_sync_request()["push"] == []
    store.apply_sync_response({"logEpoch": 2, "hasMore": False})
    assert store.record_local_action(action, 2000)["originSeq"] == 1
    restored = store.apply_sync_response({
        "reset": True, "logEpoch": 1, "hasMore": True, "headSeq": 2, "originHead": 2,
    })
    assert len(restored["rejected"]) == 1
    assert store.record_local_action(action, 3000)["originSeq"] == 3
    assert store.displaced_events() == events + [restored["rejected"][0]["event"]]
    conn.close()


def test_push_pages_retained_acknowledgements() -> None:
    store = _make_store("desktop", _make_core())
    action = {"type": "pref.autoStart", "enabled": True}
    batch = [store.record_local_action(action, 1_766_728_800_000) for _ in range(500)]
    acks = [{"id": event["id"], "status": "accepted", "seq": 1001 + i}
            for i, event in enumerate(batch)]
    store.apply_sync_response({"acks": acks, "headSeq": 1500, "hasMore": True})
    extra = store.record_local_action(action, 1_766_728_801_000)
    assert store.build_sync_request()["push"] == batch
    store.apply_sync_response({"acks": acks, "headSeq": 1500, "events": [
        {**event, "seq": ack["seq"]} for event, ack in zip(batch, acks, strict=True)
    ]})
    assert store.build_sync_request()["push"] == [extra]


def test_restarted_peer_requests_missing_origin_after_newer_event(tmp_path: Path) -> None:
    core = _make_core()
    sender = _make_store("origin", core)
    path = tmp_path / "receiver.db"
    conn = sqlite3.connect(path)
    receiver = EventLogSyncStore(conn, "other", core.dispatch)
    now = 1_766_728_800_000
    first = sender.record_local_action({"type": "pref.autoStart", "enabled": True}, now)
    second = sender.record_local_action({"type": "pref.autoStart", "enabled": False}, now + 1)
    receiver.apply_iroh_delta({"events": [second]}, now + 2)
    conn.close()
    conn = sqlite3.connect(path)
    restarted = EventLogSyncStore(conn, "other", core.dispatch)
    delta = sender.build_iroh_delta("room", restarted.build_iroh_hello("room"))
    assert delta["events"] == [first, second]
    restarted.apply_iroh_delta(delta, now + 3)
    assert restarted.build_iroh_hello("room")["vectorClock"] == {"origin": 2}
    assert sender.build_iroh_delta("room", restarted.build_iroh_hello("room"))["events"] == []
    conn.close()


def test_ack_before_delta_survives_restart(tmp_path: Path) -> None:
    core = _make_core()
    path = tmp_path / "events.db"
    now = 1_766_728_800_000
    conn = sqlite3.connect(path)
    store = EventLogSyncStore(conn, "desktop", core.dispatch)
    event = store.record_local_action({"type": "pref.autoStart", "enabled": True}, now)
    other = {**event, "id": "other", "deviceId": "phone", "atMs": now - 1, "seq": 1,
             "action": {"type": "pref.autoStart", "enabled": False}}
    store.apply_sync_response({
        "logEpoch": 1, "headSeq": 2, "hasMore": True, "events": [other],
        "acks": [{"id": event["id"], "status": "accepted", "seq": 2}],
    })
    conn.close()
    conn = sqlite3.connect(path)
    store = EventLogSyncStore(conn, "desktop", core.dispatch)
    assert store.build_sync_request()["afterSeq"] == 1
    assert store.reduce(now)["autoStartBreaks"] is True
    store.apply_sync_response({
        "logEpoch": 1, "headSeq": 2, "hasMore": False, "events": [{**event, "seq": 2}],
        "acks": [{"id": event["id"], "status": "duplicate", "seq": 2}],
    })
    assert store.pending_events() == []
    assert store.reduce(now)["autoStartBreaks"] is True
    conn.close()


def test_desktop_sync_v2_server_delta_and_compaction_roundtrip() -> None:
    core = _make_core()
    base_ms = 1_766_728_800_000
    task_a = core.dispatch("task.identity.v1", {"title": "Ship Sync v2"})["id"]

    dev1 = _make_store("desktop-dev-1", core)
    dev2 = _make_store("desktop-dev-2", core)

    ev1 = dev1.record_local_action({"type": "task.upsert", "taskId": task_a, "title": "Ship Sync v2"}, base_ms + 1000)
    ev2 = dev1.record_local_action({"type": "task.complete", "taskId": task_a, "done": True}, base_ms + 2000)
    req1 = dev1.build_sync_request()
    assert req1["afterSeq"] == 0
    assert len(req1["push"]) == 2

    # Simulated server assigns seq 1, 2.
    server_events = [
        {**ev1, "seq": 1},
        {**ev2, "seq": 2},
    ]
    res1 = dev1.apply_sync_response({
        "serverTimeMs": base_ms + 3000,
        "logEpoch": 1,
        "reset": False,
        "headSeq": 2,
        "baseSeq": 0,
        "hasMore": False,
        "snapshot": None,
        "acks": [{"id": ev1["id"], "status": "accepted", "seq": 1}, {"id": ev2["id"], "status": "accepted", "seq": 2}],
        "events": server_events,
    })
    assert res1["rejected"] == []
    assert dev1.pending_events() == []
    assert dev1.build_sync_request()["afterSeq"] == 2

    # Dev2 pulls incremental delta.
    dev2.apply_sync_response({
        "serverTimeMs": base_ms + 4000,
        "logEpoch": 1,
        "reset": False,
        "headSeq": 2,
        "baseSeq": 0,
        "hasMore": False,
        "snapshot": None,
        "acks": [],
        "events": server_events,
    })
    r1 = dev1.reduce(base_ms + 5000)
    r2 = dev2.reduce(base_ms + 5000)
    assert r1["tasks"] == r2["tasks"]
    assert r1["taskCompletions"] == r2["taskCompletions"]
    assert r1["taskCompletions"][0]["done"] is True


def test_desktop_iroh_v3_compaction_and_long_offline_peer_catchup() -> None:
    core = _make_core()
    base_ms = 1_766_728_800_000
    t_old = core.dispatch("task.identity.v1", {"title": "Old Task"})["id"]
    t_new = core.dispatch("task.identity.v1", {"title": "New Task"})["id"]

    peer_a = _make_store("desktop-peer-a", core)
    peer_b = _make_store("desktop-peer-b", core)
    peer_offline = _make_store("desktop-peer-off", core)

    # Seed initial events on peer_a and sync to peer_b + peer_offline.
    peer_a.record_local_action({"type": "task.upsert", "taskId": t_old, "title": "Old Task"}, base_ms + 1000)
    peer_a.record_local_action({"type": "pref.autoStart", "enabled": True}, base_ms + 2000)
    for peer in (peer_b, peer_offline):
        delta = peer_a.build_iroh_delta("room-z", peer.build_iroh_hello("room-z"))
        peer.apply_iroh_delta(delta, base_ms + 3000)
        back = peer.build_iroh_delta("room-z", peer_a.build_iroh_hello("room-z"))
        peer_a.apply_iroh_delta(back, base_ms + 3000)

    # 45 days later: peer_a deletes t_old, adds t_new, finishes focus timer, syncs to peer_b, then shrinks DB.
    later_ms = base_ms + 45 * 24 * 60 * 60 * 1000
    peer_a.record_local_action({"type": "task.delete", "taskId": t_old}, later_ms)
    peer_a.record_local_action({"type": "task.upsert", "taskId": t_new, "title": "New Task"}, later_ms + 1000)
    peer_a.record_local_action(
        {"type": "timer.start", "timerId": "tm-1", "phase": "focus", "plannedDurationMs": 60_000, "taskId": t_new},
        later_ms + 2000,
    )
    peer_a.record_local_action({"type": "timer.finish", "timerId": "tm-1"}, later_ms + 50_000)

    # Confirm pending into synced on peer_a (in Iroh-only rooms, local ops are stored as synced or pending).
    delta_ab = peer_a.build_iroh_delta("room-z", peer_b.build_iroh_hello("room-z"))
    peer_b.apply_iroh_delta(delta_ab, later_ms + 60_000)
    # Mirror peer_b's synced copy back to peer_a and compact peer_b.
    delta_ba = peer_b.build_iroh_delta("room-z", peer_a.build_iroh_hello("room-z"))
    peer_a.apply_iroh_delta(delta_ba, later_ms + 60_000)
    # Compact peer_b (peer_b has 6 rows in synced_events; peer_a already has them all; peer_offline is >30d stale).
    compacted = peer_b.maybe_compact_local(
        later_ms + 65_000,
        CompactionPolicy(trigger_row_count=4, min_tail_events=1, max_uncompacted_rows=100),
    )
    assert compacted is True
    assert len(peer_b.synced_events()) == 1

    # peer_offline worked on day 10: stale upsert of t_old + valid offline focus timer!
    day10_ms = base_ms + 10 * 24 * 60 * 60 * 1000
    peer_offline.record_local_action({"type": "task.upsert", "taskId": t_old, "title": "Old Task"}, day10_ms)
    peer_offline.record_local_action(
        {"type": "timer.start", "timerId": "tm-off", "phase": "focus", "plannedDurationMs": 60_000},
        day10_ms + 1000,
    )
    peer_offline.record_local_action({"type": "timer.finish", "timerId": "tm-off"}, day10_ms + 40_000)

    # peer_offline reconnects to compacted peer_b!
    delta_bo = peer_b.build_iroh_delta("room-z", peer_offline.build_iroh_hello("room-z"))
    assert delta_bo["snapshot"] is not None
    peer_offline.apply_iroh_delta(delta_bo, later_ms + 70_000)

    delta_ob = peer_offline.build_iroh_delta("room-z", peer_b.build_iroh_hello("room-z"))
    peer_b.apply_iroh_delta(delta_ob, later_ms + 70_000)

    final_now = later_ms + 80_000
    res_b = peer_b.reduce(final_now)
    res_o = peer_offline.reduce(final_now)
    assert res_b["tasks"] == res_o["tasks"]
    assert res_b["history"] == res_o["history"]
    assert [t["id"] for t in res_b["tasks"]] == [t_new]
    assert len(res_b["history"]) == 2


def test_peer_checkpoint_does_not_confirm_server_upload() -> None:
    store = _make_store("desktop", _make_core())
    event = store.record_local_action({"type": "pref.autoStart", "enabled": True}, 1000)
    clock = {"desktop": 1}
    store.apply_iroh_delta({
        "type": "event_log_delta", "roomId": "r", "deviceId": "peer",
        "snapshot": {"version": 1, "compactedAtMs": 1000, "vectorClock": clock},
        "events": [], "vectorClock": clock, "compactedClock": clock,
    }, 2000)
    assert store.pending_events() == [event]


def test_desktop_handles_null_seq_advances_clock_and_resets_origin_seq() -> None:
    core = _make_core()
    store = _make_store("desk-rehyd", core)
    base_ms = 1_766_728_800_000

    # B3 + B4 + B5: null seq from Android/JSON + compactedAtMs + own vectorClock advance.
    store.apply_iroh_delta(
        {
            "type": "event_log_delta",
            "roomId": "r",
            "deviceId": "android-1",
            "snapshot": {"version": 1, "compactedAtMs": base_ms + 100_000, "vectorClock": {"desk-rehyd": 4}},
            "events": [
                {
                    "seq": None,
                    "id": "and-1",
                    "deviceId": "android-1",
                    "originSeq": 1,
                    "atMs": base_ms + 90_000,
                    "action": {"type": "pref.autoStart", "enabled": True},
                }
            ],
            "vectorClock": {"desk-rehyd": 4, "android-1": 1},
            "compactedClock": {"desk-rehyd": 4},
        },
        base_ms + 100_000,
    )
    ev1 = store.record_local_action({"type": "pref.autoStart", "enabled": False}, base_ms + 50_000)
    assert ev1["originSeq"] == 5
    assert ev1["atMs"] == base_ms + 100_001

    # Log epoch reset restarts next_origin_seq at 1.
    store.apply_sync_response(
        {
            "serverTimeMs": base_ms + 200_000,
            "logEpoch": 2,
            "reset": True,
            "headSeq": 0,
            "baseSeq": 0,
            "hasMore": False,
            "snapshot": None,
            "acks": [{"id": ev1["id"], "status": "accepted"}],
            "events": [],
        }
    )
    ev2 = store.record_local_action({"type": "pref.autoStart", "enabled": True}, base_ms + 200_000)
    assert ev2["originSeq"] == 1


def _store_with_scripted_core(next_state: dict[str, Any]) -> tuple[sqlite3.Connection, EventLogSyncStore]:
    """A store whose Core answers every page with a copy of next_state."""

    def core_call(operation: str, _payload: dict[str, Any]) -> dict[str, Any]:
        assert operation == "eventLog.engine.applySyncResponse.v1"
        return {"state": copy.deepcopy(next_state), "outcome": {}}

    conn = sqlite3.connect(":memory:")
    return conn, EventLogSyncStore(conn, "desktop", core_call)


def _engine_state() -> dict[str, Any]:
    def event(name: str, origin_seq: int, **extra: Any) -> dict[str, Any]:
        return {
            "id": name, "deviceId": "desktop", "originSeq": origin_seq, "atMs": 1000 + origin_seq,
            "action": {"type": "pref.autoStart", "enabled": True}, **extra,
        }

    return {
        "deviceId": "desktop", "logEpoch": 1, "lastSeq": 3, "nextOriginSeq": 6, "maxAtMs": 1005,
        "snapshot": None,
        "syncedEvents": {f"synced-{n}": event(f"synced-{n}", n, seq=n) for n in (1, 2, 3)},
        "pendingEvents": {"pending-a": event("pending-a", 4), "pending-b": event("pending-b", 5)},
        "rejectedEvents": [{"id": "z", "reason": "first"}, {"id": "a", "reason": "second"}],
        "peerCursors": {"phone": {"vectorClock": {"desktop": 3}, "lastSeenAtMs": 7}},
        "restampAttempts": {"pending-a": 1},
    }


def test_page_writes_only_changed_rows() -> None:
    state = _engine_state()
    conn, store = _store_with_scripted_core(state)
    store.apply_sync_response({})
    assert store._load_engine_state() == state

    before = conn.total_changes
    store.apply_sync_response({})
    assert conn.total_changes - before == 1, "only the cursor row"

    state["syncedEvents"]["synced-4"] = {**state["pendingEvents"].pop("pending-a"), "id": "synced-4", "seq": 4}
    del state["syncedEvents"]["synced-1"]
    state["syncedEvents"]["synced-2"]["atMs"] = 5000
    state["restampAttempts"] = {}
    before = conn.total_changes
    store.apply_sync_response({})
    assert store._load_engine_state() == state
    assert conn.total_changes - before == 7, "cursor, one insert, one replaced row, three deletes"


def test_page_can_trade_pending_origin_numbers_and_reorder_rejected() -> None:
    state = _engine_state()
    _conn, store = _store_with_scripted_core(state)
    store.apply_sync_response({})
    first, second = state["pendingEvents"].values()
    first["originSeq"], second["originSeq"] = second["originSeq"], first["originSeq"]
    state["rejectedEvents"].reverse()
    store.apply_sync_response({})
    assert store._load_engine_state() == state
    assert [event["id"] for event in store.pending_events()] == ["pending-b", "pending-a"]
    assert [item["id"] for item in store.rejected_events()] == ["a", "z"]


def test_folds_the_confirmed_events_that_the_server_folded() -> None:
    store = _make_store("desktop", _make_core())
    base_ms = 1_766_728_800_000
    events = [
        {
            "id": f"pref-{seq}", "deviceId": "peer", "originSeq": seq, "seq": seq, "atMs": base_ms + seq,
            "action": {"type": "pref.autoStart", "enabled": seq != 2},
        }
        for seq in (1, 2, 3)
    ]
    page = {
        "serverTimeMs": base_ms + 10, "logEpoch": 1, "headSeq": 3, "baseSeq": 0, "hasMore": False,
        "acks": [], "events": events,
    }
    store.apply_sync_response(page)
    assert len(store.synced_events()) == 3

    store.apply_sync_response({**page, "events": [], "compactedSeq": 3})

    assert store.synced_events() == []
    assert store.reduce(base_ms + 10)["autoStartBreaks"] is True
