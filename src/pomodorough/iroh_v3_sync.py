"""Iroh v3 Event Log sync and cryptographic member revocation (key rotation)."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import struct
from dataclasses import dataclass
from typing import Any

from .event_log_sync import CoreCall, EventLogSyncStore
from .iroh_protocol import (
    MAX_ENDPOINT_TICKET,
    MAX_FRAME_BODY,
    IrohProtocolError,
    b64url_decode,
    b64url_encode,
    _ticket_endpoint_id,
    room_id_for_secret,
)
from .iroh_v3_routes import PeerRoutes

ALPN_V3 = b"me.egigoka.pomodorough/sync/3"
PROTOCOL_VERSION_V3 = 3
INVITE_V3_PREFIX = "pomodorough3."
_FRAME_DOMAIN_V3 = b"pomodorough-iroh-frame-v3\0"


@dataclass(frozen=True, slots=True)
class RoomInviteV3:
    room_id: str
    key_epoch: int
    endpoint_ticket: str
    room_secret: bytes
    room_name: str | None = None

    @property
    def endpoint_id(self) -> str:
        return _ticket_endpoint_id(self.endpoint_ticket)


def _distinct_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise IrohProtocolError("JSON object contains duplicate fields.")
    return fields


def _json_object(raw: bytes, label: str) -> dict[str, Any]:
    try:
        decoded = json.loads(raw.decode("utf-8"), object_pairs_hook=_distinct_fields)
    except IrohProtocolError:
        raise
    except (ValueError, RecursionError) as error:
        raise IrohProtocolError(f"{label} must be a UTF-8 JSON object.") from error
    if not isinstance(decoded, dict):
        raise IrohProtocolError(f"{label} must be a UTF-8 JSON object.")
    return decoded


def _require_invite_ticket(ticket: Any) -> str:
    if not isinstance(ticket, str) or not ticket.startswith("endpoint"):
        raise IrohProtocolError("Invalid v3 invite endpoint ticket.")
    if not ticket.isascii() or len(ticket) > MAX_ENDPOINT_TICKET:
        raise IrohProtocolError("Invite endpoint ticket must contain at most 16 KiB of ASCII.")
    return ticket


def _require_invite_room_name(name: Any) -> str:
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 64
        or any(0xD800 <= ord(character) <= 0xDFFF for character in name)
    ):
        raise IrohProtocolError("Room name must contain 1 through 64 Unicode scalar values.")
    return name


def encode_epoch_frame(secret: bytes, key_epoch: int, payload: dict[str, Any]) -> bytes:
    if len(secret) != 32 or key_epoch < 1:
        raise IrohProtocolError("Epoch frame requires 32-byte secret and positive keyEpoch.")
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if not body or len(body) > MAX_FRAME_BODY:
        raise IrohProtocolError("Frame body length is outside limits.")
    mac = _epoch_mac(secret, key_epoch, body)
    return struct.pack(">I", len(body)) + mac + body


def decode_epoch_frame(frame: bytes, secret: bytes, key_epoch: int) -> dict[str, Any]:
    if len(secret) != 32 or key_epoch < 1:
        raise IrohProtocolError("Epoch frame requires 32-byte secret and positive keyEpoch.")
    if len(frame) < 36:
        raise IrohProtocolError("Truncated epoch frame.")
    size = struct.unpack(">I", frame[:4])[0]
    if size == 0 or size > MAX_FRAME_BODY or len(frame) != 36 + size:
        raise IrohProtocolError("Malformed epoch frame size.")
    mac, body = frame[4:36], frame[36:]
    if not hmac.compare_digest(mac, _epoch_mac(secret, key_epoch, body)):
        raise IrohProtocolError("Epoch frame authentication failed.")
    return _json_object(body, "Epoch frame payload")


def create_invite_v3(
    room_id: str,
    key_epoch: int,
    room_secret: bytes,
    endpoint_ticket: str,
    room_name: str | None = None,
) -> str:
    if not room_id or key_epoch < 1 or len(room_secret) != 32:
        raise IrohProtocolError("Invalid v3 room invite parameters.")
    obj: dict[str, Any] = {
        "v": PROTOCOL_VERSION_V3,
        "roomId": room_id,
        "keyEpoch": key_epoch,
        "endpointTicket": _require_invite_ticket(endpoint_ticket),
        "roomSecret": b64url_encode(room_secret),
    }
    if room_name:
        obj["roomName"] = _require_invite_room_name(room_name)
    encoded = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return INVITE_V3_PREFIX + b64url_encode(encoded)


def _strict_epoch(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 9_007_199_254_740_991):
        raise IrohProtocolError("Invalid v3 keyEpoch.")
    return value


def parse_invite_v3(value: str) -> RoomInviteV3:
    if not isinstance(value, str) or not value.startswith(INVITE_V3_PREFIX):
        raise IrohProtocolError("Invalid v3 invite prefix.")
    raw = b64url_decode(value[len(INVITE_V3_PREFIX) :], label="v3 invite")
    data = _json_object(raw, "Invite payload")
    if data.get("v") != PROTOCOL_VERSION_V3 or isinstance(data.get("v"), bool):
        raise IrohProtocolError("Unsupported v3 invite version.")
    secret = b64url_decode(data.get("roomSecret"), label="room secret")
    key_epoch = _strict_epoch(data.get("keyEpoch"))
    room_id = data.get("roomId")
    if len(secret) != 32:
        raise IrohProtocolError("Invalid v3 invite secret.")
    if not isinstance(room_id, str) or not room_id:
        raise IrohProtocolError("Invalid v3 invite room.")
    return RoomInviteV3(
        room_id=room_id,
        key_epoch=key_epoch,
        endpoint_ticket=_require_invite_ticket(data.get("endpointTicket")),
        room_secret=secret,
        room_name=_require_invite_room_name(data["roomName"]) if "roomName" in data else None,
    )


class IrohV3RoomSession:
    """Manages v3 event-log delta sync and member revocation key rotation."""

    def __init__(
        self,
        log_store: EventLogSyncStore,
        core_call: CoreCall,
        room_secret: bytes,
        *,
        room_id: str | None = None,
        key_epoch: int = 1,
        active_peer_ids: list[str] | None = None,
        revoked_peer_ids: list[str] | None = None,
        peer_routes: PeerRoutes | None = None,
    ) -> None:
        self._peer_routes = peer_routes
        self._log = log_store
        self._core = core_call
        self.room_secret = room_secret
        self.membership: dict[str, Any] = {
            "roomId": room_id or room_id_for_secret(room_secret),
            "keyEpoch": key_epoch,
            "activePeerIds": sorted(set(active_peer_ids or ())),
            "revokedPeerIds": sorted(set(revoked_peer_ids or ())),
        }

    @property
    def room_id(self) -> str:
        return str(self.membership["roomId"])

    @property
    def key_epoch(self) -> int:
        return int(self.membership["keyEpoch"])

    def authorize_peer(self, peer_id: str, peer_key_epoch: int) -> bool:
        out = self._core(
            "iroh.authorizePeer.v1",
            {"state": self.membership, "peerId": peer_id, "peerKeyEpoch": int(peer_key_epoch)},
        )
        return bool(out.get("authorized"))

    def build_hello_frame(self) -> bytes:
        hello = self._log.build_iroh_hello(self.room_id, key_epoch=self.key_epoch)
        if self._peer_routes is not None:
            hello = {**self._peer_routes.local(), **hello}
        return encode_epoch_frame(self.room_secret, self.key_epoch, hello)

    def handle_hello_frame(self, peer_id: str, frame: bytes) -> bytes:
        hello = decode_epoch_frame(frame, self.room_secret, self.key_epoch)
        if hello.get("type") != "event_log_hello" or hello.get("roomId") != self.room_id:
            raise IrohProtocolError("Unexpected v3 hello frame type or roomId.")
        peer_epoch = _strict_epoch(hello.get("keyEpoch"))
        if not self.authorize_peer(peer_id, peer_epoch):
            raise IrohProtocolError("Peer is revoked or on a stale key epoch.")
        if self._peer_routes is not None:
            self._peer_routes.save(peer_id, hello)
        delta = self._log.build_iroh_delta(self.room_id, hello, key_epoch=self.key_epoch)
        return encode_epoch_frame(self.room_secret, self.key_epoch, delta)

    def apply_delta_frame(self, peer_id: str, frame: bytes, now_ms: int) -> int:
        delta = decode_epoch_frame(frame, self.room_secret, self.key_epoch)
        if delta.get("type") != "event_log_delta" or delta.get("roomId") != self.room_id:
            raise IrohProtocolError("Unexpected v3 delta frame type or roomId.")
        peer_epoch = _strict_epoch(delta.get("keyEpoch"))
        if not self.authorize_peer(peer_id, peer_epoch):
            raise IrohProtocolError("Peer is revoked or on a stale key epoch.")
        return self._log.apply_iroh_delta(delta, now_ms)

    def revoke_member(
        self, remove_peer_id: str, rotated_by_device_id: str, now_ms: int
    ) -> tuple[list[str], bytes]:
        old_secret, old_epoch = self.room_secret, self.key_epoch
        new_secret = secrets.token_bytes(32)
        out = self._core(
            "iroh.planRotation.v1",
            {
                "state": self.membership,
                "removePeerId": remove_peer_id,
                "newRoomSecret": b64url_encode(new_secret),
                "rotatedByDeviceId": rotated_by_device_id,
                "rotatedAtMs": max(int(now_ms), 1),
            },
        )
        # Encode BEFORE mutating local session state so encoding failures leave state consistent.
        frame = encode_epoch_frame(old_secret, old_epoch, out["rotation"])
        self.membership = out["state"]
        self.room_secret = new_secret
        return list(out["retainedPeerIds"]), frame

    def apply_rotation_frame(self, local_peer_id: str, frame: bytes) -> bool:
        rotation = decode_epoch_frame(frame, self.room_secret, self.key_epoch)
        out = self._core(
            "iroh.applyRotation.v1",
            {"state": self.membership, "localPeerId": local_peer_id, "rotation": rotation},
        )
        new_secret = b64url_decode(str(out["newRoomSecret"]), label="newRoomSecret")
        if len(new_secret) != 32:
            raise IrohProtocolError("Decoded rotation secret must be 32 bytes.")
        self.membership = out["state"]
        self.room_secret = new_secret
        return bool(out["localRevoked"])


def _epoch_mac(secret: bytes, key_epoch: int, body: bytes) -> bytes:
    return hmac.new(
        secret, _FRAME_DOMAIN_V3 + struct.pack(">Q", key_epoch) + body, hashlib.sha256
    ).digest()
