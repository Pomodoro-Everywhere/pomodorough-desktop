from __future__ import annotations

import asyncio
import secrets
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from pomodorough.event_log_sync import EventLogSyncStore
from pomodorough.iroh_protocol import IrohProtocolError
from pomodorough.iroh_v3_sync import IrohV3RoomSession
from pomodorough.iroh_v3_transport import exchange_v3_initiator, exchange_v3_responder
from pomodorough.shared_core import SharedCore


class _QueuePipe:
    def __init__(self) -> None:
        self._buf = bytearray()
        self._event = asyncio.Event()
        self._closed = False

    async def write_all(self, data: bytes) -> None:
        self._buf.extend(data)
        self._event.set()

    async def finish(self) -> None:
        self._closed = True
        self._event.set()

    async def read(self, limit: int) -> bytes:
        while not self._buf and not self._closed:
            self._event.clear()
            await self._event.wait()
        out = bytes(self._buf[:limit])
        del self._buf[:limit]
        return out


class _StreamPair:
    def __init__(self, send_pipe: _QueuePipe, recv_pipe: _QueuePipe) -> None:
        self._send = send_pipe
        self._recv = recv_pipe

    def send(self) -> _QueuePipe:
        return self._send

    def recv(self) -> _QueuePipe:
        return self._recv


def _core_call():
    return SharedCore().dispatch


def _make_session(
    device_id: str,
    secret: bytes,
    active_peers: list[str],
    core_call: Any,
) -> tuple[EventLogSyncStore, IrohV3RoomSession]:
    conn = sqlite3.connect(":memory:")
    store = EventLogSyncStore(conn, device_id, core_call)
    session = IrohV3RoomSession(
        store, core_call, secret, room_id="room-v3-test", key_epoch=1, active_peer_ids=active_peers
    )
    return store, session


def test_v3_bidirectional_stream_converges_and_blocks_revoked_peer() -> None:
    core_call = _core_call()
    secret = secrets.token_bytes(32)
    store_a, session_a = _make_session("dev-a-001", secret, ["peer-a", "peer-b"], core_call)
    store_b, session_b = _make_session("dev-b-002", secret, ["peer-a", "peer-b"], core_call)

    t0 = 1_760_000_000_000
    store_a.record_local_action(
        {"type": "timer.start", "timerId": "tm-a1", "phase": "focus", "plannedDurationMs": 1_500_000},
        t0,
    )
    store_b.record_local_action({"type": "pref.autoStart", "enabled": True}, t0 + 1000)

    a_to_b, b_to_a = _QueuePipe(), _QueuePipe()
    stream_a, stream_b = _StreamPair(a_to_b, b_to_a), _StreamPair(b_to_a, a_to_b)

    async def run_exchange() -> tuple[int, int]:
        return await asyncio.gather(
            exchange_v3_initiator(stream_a, session_a, "peer-b", now_ms=t0 + 2000),
            exchange_v3_responder(stream_b, session_b, "peer-a", now_ms=t0 + 2000),
        )

    accepted_a, accepted_b = asyncio.run(run_exchange())
    assert accepted_a == 1
    assert accepted_b == 1

    proj_a = store_a.reduce(t0 + 3000, include_fingerprint=True)
    proj_b = store_b.reduce(t0 + 3000, include_fingerprint=True)
    assert proj_a["fingerprint"] == proj_b["fingerprint"]
    assert proj_a["autoStartBreaks"] is True
    assert proj_b["canonicalTimer"]["id"] == "tm-a1"

    # Revoke peer-b -> epoch rotates -> stale-epoch peer-b is rejected.
    session_a.revoke_member("peer-b", "dev-a-001", t0 + 4000)
    a_to_b2, b_to_a2 = _QueuePipe(), _QueuePipe()
    stream_a2, stream_b2 = _StreamPair(a_to_b2, b_to_a2), _StreamPair(b_to_a2, a_to_b2)

    async def run_revoked() -> None:
        await asyncio.gather(
            exchange_v3_initiator(stream_b2, session_b, "peer-a", now_ms=t0 + 5000),
            exchange_v3_responder(stream_a2, session_a, "peer-b", now_ms=t0 + 5000),
        )

    with pytest.raises(IrohProtocolError):
        asyncio.run(run_revoked())


def test_initiator_waits_for_responder_eof_before_returning() -> None:
    core_call = _core_call()
    secret = secrets.token_bytes(32)
    store_a, session_a = _make_session("dev-a-001", secret, ["peer-a", "peer-b"], core_call)
    store_b, session_b = _make_session("dev-b-002", secret, ["peer-a", "peer-b"], core_call)

    t0 = 1_760_000_000_000
    for i in range(60):
        store_a.record_local_action(
            {"type": "timer.start", "timerId": f"tm-big-{i}", "phase": "focus", "plannedDurationMs": 1_500_000},
            t0 + i * 10_000,
        )

    a_to_b, b_to_a = _QueuePipe(), _QueuePipe()
    stream_a, stream_b = _StreamPair(a_to_b, b_to_a), _StreamPair(b_to_a, a_to_b)
    order: list[str] = []

    async def initiator() -> None:
        await exchange_v3_initiator(stream_a, session_a, "peer-b", now_ms=t0 + 900_000)
        order.append("initiator_done")

    async def responder() -> None:
        accepted = await exchange_v3_responder(stream_b, session_b, "peer-a", now_ms=t0 + 900_000)
        assert accepted == 60
        order.append("responder_done")

    async def run() -> None:
        await asyncio.gather(initiator(), responder())

    asyncio.run(run())
    assert order == ["responder_done", "initiator_done"]
    assert store_a.reduce(t0 + 900_000, include_fingerprint=True)["fingerprint"] == (
        store_b.reduce(t0 + 900_000, include_fingerprint=True)["fingerprint"]
    )
