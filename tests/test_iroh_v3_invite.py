"""What a room invite and a signed room frame may contain."""

from __future__ import annotations

import hashlib
import hmac
import json
import struct
from typing import Any

import pytest

from pomodorough.iroh_protocol import (
    MAX_ENDPOINT_TICKET,
    MAX_FRAME_BODY,
    IrohProtocolError,
    b64url_encode,
    room_id_for_secret,
)
from pomodorough.iroh_v3_sync import (
    INVITE_V3_PREFIX,
    RoomInviteV3,
    create_invite_v3,
    decode_epoch_frame,
    encode_epoch_frame,
    parse_invite_v3,
)

SECRET = bytes(range(32))
ROOM = room_id_for_secret(SECRET)
TICKET = "endpointa"
FIELDS: dict[str, Any] = {
    "v": 3,
    "roomId": ROOM,
    "keyEpoch": 1,
    "endpointTicket": TICKET,
    "roomSecret": b64url_encode(SECRET),
    "roomName": "Desk",
}


def _invite_text(raw: bytes) -> str:
    return INVITE_V3_PREFIX + b64url_encode(raw)


# One digit more than Python turns into an integer.
OVERSIZED_NUMBER = b'{"later": ' + b"9" * 4301 + b"}"


def _signed(body: bytes, key_epoch: int = 1) -> bytes:
    signed = b"pomodorough-iroh-frame-v3\0" + struct.pack(">Q", key_epoch) + body
    return struct.pack(">I", len(body)) + hmac.new(SECRET, signed, hashlib.sha256).digest() + body


def test_invite_round_trip_keeps_every_field() -> None:
    longest_name = "\U0001f345" * 64
    for name in (None, "D", longest_name):
        text = create_invite_v3(ROOM, 1, SECRET, TICKET, name)
        assert parse_invite_v3(text) == RoomInviteV3(ROOM, 1, TICKET, SECRET, name)


def test_invite_ignores_fields_from_a_later_app() -> None:
    text = _invite_text(json.dumps({**FIELDS, "later": [1]}).encode())
    assert parse_invite_v3(text) == RoomInviteV3(ROOM, 1, TICKET, SECRET, "Desk")


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xff",
        b"{",
        b"[]",
        b"null",
        json.dumps(FIELDS).encode()[:-1] + b',"roomId":"other"}',
        OVERSIZED_NUMBER,
    ],
    ids=["empty", "bad-utf8", "bad-json", "list", "null", "duplicate-field", "huge-number"],
)
def test_invite_payload_must_be_one_json_object(raw: bytes) -> None:
    with pytest.raises(IrohProtocolError):
        parse_invite_v3(_invite_text(raw))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("v", 2),
        ("v", True),
        ("v", "3"),
        ("keyEpoch", 0),
        ("keyEpoch", True),
        ("keyEpoch", 1.5),
        ("keyEpoch", 2**53),
        ("roomId", ""),
        ("roomId", 7),
        ("roomSecret", None),
        ("roomSecret", "not base64!"),
        ("roomSecret", b64url_encode(SECRET[:-1])),
        ("endpointTicket", None),
        ("endpointTicket", ""),
        ("endpointTicket", "ticketa"),
        ("endpointTicket", "endpoint\u00e9"),
        ("endpointTicket", "endpoint" + "a" * MAX_ENDPOINT_TICKET),
        ("roomName", ""),
        ("roomName", "n" * 65),
        ("roomName", "\ud800"),
        ("roomName", None),
    ],
)
def test_invite_field_outside_its_limits_is_refused(field: str, value: Any) -> None:
    text = _invite_text(json.dumps({**FIELDS, field: value}).encode())
    with pytest.raises(IrohProtocolError):
        parse_invite_v3(text)


@pytest.mark.parametrize("field", [name for name in FIELDS if name != "roomName"])
def test_invite_needs_every_field_but_the_name(field: str) -> None:
    fields = {name: value for name, value in FIELDS.items() if name != field}
    with pytest.raises(IrohProtocolError):
        parse_invite_v3(_invite_text(json.dumps(fields).encode()))


@pytest.mark.parametrize(
    "arguments",
    [
        ("", 1, SECRET, TICKET, None),
        (ROOM, 0, SECRET, TICKET, None),
        (ROOM, 1, SECRET[:-1], TICKET, None),
        (ROOM, 1, SECRET, "ticketa", None),
        (ROOM, 1, SECRET, "endpoint\ud800", None),
        (ROOM, 1, SECRET, TICKET, "n" * 65),
        (ROOM, 1, SECRET, TICKET, "\ud800"),
    ],
    ids=["room", "epoch", "secret", "ticket", "ticket-surrogate", "long-name", "name-surrogate"],
)
def test_invite_creation_refuses_what_a_peer_would_refuse(arguments: tuple[Any, ...]) -> None:
    with pytest.raises(IrohProtocolError):
        create_invite_v3(*arguments)


def test_frame_round_trip_matches_the_documented_layout() -> None:
    payload = {"kind": "hello", "clock": {"a": 1}}
    frame = encode_epoch_frame(SECRET, 1, payload)
    assert frame == _signed(b'{"clock":{"a":1},"kind":"hello"}')
    assert decode_epoch_frame(frame, SECRET, 1) == payload


def test_frame_needs_the_same_secret_and_key_epoch() -> None:
    frame = encode_epoch_frame(SECRET, 1, {"kind": "hello"})
    for secret, key_epoch in ((bytes(32), 1), (SECRET, 2)):
        with pytest.raises(IrohProtocolError, match="authentication"):
            decode_epoch_frame(frame, secret, key_epoch)
    for secret, key_epoch in ((SECRET[:-1], 1), (SECRET, 0)):
        with pytest.raises(IrohProtocolError, match="requires"):
            decode_epoch_frame(frame, secret, key_epoch)
        with pytest.raises(IrohProtocolError, match="requires"):
            encode_epoch_frame(secret, key_epoch, {})


def test_frame_refuses_a_wrong_size_or_a_changed_byte() -> None:
    frame = encode_epoch_frame(SECRET, 1, {"kind": "hello"})
    oversized = struct.pack(">I", MAX_FRAME_BODY + 1) + frame[4:]
    for broken in (b"", frame[:35], frame[:-1], frame + b"x", _signed(b""), oversized):
        with pytest.raises(IrohProtocolError):
            decode_epoch_frame(broken, SECRET, 1)
    for position in (4, 35, 36, len(frame) - 1):
        changed = bytearray(frame)
        changed[position] ^= 1
        with pytest.raises(IrohProtocolError, match="authentication"):
            decode_epoch_frame(bytes(changed), SECRET, 1)


def test_frame_body_larger_than_the_limit_is_not_sent() -> None:
    with pytest.raises(IrohProtocolError, match="limits"):
        encode_epoch_frame(SECRET, 1, {"text": "x" * MAX_FRAME_BODY})


@pytest.mark.parametrize(
    "body",
    [b"[]", b"{", b"\xff", b'{"kind":"a","kind":"b"}', OVERSIZED_NUMBER],
    ids=["list", "bad-json", "bad-utf8", "duplicate-field", "huge-number"],
)
def test_signed_frame_still_needs_one_json_object(body: bytes) -> None:
    with pytest.raises(IrohProtocolError):
        decode_epoch_frame(_signed(body), SECRET, 1)
