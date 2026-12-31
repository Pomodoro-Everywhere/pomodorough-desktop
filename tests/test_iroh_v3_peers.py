"""Two devices meet over Iroh v3 and keep the way back to each other."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from test_iroh_v3_transport import _QueuePipe, _StreamPair
from test_room_event_log_join import _prepare, joiner, room
from test_room_event_log_scope import NOW_MS, SECRET, _task_titles, store

from pomodorough.core import task_from_title
from pomodorough.iroh_network import IrohService
from pomodorough.iroh_protocol import MAX_PEERS, IrohProtocolError
from pomodorough.iroh_v3_routes import parse_peer_routes
from pomodorough.iroh_v3_sync import ALPN_V3, RoomInviteV3
from pomodorough.storage import Store

__all__ = ["joiner", "room", "store"]

CLOCK_S = (NOW_MS + 70_000) / 1000
HOST, GUEST, THIRD = "host", "guest", "third"


def _ticket(endpoint_id: str) -> str:
    return f"endpoint-{endpoint_id}"


def _parsed_ticket(text: str) -> SimpleNamespace:
    address = SimpleNamespace(id=lambda: text.removeprefix("endpoint-"))
    return SimpleNamespace(endpoint_addr=lambda: address)


@pytest.fixture(autouse=True)
def iroh_tickets() -> Any:
    tickets = SimpleNamespace(from_string=_parsed_ticket, from_addr=_ticket)
    with (
        patch.dict(sys.modules, {"iroh": SimpleNamespace(EndpointTicket=tickets)}),
        patch("time.time", return_value=CLOCK_S),
    ):
        yield


class _Device:
    """A service whose endpoint reaches the other devices of the test directly."""

    def __init__(self, name: str, path: Path, opened: Store, network: dict[str, _Device]) -> None:
        self.name, self.network = name, network
        self.service = IrohService(path / f"{name}.sqlite3", opened.device_id)
        self.service._store = opened
        self.service._start_room = AsyncMock()
        self.service._endpoint = SimpleNamespace(
            id=lambda: name, addr=lambda: name, connect=self._connect, is_closed=lambda: False
        )
        self.accepting: list[asyncio.Task[None]] = []
        self.closes: list[str] = []
        self.hangs_up = True
        network[name] = self

    def open_room(self, room_id: str) -> None:
        self.service._room_id, self.service._room_secret = room_id, SECRET
        self.service._endpoint_ticket = _ticket(self.name)

    async def _connect(self, address: Any, alpn: bytes) -> Any:
        peer = self.network[str(address.id())]
        there, back = _QueuePipe(), _QueuePipe()
        hung_up = asyncio.Event()

        def hang_up(*_reason: Any) -> None:
            self.closes.append("caller")
            hung_up.set()

        incoming = SimpleNamespace(
            alpn=lambda: alpn, remote_id=lambda: self.name, closed=hung_up.wait,
            close=lambda *_reason: self.closes.append("host"),
            accept_bi=AsyncMock(return_value=_StreamPair(back, there)),
        )
        accepted = SimpleNamespace(connect=AsyncMock(return_value=incoming))
        handshake = SimpleNamespace(accept=AsyncMock(return_value=accepted))
        generation = peer.service._generation
        peer.accepting.append(
            asyncio.create_task(peer.service._accept_incoming(handshake, generation))
        )
        return SimpleNamespace(
            remote_id=lambda: peer.name, close=hang_up if self.hangs_up else Mock(),
            open_bi=AsyncMock(return_value=_StreamPair(there, back)),
        )

    async def settle(self) -> None:
        await asyncio.gather(*self.accepting)

    def routes(self) -> dict[str, str]:
        peers = self.service._store.iroh_peers(self.service._room_id)
        return {peer["endpointId"]: peer["endpointTicket"] for peer in peers}


@pytest.fixture
def devices(tmp_path: Path, store: Store, joiner: Store, room: str) -> tuple[_Device, _Device]:
    network: dict[str, _Device] = {}
    host = _Device(HOST, tmp_path, store, network)
    guest = _Device(GUEST, tmp_path, joiner, network)
    _prepare(joiner, room)
    host.open_room(room)
    guest.open_room(room)
    return host, guest


async def _join(host: _Device, guest: _Device, room_id: str) -> None:
    await guest.service._join_room(RoomInviteV3(room_id, 1, _ticket(HOST), SECRET))
    await host.settle()


def test_host_reaches_a_device_that_just_joined(
    devices: tuple[_Device, _Device], store: Store, joiner: Store, room: str
) -> None:
    host, guest = devices

    async def scenario() -> bool:
        await _join(host, guest, room)
        store.queue_task_operation("upsert", task_from_title("Sent later"), now_ms=NOW_MS + 69_000)
        return await host.service._sync_peer_v3(_parsed_ticket(_ticket(GUEST)).endpoint_addr(), GUEST)

    assert asyncio.run(scenario())
    assert host.routes()[GUEST] == _ticket(GUEST)
    assert guest.routes()[HOST] == _ticket(HOST)
    assert "Sent later" in _task_titles(joiner)


@pytest.mark.parametrize("caller_hangs_up", [True, False])
def test_the_answering_device_closes_after_the_caller(
    devices: tuple[_Device, _Device], room: str, caller_hangs_up: bool
) -> None:
    host, guest = devices
    guest.hangs_up = caller_hangs_up
    host.service.PEER_CLOSE_TIMEOUT = 5 if caller_hangs_up else 0.01

    asyncio.run(_join(host, guest, room))

    assert guest.closes == (["caller", "host"] if caller_hangs_up else ["host"])


def test_joiner_learns_the_way_to_the_other_room_devices(
    devices: tuple[_Device, _Device], store: Store, room: str
) -> None:
    host, guest = devices
    store.upsert_iroh_peer(room, THIRD, _ticket(THIRD), "third-device-01", None, NOW_MS)

    asyncio.run(_join(host, guest, room))

    assert guest.routes()[THIRD] == _ticket(THIRD)


def test_interrupted_join_resumes_from_the_saved_route(
    devices: tuple[_Device, _Device], store: Store, joiner: Store, room: str
) -> None:
    host, guest = devices
    joiner.upsert_iroh_peer(room, HOST, _ticket(HOST), "host-device-001", None, NOW_MS)

    asyncio.run(guest.service._resume_join(room))

    assert joiner.active_iroh_room_id == room
    assert _task_titles(joiner) == _task_titles(store)


def test_hello_with_the_ticket_of_another_device_saves_nothing(
    devices: tuple[_Device, _Device], room: str
) -> None:
    host, _ = devices
    before = host.routes()
    hello = {"deviceId": "guest-device-01", "endpointTicket": _ticket(THIRD), "peers": []}

    with pytest.raises(IrohProtocolError, match="does not match"):
        host.service._save_peer_routes(GUEST, hello)

    assert host.routes() == before


def _hello(**changes: Any) -> dict[str, Any]:
    peer = {"endpointId": THIRD, "endpointTicket": _ticket(THIRD), "deviceId": "third-device-01"}
    return {
        "deviceId": "guest-device-01", "endpointTicket": _ticket(GUEST), "peers": [peer], **changes
    }


def test_hello_routes_keep_only_known_fields() -> None:
    routes = parse_peer_routes(_hello(displayName="Desk", vectorClock={}))
    assert routes == {**_hello(), "displayName": "Desk"}
    assert parse_peer_routes(_hello(displayName="Ж" * 64)) == _hello(displayName="Ж" * 64)
    assert parse_peer_routes(_hello(displayName="Ж" * 65)) == _hello()
    assert parse_peer_routes({"deviceId": "guest-device-01"}) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"endpointTicket": ""},
        {"endpointTicket": 7},
        {"endpointTicket": "e" * 16_385},
        {"deviceId": "no"},
        {"peers": {}},
        {"peers": ["peer"]},
        {"peers": [{"endpointTicket": _ticket(THIRD), "deviceId": "third-device-01"}]},
        {"peers": [{"endpointId": THIRD, "deviceId": "third-device-01"}]},
        {"peers": [_hello()["peers"][0]] * (MAX_PEERS + 1)},
    ],
)
def test_hello_with_malformed_routes_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(IrohProtocolError):
        parse_peer_routes(_hello(**changes))


def test_older_protocol_is_refused(devices: tuple[_Device, _Device]) -> None:
    host, _ = devices
    connection = SimpleNamespace(alpn=lambda: b"me.egigoka.pomodorough/sync/2", close=Mock())
    accepted = SimpleNamespace(connect=AsyncMock(return_value=connection))
    incoming = SimpleNamespace(accept=AsyncMock(return_value=accepted))

    asyncio.run(host.service._accept_incoming(incoming, host.service._generation))

    connection.close.assert_called_once_with(1, b"wrong protocol")
    assert ALPN_V3 == b"me.egigoka.pomodorough/sync/3"
