"""Read the version 2 records that a room kept before its event log."""

from __future__ import annotations

import json
from typing import Any


def room_inventory(store: Any, room_id: str) -> list[dict[str, str]]:
    return [
        {"domain": domain, "id": identifier, "digest": digest}
        for domain, identifier, digest in store.connection.execute(
            "SELECT domain, operation_id, digest FROM iroh_records "
            "WHERE room_id = ? ORDER BY domain, operation_id",
            (room_id,),
        )
    ]


def room_operations(
    store: Any, room_id: str, references: list[dict[str, str]] | None = None
) -> list[dict[str, Any]]:
    wanted = room_inventory(store, room_id) if references is None else references
    return [
        json.loads(
            store.connection.execute(
                "SELECT record FROM iroh_records "
                "WHERE room_id = ? AND domain = ? AND operation_id = ?",
                (room_id, item["domain"], item["id"]),
            ).fetchone()[0]
        )
        for item in wanted
    ]
