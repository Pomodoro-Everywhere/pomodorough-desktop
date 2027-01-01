"""The peer routes that travel in an Iroh v3 hello, next to the log's clocks."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .iroh_protocol import (
    MAX_ENDPOINT_TICKET,
    MAX_PEERS,
    IrohProtocolError,
    valid_identifier,
)


@dataclass(frozen=True, slots=True)
class PeerRoutes:
    """``local`` gives this device's hello fields. ``save`` keeps those of a peer."""

    local: Callable[[], dict[str, Any]]
    save: Callable[[str, dict[str, Any]], None]


def parse_peer_routes(hello: dict[str, Any]) -> dict[str, Any] | None:
    """The checked route fields of a hello, or None if the peer sent no route."""
    if "endpointTicket" not in hello:
        return None
    peers = hello.get("peers", [])
    if not isinstance(peers, list) or len(peers) > MAX_PEERS:
        raise IrohProtocolError("Peer hello has an invalid peer list.")
    own = _route(hello)
    return {**own, "peers": [_known_peer(peer) for peer in peers]}


def _known_peer(peer: Any) -> dict[str, Any]:
    if not isinstance(peer, dict) or not _text(peer.get("endpointId"), 128):
        raise IrohProtocolError("Peer hello has an invalid peer.")
    return {"endpointId": peer["endpointId"], **_route(peer)}


def _route(entry: dict[str, Any]) -> dict[str, Any]:
    ticket, device_id = entry.get("endpointTicket"), entry.get("deviceId")
    if not _text(ticket, MAX_ENDPOINT_TICKET) or not valid_identifier(device_id):
        raise IrohProtocolError("Peer hello has an invalid route.")
    route = {"endpointTicket": ticket, "deviceId": device_id}
    display_name = entry.get("displayName")
    if isinstance(display_name, str) and 1 <= len(display_name) <= 64:
        route["displayName"] = display_name
    return route


def _text(value: Any, limit: int) -> bool:
    return isinstance(value, str) and 1 <= len(value.encode("utf-8", "replace")) <= limit
