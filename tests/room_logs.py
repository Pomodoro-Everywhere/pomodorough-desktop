"""Two stores in one room, without a network: they pass event-log deltas on."""

from __future__ import annotations

import time
from typing import Any

from pomodorough.event_log_sync import EventLogSyncStore
from pomodorough.storage import Store

KEY_EPOCH = 1


def room_log(store: Store) -> EventLogSyncStore:
    return store._event_log_runtime._log_store()


def recorded_event_ids(store: Store) -> list[str]:
    """The events a room holds: exchanged ones and the ones still to send."""
    return sorted(
        row["id"]
        for table in ("event_log_synced", "event_log_pending")
        for row in store.connection.execute(f"SELECT id FROM {table}")
    )


def delta_for(sender: Store, receiver: Store, room_id: str) -> dict[str, Any]:
    hello = room_log(receiver).build_iroh_hello(room_id, key_epoch=KEY_EPOCH)
    return room_log(sender).build_iroh_delta(room_id, hello, key_epoch=KEY_EPOCH)


def full_copy(sender: Store, room_id: str) -> dict[str, Any]:
    hello = {
        "type": "event_log_hello", "roomId": room_id, "deviceId": "new-device",
        "vectorClock": {}, "compactedClock": {},
    }
    return room_log(sender).build_iroh_delta(room_id, hello, key_epoch=KEY_EPOCH)


def exchange(sender: Store, receiver: Store, room_id: str) -> None:
    """Brings ``receiver`` up to date the way a finished connection does."""
    delta = delta_for(sender, receiver, room_id)
    room_log(receiver).apply_iroh_delta(delta, int(time.time() * 1000))
    receiver._event_log_runtime.install_current_projection()


def join_room(host: Store, joiner: Store, room_id: str, secret: bytes) -> None:
    joiner.prepare_iroh_join(room_id, secret, None, "endpoint-host", "ticket-host")
    joiner.join_iroh_room_log(room_id, full_copy(host, room_id))
