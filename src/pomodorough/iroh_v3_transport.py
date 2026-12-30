"""Bidirectional stream transport for Iroh v3 Event Log room synchronization."""

from __future__ import annotations

from contextlib import nullcontext
import struct
import time
from typing import Any, Callable

from .iroh_protocol import MAX_FRAME_BODY, IrohProtocolError
from .iroh_v3_sync import IrohV3RoomSession

_FRAME_HEADER_BYTES = 36  # 4-byte BE body length + 32-byte epoch HMAC


async def read_v3_frame(recv: Any, *, max_body: int = MAX_FRAME_BODY) -> bytes:
    """Read one length-and-MAC-prefixed v3 frame from an Iroh recv stream."""
    header = await _read_exact(recv, _FRAME_HEADER_BYTES)
    body_len = struct.unpack(">I", header[:4])[0]
    if body_len == 0 or body_len > max_body:
        raise IrohProtocolError("Malformed v3 frame length.")
    body = await _read_exact(recv, body_len)
    return header + body


async def write_v3_frame(send: Any, frame: bytes) -> None:
    """Write one v3 frame to an Iroh send stream."""
    if len(frame) < _FRAME_HEADER_BYTES + 1:
        raise IrohProtocolError("Refusing to write truncated v3 frame.")
    await send.write_all(frame)


async def _read_exact(recv: Any, size: int) -> bytes:
    if hasattr(recv, "read_exact"):
        data = bytes(await recv.read_exact(size))
        if len(data) != size:
            raise IrohProtocolError("Unexpected EOF reading v3 frame.")
        return data
    chunks = bytearray()
    while len(chunks) < size:
        piece = await recv.read(size - len(chunks))
        if not piece:
            raise IrohProtocolError("Unexpected EOF reading v3 frame.")
        chunks.extend(piece)
    return bytes(chunks)


async def _wait_for_peer_eof(recv: Any) -> None:
    """Wait until the responder finishes its send side after applying our delta."""
    while True:
        piece = await recv.read(16)
        if not piece:
            return


async def exchange_v3_initiator(
    stream: Any,
    session: IrohV3RoomSession,
    peer_id: str,
    *,
    now_ms: int | None = None,
    lock: Any = None,
    on_applied: Callable[[int], None] | None = None,
) -> int:
    """Run one bidirectional Event Log v3 delta exchange as the connecting peer."""
    send, recv = stream.send(), stream.recv()
    ts_ms = max(int(time.time() * 1000) if now_ms is None else int(now_ms), 1)
    guard = lock if lock is not None else nullcontext()
    with guard:
        hello_frame = session.build_hello_frame()
    await write_v3_frame(send, hello_frame)
    peer_delta = await read_v3_frame(recv)
    with guard:
        accepted = session.apply_delta_frame(peer_id, peer_delta, ts_ms)
        if on_applied is not None:
            on_applied(accepted)
    peer_hello = await read_v3_frame(recv)
    with guard:
        local_delta = session.handle_hello_frame(peer_id, peer_hello)
    await write_v3_frame(send, local_delta)
    if hasattr(send, "finish"):
        await send.finish()
    # Keep the connection open until the responder applies local_delta and closes its send side.
    await _wait_for_peer_eof(recv)
    return accepted


async def exchange_v3_responder(
    stream: Any,
    session: IrohV3RoomSession,
    peer_id: str,
    *,
    now_ms: int | None = None,
    lock: Any = None,
    on_applied: Callable[[int], None] | None = None,
) -> int:
    """Run one bidirectional Event Log v3 delta exchange as the accepting peer."""
    send, recv = stream.send(), stream.recv()
    ts_ms = max(int(time.time() * 1000) if now_ms is None else int(now_ms), 1)
    guard = lock if lock is not None else nullcontext()
    peer_hello = await read_v3_frame(recv)
    with guard:
        local_delta = session.handle_hello_frame(peer_id, peer_hello)
        hello_frame = session.build_hello_frame()
    await write_v3_frame(send, local_delta)
    await write_v3_frame(send, hello_frame)
    peer_delta = await read_v3_frame(recv)
    with guard:
        accepted = session.apply_delta_frame(peer_id, peer_delta, ts_ms)
        if on_applied is not None:
            on_applied(accepted)
    if hasattr(send, "finish"):
        await send.finish()
    return accepted
