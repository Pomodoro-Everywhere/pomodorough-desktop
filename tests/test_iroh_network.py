from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from pomodorough.iroh_network import EndpointKeyStore, IrohService
from pomodorough.iroh_protocol import (
    ALPN,
    IrohProtocolError,
    decode_frame,
    encode_frame,
)


class MemorySecretStore:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def load(self, key: str) -> bytes | None:
        return self.values.get(key)

    def save(self, key: str, value: bytes) -> None:
        self.values[key] = value


class EndpointKeyStoreTests(unittest.TestCase):
    def test_key_is_stable_in_secure_store(self) -> None:
        secrets = MemorySecretStore()
        store = EndpointKeyStore(secrets)
        first = store.load_or_create()
        second = store.load_or_create()

        self.assertEqual(first, second)
        self.assertEqual(len(first), 32)
        self.assertEqual(secrets.values["endpoint-key-v1"], first)

    def test_malformed_saved_key_fails_closed_without_replacing_it(self) -> None:
        secrets = MemorySecretStore()
        secrets.values["endpoint-key-v1"] = b"short"

        with self.assertRaisesRegex(IrohProtocolError, "identity is invalid"):
            EndpointKeyStore(secrets).load_or_create()

        self.assertEqual(secrets.values["endpoint-key-v1"], b"short")

class IrohServiceBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.service = IrohService(
            Path(self.temporary.name) / "state.sqlite3",
            "device-12345678",
            key_store=EndpointKeyStore(MemorySecretStore()),
        )

    def tearDown(self) -> None:
        self.service.shutdown()
        self.temporary.cleanup()

    def test_lifecycle_reports_missing_room_and_worker_dependencies(self) -> None:
        failures: list[str] = []
        statuses: list[str] = []
        self.service.failure.connect(failures.append)
        self.service.status_changed.connect(statuses.append)

        self.assertFalse(self.service.running)
        self.service.refresh_invite()
        self.service.stop()
        self.assertEqual(failures, ["No Iroh room is active."])
        self.assertEqual(statuses, ["NOT CONNECTED"])

        with self.assertRaisesRegex(IrohProtocolError, "storage worker"):
            self.service._required_store()
        with self.assertRaisesRegex(IrohProtocolError, "endpoint is not running"):
            self.service._required_endpoint()
        with self.assertRaisesRegex(IrohProtocolError, "endpoint is not ready"):
            self.service._required_context()

        endpoint = object()
        store = object()
        self.service._endpoint = endpoint
        self.service._store = store  # type: ignore[assignment]
        self.service._room_id = "room-1"
        self.service._room_secret = bytes(range(32))
        self.service._endpoint_ticket = "ticket-1"
        self.assertTrue(self.service.running)
        self.assertIs(self.service._required_endpoint(), endpoint)
        self.assertIs(self.service._required_store(), store)
        self.assertEqual(
            self.service._required_context(),
            ("room-1", bytes(range(32)), "ticket-1"),
        )
        self.service._closing = True
        self.assertFalse(self.service.running)

    def test_serialized_operations_require_and_use_the_session_lock(self) -> None:
        async def value() -> str:
            return "complete"

        async def scenario() -> None:
            with self.assertRaisesRegex(IrohProtocolError, "event loop is not ready"):
                await self.service._serialized(value())
            self.service._session_lock = asyncio.Lock()
            self.assertEqual(await self.service._serialized(value()), "complete")

        asyncio.run(scenario())


@unittest.skipUnless(IrohService.availability()[0], IrohService.availability()[1])
class IrohLoopbackTests(unittest.TestCase):
    def test_actual_localhost_authenticated_frame_roundtrip(self) -> None:
        asyncio.run(self._roundtrip())

    async def _roundtrip(self) -> None:
        import iroh

        iroh.iroh_ffi.uniffi_set_event_loop(asyncio.get_running_loop())
        server = await iroh.Endpoint.bind(
            iroh.EndpointOptions(
                preset=iroh.preset_n0(),
                alpns=[ALPN],
                relay_mode=iroh.RelayMode.disabled(),
            )
        )
        client = await iroh.Endpoint.bind(
            iroh.EndpointOptions(
                preset=iroh.preset_n0(), relay_mode=iroh.RelayMode.disabled()
            )
        )
        secret = bytes(range(32))
        received = asyncio.Event()

        async def serve() -> None:
            incoming = await server.accept_next()
            connection = await (await incoming.accept()).connect()
            stream = await connection.accept_bi()
            body = decode_frame(await stream.recv().read_to_end(1024), secret)
            await stream.send().write_all(encode_frame(body, secret))
            await stream.send().finish()
            await received.wait()

        server_task = asyncio.create_task(serve())
        connection = await client.connect(server.addr(), ALPN)
        stream = await connection.open_bi()
        await stream.send().write_all(encode_frame(b"iroh-localhost", secret))
        await stream.send().finish()
        echoed = decode_frame(await stream.recv().read_to_end(1024), secret)
        received.set()

        self.assertEqual(echoed, b"iroh-localhost")
        connection.close(0, b"done")
        await server_task
        await client.close()
        await server.close()


if __name__ == "__main__":
    unittest.main()
