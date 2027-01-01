"""The network side of joining a room through its peer's event log copy."""

from __future__ import annotations

import asyncio
import secrets
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from test_iroh_v3_transport import _QueuePipe, _StreamPair
from test_room_event_log_join import JOINER_TASK, _log, _prepare, joiner, room
from test_room_event_log_scope import NOW_MS, ROOM_TASK, SECRET, _task_titles, store

from pomodorough.iroh_network import IrohService
from pomodorough.iroh_protocol import (
    IrohProtocolError,
    UnsupportedInviteVersionError,
)
from pomodorough.iroh_v3_join import parse_room_invite
from pomodorough.iroh_v3_sync import (
    ALPN_V3,
    IrohV3RoomSession,
    RoomInviteV3,
    create_invite_v3,
    parse_invite_v3,
)
from pomodorough.iroh_v3_transport import exchange_v3_responder
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store

__all__ = ["joiner", "room", "store"]

PEER = "peer-a"
TICKET = "endpointa"
OWN_ID, OWN_TICKET = "joiner", "endpointjoiner"
JOINED_MS = NOW_MS + 70_000


class _RoomPeer:
    """An endpoint whose only reachable peer serves the room from its own log."""

    def __init__(self, room_store: Store, room_id: str, secret: bytes = SECRET) -> None:
        core = SharedCore()
        self.session = IrohV3RoomSession(
            _log(room_store), core.dispatch, secret, room_id=room_id, active_peer_ids=["joiner"]
        )
        self.alpns: list[bytes] = []
        self.closed = Mock()
        self.serving: asyncio.Task[Any] | None = None

    def addr(self) -> str:
        return "joiner-address"

    async def connect(self, _address: Any, alpn: bytes) -> Any:
        self.alpns.append(alpn)
        return SimpleNamespace(remote_id=lambda: PEER, open_bi=self._open, close=self.closed)

    async def _open(self) -> _StreamPair:
        there, back = _QueuePipe(), _QueuePipe()
        self.serving = asyncio.create_task(self._serve(_StreamPair(back, there), back))
        return _StreamPair(there, back)

    async def _serve(self, stream: _StreamPair, back: _QueuePipe) -> None:
        try:
            await exchange_v3_responder(stream, self.session, "joiner", now_ms=JOINED_MS)
        finally:
            await back.finish()


def _service(tmp_path: Path, joiner: Store, peer: _RoomPeer) -> IrohService:
    service = IrohService(tmp_path / "joiner.sqlite3", "joining-device")
    service._store = joiner
    service._start_room = AsyncMock()
    service._stop_endpoint = AsyncMock()
    service._endpoint = peer
    service._room_id, service._room_secret = peer.session.room_id, SECRET
    return service


def _ticket(text: str) -> SimpleNamespace:
    """A parsed endpoint ticket. This device and its peer have one each."""
    endpoint_id = {TICKET: PEER, OWN_TICKET: OWN_ID}[text]
    return SimpleNamespace(endpoint_addr=lambda: SimpleNamespace(id=lambda: endpoint_id))


def _join(
    service: IrohService, room_id: str, secret: bytes = SECRET,
    start: Callable[[RoomInviteV3], None] | None = None,
) -> None:
    tickets = SimpleNamespace(from_string=_ticket, from_addr=lambda _address: OWN_TICKET)
    iroh = SimpleNamespace(EndpointTicket=tickets)
    invite = RoomInviteV3(room_id, 1, TICKET, secret)
    with (
        patch.dict(sys.modules, {"iroh": iroh}),
        patch("time.time", return_value=JOINED_MS / 1000),
    ):
        if start is None:
            asyncio.run(service._join_room(invite))
        else:
            start(invite)


def test_invite_join_takes_the_room_over_the_event_log(
    tmp_path: Path, store: Store, joiner: Store, room: str
) -> None:
    _prepare(joiner, room)
    peer = _RoomPeer(store, room)
    service = _service(tmp_path, joiner, peer)
    joined = Mock()
    service.joined.connect(joined)

    _join(service, room)

    assert peer.alpns == [ALPN_V3]
    assert joiner.active_iroh_room_id == room
    assert _task_titles(joiner) == _task_titles(store)
    assert ROOM_TASK["title"] in _task_titles(joiner)
    joined.assert_called_once_with()
    peer.closed.assert_called_once_with(0, b"done")


def test_join_of_a_room_held_as_records_keeps_its_board_marks(
    tmp_path: Path, store: Store, joiner: Store, room: str
) -> None:
    joiner.create_iroh_room(SECRET, now_ms=NOW_MS + 4)
    joiner.leave_iroh_room()
    _prepare(joiner, room)
    service = _service(tmp_path, joiner, _RoomPeer(store, room))
    service._session_lock = asyncio.Lock()
    service._submit = lambda operation, *, tracked: asyncio.run(operation) or Mock()
    mark = {
        "taskId": JOINER_TASK["id"], "done": True,
        "editId": "mark-1", "updatedAtMs": NOW_MS + 5,
    }

    _join(service, room, start=lambda invite: service.join_room(invite, [mark]))

    assert service.join_outcome == "joined"
    rows = joiner.v2_task_completions()
    assert [(row["taskId"], row["done"]) for row in rows] == [(JOINER_TASK["id"], True)]


def test_peer_with_another_secret_joins_nothing(
    tmp_path: Path, store: Store, joiner: Store, room: str
) -> None:
    _prepare(joiner, room)
    service = _service(tmp_path, joiner, _RoomPeer(store, room, secrets.token_bytes(32)))

    with pytest.raises(IrohProtocolError):
        _join(service, room)

    assert joiner.active_iroh_room_id is None
    service._stop_endpoint.assert_awaited_once()


def test_room_with_its_own_log_invites_over_the_event_log(
    tmp_path: Path, store: Store, room: str
) -> None:
    service = IrohService(tmp_path / "room.sqlite3", "room-device")
    service._store = store
    service._room_id, service._room_secret = room, SECRET
    service._endpoint, service._endpoint_ticket = SimpleNamespace(), TICKET
    service._current_endpoint_ticket = lambda: TICKET
    invites: list[str] = []
    service.invite_ready.connect(invites.append)

    service._emit_invite_if_ready()

    invite = parse_invite_v3(invites[0])
    assert (invite.room_id, invite.room_secret, invite.key_epoch) == (room, SECRET, 1)


def test_room_invite_text_from_an_older_app_asks_for_an_update(room: str) -> None:
    text = create_invite_v3(room, 1, SECRET, TICKET, "Desk")
    assert parse_room_invite(text) == RoomInviteV3(room, 1, TICKET, SECRET, "Desk")
    with pytest.raises(UnsupportedInviteVersionError):
        parse_room_invite("pomodorough1.e30")
    with pytest.raises(IrohProtocolError, match="prefix"):
        parse_room_invite("anything else")


def test_invite_with_a_later_key_epoch_asks_for_an_update(room: str) -> None:
    with pytest.raises(UnsupportedInviteVersionError):
        parse_room_invite(create_invite_v3(room, 2, SECRET, TICKET))
