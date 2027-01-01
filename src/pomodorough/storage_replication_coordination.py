from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from .secure_store import SecretMutationJournal


@dataclass(frozen=True)
class ReplicationTransactionDependencies:
    connection: sqlite3.Connection
    secret_store: Any
    immediate_transaction: Callable[[], AbstractContextManager[None]]
    peer_ticket_key: Callable[[str, str], str]


def _validated_peer_capabilities(
    capabilities: list[str] | None,
) -> str | None:
    """Serialize hello capabilities; None means legacy/unknown peer."""
    if capabilities is None:
        return None
    if (
        not isinstance(capabilities, list)
        or len(capabilities) > 16
        or any(
            not isinstance(item, str) or not 1 <= len(item) <= 64
            for item in capabilities
        )
        or len(set(capabilities)) != len(capabilities)
    ):
        raise ValueError("Iroh peer capabilities are invalid.")
    return json.dumps(capabilities, separators=(",", ":"))


def _parsed_peer_capabilities(value: Any) -> list[str] | None:
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("Saved Iroh peer capabilities are invalid.") from error
    if (
        not isinstance(parsed, list)
        or any(not isinstance(item, str) for item in parsed)
    ):
        raise ValueError("Saved Iroh peer capabilities are invalid.")
    return parsed


def _validate_peer_metadata(
    endpoint_id: str, endpoint_ticket: str, display_name: str | None
) -> None:
    from .iroh_protocol import MAX_ENDPOINT_TICKET
    if (
        not endpoint_id
        or not endpoint_ticket
        or len(endpoint_ticket.encode()) > MAX_ENDPOINT_TICKET
        or display_name is not None
        and not 1 <= len(display_name) <= 64
    ):
        raise ValueError("Iroh peer metadata is invalid.")


class ReplicationTransactionCoordinator:
    def __init__(self, dependencies: ReplicationTransactionDependencies) -> None:
        self._dependencies = dependencies

    def upsert_peer_locked(
        self,
        room_id: str,
        endpoint_id: str,
        endpoint_ticket: str,
        device_id: str | None,
        display_name: str | None,
        last_seen_at_ms: int | None,
        secret_mutations: SecretMutationJournal,
        capabilities: list[str] | None = None,
    ) -> None:
        from .iroh_protocol import MAX_PEERS

        _validate_peer_metadata(endpoint_id, endpoint_ticket, display_name)
        stored_capabilities = _validated_peer_capabilities(capabilities)
        exists = self._dependencies.connection.execute(
            "SELECT 1 FROM iroh_peers WHERE room_id = ? AND endpoint_id = ?",
            (room_id, endpoint_id),
        ).fetchone()
        count = self._dependencies.connection.execute(
            "SELECT COUNT(*) AS count FROM iroh_peers WHERE room_id = ?",
            (room_id,),
        ).fetchone()["count"]
        if exists is None and count >= MAX_PEERS:
            raise ValueError("Iroh room address book contains 64 peers.")
        ticket_key = self._dependencies.peer_ticket_key(room_id, endpoint_id)
        secret_mutations.save(
            ticket_key,
            endpoint_ticket.encode("utf-8"),
        )
        self._dependencies.connection.execute(
            "INSERT INTO iroh_peers(room_id, endpoint_id, endpoint_ticket, "
            "device_id, display_name, capabilities, last_seen_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(room_id, endpoint_id) DO UPDATE SET "
            "endpoint_ticket = excluded.endpoint_ticket, "
            "device_id = excluded.device_id, "
            "display_name = excluded.display_name, "
            "capabilities = excluded.capabilities, "
            "last_seen_at_ms = excluded.last_seen_at_ms",
            (
                room_id,
                endpoint_id,
                f"secure:{ticket_key}",
                device_id,
                display_name,
                stored_capabilities,
                last_seen_at_ms,
            ),
        )

    def upsert_peer(
        self,
        room_id: str,
        endpoint_id: str,
        endpoint_ticket: str,
        device_id: str | None,
        display_name: str | None,
        last_seen_at_ms: int | None = None,
        capabilities: list[str] | None = None,
    ) -> None:
        with SecretMutationJournal(self._dependencies.secret_store) as mutations:
            with self._dependencies.immediate_transaction():
                self.upsert_peer_locked(
                    room_id,
                    endpoint_id,
                    endpoint_ticket,
                    device_id,
                    display_name,
                    last_seen_at_ms,
                    mutations,
                    capabilities,
                )

    def peers(self, room_id: str) -> list[dict[str, Any]]:
        peers = []
        for row in self._dependencies.connection.execute(
            "SELECT endpoint_id, endpoint_ticket, device_id, display_name, "
            "capabilities, last_seen_at_ms FROM iroh_peers WHERE room_id = ? "
            "ORDER BY last_seen_at_ms DESC, endpoint_id",
            (room_id,),
        ):
            endpoint_id = str(row["endpoint_id"])
            ticket = self._dependencies.secret_store.load(
                self._dependencies.peer_ticket_key(room_id, endpoint_id)
            )
            if ticket is None:
                raise ValueError("Saved Iroh peer capability is unavailable.")
            try:
                endpoint_ticket = ticket.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError("Saved Iroh peer capability is invalid.") from error
            peers.append(
                {
                    "endpointId": endpoint_id,
                    "endpointTicket": endpoint_ticket,
                    "deviceId": row["device_id"],
                    "displayName": row["display_name"],
                    "capabilities": _parsed_peer_capabilities(
                        row["capabilities"] if "capabilities" in row.keys() else None
                    ),
                    "lastSeenAtMs": row["last_seen_at_ms"],
                }
            )
        return peers

    def has_pending_auto_break(self) -> bool:
        return (
            self._dependencies.connection.execute(
                "SELECT 1 FROM pending_auto_breaks LIMIT 1"
            ).fetchone()
            is not None
        )
