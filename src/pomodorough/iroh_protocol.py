from __future__ import annotations

import base64
import hashlib
import re
from typing import Any


INVITE_PREFIX = "pomodorough1."
MAX_FRAME_BODY = 16 * 1024 * 1024
MAX_ENDPOINT_TICKET = 16 * 1024
MAX_PEERS = 64
_ROOM_PREFIX = b"pomodorough-room-v1\0"
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")


class IrohProtocolError(ValueError):
    pass


class UnsupportedInviteVersionError(IrohProtocolError):
    pass


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def b64url_decode(value: str, *, label: str = "base64url") -> bytes:
    if not isinstance(value, str) or not value or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None:
        raise IrohProtocolError(f"Malformed {label}.")
    remainder = len(value) % 4
    if remainder == 1:
        raise IrohProtocolError(f"Malformed {label}.")
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * ((4 - remainder) % 4))
    except (ValueError, UnicodeEncodeError) as error:
        raise IrohProtocolError(f"Malformed {label}.") from error
    if b64url_encode(decoded) != value:
        raise IrohProtocolError(f"Malformed {label}.")
    return decoded


def room_id_for_secret(secret: bytes) -> str:
    if not isinstance(secret, bytes) or len(secret) != 32:
        raise IrohProtocolError("Room secret must be exactly 32 bytes.")
    return b64url_encode(hashlib.sha256(_ROOM_PREFIX + secret).digest())


def valid_identifier(value: Any) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def valid_room_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return len(b64url_decode(value, label="room ID")) == 32
    except IrohProtocolError:
        # Pure validator over untrusted peer input: False is the contract,
        # so stay silent.
        return False


def _ticket_endpoint_id(ticket: str) -> str:
    try:
        import iroh
    except (ImportError, OSError) as error:
        raise IrohProtocolError(
            "Iroh support is unavailable because optional dependency iroh==1.1.0 is not installed for this platform."
        ) from error
    try:
        return str(iroh.EndpointTicket.from_string(ticket).endpoint_addr().id())
    except Exception as error:
        raise IrohProtocolError("Endpoint ticket is malformed.") from error
