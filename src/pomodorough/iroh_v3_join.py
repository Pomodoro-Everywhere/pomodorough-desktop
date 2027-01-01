"""Fetch a peer's copy of a room's event log before the room is joined."""

from __future__ import annotations

import sqlite3
from typing import Any

from .event_log_sync import CoreCall, EventLogSyncStore
from .iroh_protocol import (
    INVITE_PREFIX,
    IrohProtocolError,
    UnsupportedInviteVersionError,
)
from .iroh_v3_routes import PeerRoutes
from .iroh_v3_sync import (
    IrohV3RoomSession,
    RoomInviteV3,
    parse_invite_v3,
)
from .iroh_v3_transport import exchange_v3_initiator

ROOM_KEY_EPOCH = 1


def parse_room_invite(text: str) -> RoomInviteV3:
    if isinstance(text, str) and text.startswith(INVITE_PREFIX):
        raise UnsupportedInviteVersionError(
            "This invite came from an older version of Pomodorough. "
            "Update the other device and create a new invite."
        )
    invite = parse_invite_v3(text)
    # Rooms do not save a key epoch yet, so a later epoch could join but never sync.
    if invite.key_epoch != ROOM_KEY_EPOCH:
        raise UnsupportedInviteVersionError("This invite needs a newer version of Pomodorough.")
    return invite


class _ReceivedCopy(EventLogSyncStore):
    """An empty log that keeps the delta it receives, and nothing on disk."""

    def __init__(self, connection: sqlite3.Connection, device_id: str, core_call: CoreCall) -> None:
        super().__init__(connection, device_id, core_call)
        self.delta: dict[str, Any] | None = None

    def apply_iroh_delta(self, delta: dict[str, Any], now_ms: int) -> int:
        changes = super().apply_iroh_delta(delta, now_ms)
        self.delta = delta
        return changes


async def receive_room_copy(
    stream: Any,
    invite: RoomInviteV3,
    peer_id: str,
    device_id: str,
    core_call: CoreCall,
    *,
    now_ms: int | None = None,
    lock: Any = None,
    peer_routes: PeerRoutes | None = None,
) -> dict[str, Any]:
    """The peer sees a device with an empty log and answers with all it has."""
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        copy = _ReceivedCopy(connection, device_id, core_call)
        session = IrohV3RoomSession(
            copy, core_call, invite.room_secret, room_id=invite.room_id,
            key_epoch=invite.key_epoch, active_peer_ids=[peer_id], peer_routes=peer_routes,
        )
        await exchange_v3_initiator(stream, session, peer_id, now_ms=now_ms, lock=lock)
    finally:
        connection.close()
    if copy.delta is None:
        raise IrohProtocolError("The peer sent no copy of the room.")
    return copy.delta
