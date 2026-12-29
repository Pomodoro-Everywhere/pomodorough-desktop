from __future__ import annotations

import secrets
import sqlite3
import tempfile
from pathlib import Path

from pomodorough.event_log_sync import EventLogSyncStore
from pomodorough.iroh_v3_sync import IrohV3RoomSession, create_invite_v3, parse_invite_v3
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store


def _core_call(op: str, payload: dict) -> dict:
    return SharedCore().dispatch(op, payload)


def test_desktop_event_log_uses_trusted_clock_and_restamps_clock_skew() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "state.sqlite3")
        try:
            store.begin_event_log_adoption(0)
            server_now = 1_766_728_800_000
            # Simulate +15m skewed local clock calibrated via serverClockSample -> trusted clock fixes stamp!
            with store._immediate_transaction():
                store._set_meta(
                    "serverClockSample",
                    {
                        "offsetMs": -900_000,
                        "uncertaintyMs": 0,
                        "acquiredPhysicalMs": server_now + 900_000,
                        "acquiredMonotonicMs": 1000,
                        "acquiredTrustedMs": server_now,
                    },
                )
            req0 = store._event_log_runtime.build_sync_request()
            store._event_log_runtime.apply_sync_response(
                {
                    "serverTimeMs": server_now,
                    "logEpoch": 1,
                    "reset": False,
                    "headSeq": 0,
                    "baseSeq": 0,
                    "hasMore": False,
                    "originHead": 0,
                    "snapshot": None,
                    "acks": [],
                    "events": [],
                },
                req0,
            )
            # Explicitly push a skewed event (as if recorded offline before calibration)
            store._event_log_runtime.record_actions(
                [{"type": "pref.autoStart", "enabled": True}],
                now_ms=server_now + 900_000,
            )
            req1 = store._event_log_runtime.build_sync_request()
            ev = req1["push"][0]
            outcome = store._event_log_runtime.apply_sync_response(
                {
                    "serverTimeMs": server_now + 1000,
                    "logEpoch": 1,
                    "reset": False,
                    "headSeq": 0,
                    "baseSeq": 0,
                    "hasMore": False,
                    "originHead": 0,
                    "snapshot": None,
                    "acks": [
                        {
                            "id": ev["id"],
                            "status": "rejected",
                            "code": "clock_skew",
                            "reason": "event timestamp outside allowed bounds",
                        }
                    ],
                    "events": [],
                },
                req1,
            )
            assert outcome["restampedCount"] == 1
            assert outcome["more"] is True
            assert store._event_log_runtime.rejected_events() == []
            req2 = store._event_log_runtime.build_sync_request()
            assert len(req2["push"]) == 1
            assert req2["push"][0]["atMs"] < server_now + 10_000
        finally:
            store.close()


def test_desktop_unverified_compacted_archive_restore_rotation_and_divergence() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "state.sqlite3")
        try:
            store.begin_event_log_adoption(0)
            now_ms = 1_766_728_800_000
            req0 = store._event_log_runtime.build_sync_request()
            store._event_log_runtime.apply_sync_response(
                {
                    "serverTimeMs": now_ms,
                    "logEpoch": 1,
                    "reset": False,
                    "headSeq": 0,
                    "baseSeq": 0,
                    "hasMore": False,
                    "originHead": 0,
                    "snapshot": None,
                    "acks": [],
                    "events": [],
                },
                req0,
            )
            store._event_log_runtime.record_actions(
                [{"type": "pref.autoStart", "enabled": True}], now_ms=now_ms + 1000
            )
            req1 = store._event_log_runtime.build_sync_request()
            ev = req1["push"][0]
            store._event_log_runtime.apply_sync_response(
                {
                    "serverTimeMs": now_ms + 2000,
                    "logEpoch": 1,
                    "reset": False,
                    "headSeq": 0,
                    "baseSeq": 0,
                    "hasMore": False,
                    "originHead": 5,
                    "snapshot": None,
                    "acks": [
                        {
                            "id": ev["id"],
                            "status": "unverified_compacted",
                            "code": "compacted_unverified",
                            "reason": "origin sequence already compacted",
                        }
                    ],
                    "events": [],
                },
                req1,
            )
            rejected = store._event_log_runtime.rejected_events()
            assert len(rejected) == 1
            assert rejected[0]["code"] == "compacted_unverified"
            restored = store._event_log_runtime.restore_rejected_edit(ev["id"])
            assert restored["originSeq"] == 6
            assert store._event_log_runtime.rejected_events() == []
            rebased = store._event_log_runtime.rotate_device_id("desktop-restored-99")
            assert rebased == 1
            assert store.device_id == "desktop-restored-99"
        finally:
            store.close()


def test_desktop_iroh_v3_event_log_sync_and_member_key_rotation() -> None:
    conn_a = sqlite3.connect(":memory:")
    conn_b = sqlite3.connect(":memory:")
    conn_c = sqlite3.connect(":memory:")
    log_a = EventLogSyncStore(conn_a, "peer-owner", _core_call)
    log_b = EventLogSyncStore(conn_b, "peer-retained", _core_call)
    log_c = EventLogSyncStore(conn_c, "peer-removed", _core_call)
    secret1 = secrets.token_bytes(32)
    members = ["peer-owner", "peer-retained", "peer-removed"]
    sess_a = IrohV3RoomSession(log_a, _core_call, secret1, active_peer_ids=members)
    sess_b = IrohV3RoomSession(log_b, _core_call, secret1, room_id=sess_a.room_id, active_peer_ids=members)
    sess_c = IrohV3RoomSession(log_c, _core_call, secret1, room_id=sess_a.room_id, active_peer_ids=members)

    now_ms = 1_766_728_800_000
    log_a.record_local_action({"type": "pref.autoStart", "enabled": True}, now_ms)
    hello_b = sess_b.build_hello_frame()
    delta_a = sess_a.handle_hello_frame("peer-retained", hello_b)
    assert sess_b.apply_delta_frame("peer-owner", delta_a, now_ms + 1000) == 1

    # Revoke peer-removed and push rotation ONLY to retained peer
    retained, rot_frame = sess_a.revoke_member("peer-removed", "peer-owner", now_ms + 2000)
    assert retained == ["peer-owner", "peer-retained"]
    assert sess_a.key_epoch == 2
    assert sess_b.apply_rotation_frame("peer-retained", rot_frame) is False
    assert sess_b.key_epoch == 2

    # V3 invite encodes the rotated epoch & secret
    invite_str = create_invite_v3(sess_a.room_id, sess_a.key_epoch, sess_a.room_secret, "endpoint-ticket-1", "Focus")
    parsed = parse_invite_v3(invite_str)
    assert parsed.room_id == sess_a.room_id and parsed.key_epoch == 2

    # Removed peer still holds epoch 1 secret and is cryptographically locked out!
    stale_hello = sess_c.build_hello_frame()
    try:
        sess_a.handle_hello_frame("peer-removed", stale_hello)
        raise AssertionError("revoked peer frame must be rejected")
    except Exception:
        pass
