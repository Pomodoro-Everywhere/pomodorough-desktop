from __future__ import annotations

import asyncio
import random
import secrets
import sys
import threading
import time
from concurrent.futures import CancelledError, Future
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Coroutine

from PySide6.QtCore import QObject, Signal

from .event_log_runtime import EventLogRuntime
from .event_log_sync import EventLogSyncStore
from .failure_notice import describe_failure
from .iroh_protocol import (
    ALPN,
    MAX_ENDPOINT_TICKET,
    MAX_FRAME_BODY,
    MAX_INVENTORY,
    MAX_OPERATION_REFS,
    MAX_PEERS,
    PEER_CAPABILITIES,
    PROTOCOL_VERSION,
    IrohProtocolError,
    ImmutableConflict,
    RoomInvite,
    create_invite,
    decode_frame,
    decode_message,
    encode_frame,
    encode_message,
    parse_invite,
    valid_identifier,
)
from .iroh_v3_join import ROOM_KEY_EPOCH, receive_room_copy
from .iroh_v3_sync import ALPN_V3, IrohV3RoomSession, RoomInviteV3, create_invite_v3
from .iroh_v3_transport import exchange_v3_initiator, exchange_v3_responder
from .localization import Strings
from .sentry_monitoring import capture_exception
from .shared_core import SharedCore
from .storage import Store
from .secure_store import PlatformSecretStore
from .uuid7 import reserve_uuid7


def _endpoint_has_relay(endpoint: Any) -> bool | None:
    addr_fn = getattr(endpoint, "addr", None)
    if not callable(addr_fn):
        return None
    addr = addr_fn()
    relay_urls = getattr(addr, "relay_urls", None)
    if callable(relay_urls):
        return bool(list(relay_urls()))
    relay_url = getattr(addr, "relay_url", None)
    if callable(relay_url):
        return bool(relay_url())
    if hasattr(addr, "relay_url"):
        return bool(addr.relay_url)
    return None


def _peer_excluded_domains(capabilities: list[str] | None) -> frozenset[str]:
    if isinstance(capabilities, list) and "task-plans-v1" in capabilities:
        return frozenset()
    return frozenset({"taskPlan"})


class EndpointKeyStore:
    def __init__(self, secret_store: PlatformSecretStore | None = None) -> None:
        self.secret_store = secret_store or PlatformSecretStore()
        self.key = "endpoint-key-v1"

    def load_or_create(self) -> bytes:
        secret = self.secret_store.load(self.key)
        if secret is None:
            secret = secrets.token_bytes(32)
            self.secret_store.save(self.key, secret)
        if len(secret) != 32:
            raise IrohProtocolError("Saved Iroh endpoint identity is invalid.")
        return secret


class IrohService(QObject):
    MAX_PENDING_HANDSHAKES = 16
    MAX_AUTHENTICATED_CONNECTIONS = 8
    MAX_CONCURRENT_PEER_SYNCS = 4
    HANDSHAKE_TIMEOUT = 10
    REQUEST_TIMEOUT = 30
    CONNECTION_IDLE_TIMEOUT = 2
    status_changed = Signal(str)
    details_changed = Signal(object)
    invite_ready = Signal(str)
    joined = Signal()
    projection_changed = Signal()
    failure = Signal(str)

    def __init__(
        self,
        database_path: Path,
        device_id: str,
        *,
        key_store: EndpointKeyStore | None = None,
        strings: Strings | None = None,
    ) -> None:
        super().__init__()
        self.strings = strings or Strings()
        self.database_path = Path(database_path)
        self.device_id = device_id
        self.key_store = key_store or EndpointKeyStore()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._endpoint: Any = None
        self._store: Store | None = None
        self._room_id: str | None = None
        self._room_secret: bytes | None = None
        self._v3_session: IrohV3RoomSession | None = None
        self._endpoint_ticket: str | None = None
        self._accept_task: asyncio.Task[Any] | None = None
        self._periodic_task: asyncio.Task[Any] | None = None
        self._connection_tasks: set[asyncio.Task[Any]] = set()
        self._operations: set[Future[Any]] = set()
        self._generation = 0
        self._closing = False
        self._relay_ready = False
        self._invite_requested = False
        self._session_lock: asyncio.Lock | None = None
        self._authenticated_connections = 0
        self.workspace_lock = threading.RLock()
        self.join_allowed: Callable[[], bool] | None = None
        self.join_pending = False
        self.join_outcome: str | None = None
        self._join_generation = 0

    @staticmethod
    def availability() -> tuple[bool, str]:
        try:
            import iroh  # noqa: F401 - verifies native wheel loadability
        except (ImportError, OSError) as error:
            return (
                False,
                "Iroh support unavailable: install optional dependency iroh==1.1.0 "
                f"for a supported platform ({error}).",
            )
        return True, "Iroh 1.1.0 ready"

    @staticmethod
    def _platform_name() -> str:
        if sys.platform == "darwin":
            return "macos"
        if sys.platform.startswith("linux"):
            return "linux"
        if sys.platform == "win32":
            return "windows"
        raise IrohProtocolError(
            "Iroh synchronization protocol v2 is unavailable on this operating system."
        )

    @property
    def running(self) -> bool:
        return self._endpoint is not None and not self._closing

    def start_room(self, room_id: str, *, emit_invite: bool = False) -> None:
        self._invalidate_join()
        self._submit(
            self._serialized(self._start_room(room_id, emit_invite=emit_invite)),
            tracked=True,
        )

    def join_room(
        self,
        invite: RoomInvite | RoomInviteV3,
        completions: Sequence[dict[str, Any]] = (),
    ) -> None:
        """``completions`` are the board marks of a room saved before event logs."""
        self._submit_join(invite.room_id, invite, completions)

    def resume_join(self, room_id: str) -> None:
        self._submit_join(room_id, None)

    def _invalidate_join(self) -> None:
        with self.workspace_lock:
            self._join_generation += 1
            self.join_pending = False
            self.join_outcome = None

    def _submit_join(
        self,
        room_id: str,
        invite: RoomInvite | RoomInviteV3 | None,
        completions: Sequence[dict[str, Any]] = (),
    ) -> None:
        with self.workspace_lock:
            self._invalidate_join()
            self.join_pending = True
            generation = self._join_generation
            allowed, self.join_allowed = self.join_allowed, None
            operation = self._run_join(room_id, invite, generation, allowed, completions)
            try:
                future = None if self._closing else self._submit(operation, tracked=True)
            except Exception:
                operation.close()
                self.join_pending = False
                self.join_outcome = "failed"
                raise
            if future is None:
                operation.close()
                self.join_pending = False
                self.join_outcome = "failed"
                self.failure.emit(self.strings.text("network.iroh_join_not_started"))

    async def _run_join(
        self, room_id: str, invite: RoomInvite | RoomInviteV3 | None, generation: int,
        allowed: Callable[[], bool] | None, completions: Sequence[dict[str, Any]] = (),
    ) -> None:
        operation = self._join_current(room_id, invite, generation, allowed, completions)
        try:
            await self._serialized(operation)
        except asyncio.CancelledError:
            with self.workspace_lock:
                if generation == self._join_generation:
                    self.join_pending = False
                    self.join_outcome = "cancelled"
                    self.failure.emit(
                        self.strings.text("network.iroh_join_cancelled")
                    )
            raise
        except Exception:
            with self.workspace_lock:
                if generation == self._join_generation:
                    self.join_outcome = "failed"
                    raise
        finally:
            operation.close()
            with self.workspace_lock:
                if generation == self._join_generation:
                    self.join_pending = False

    async def _join_current(
        self, room_id: str, invite: RoomInvite | RoomInviteV3 | None, generation: int,
        allowed: Callable[[], bool] | None, completions: Sequence[dict[str, Any]] = (),
    ) -> None:
        with self.workspace_lock:
            if generation != self._join_generation or self._closing:
                return
        try:
            if invite is None:
                await self._resume_join(room_id, generation, allowed)
            else:
                await self._join_room(invite, generation, allowed, completions)
        except asyncio.CancelledError:
            await self._stop_endpoint()
            raise

    def refresh_invite(self) -> None:
        if self._room_id is None:
            self.failure.emit(self.strings.text("network.iroh_no_active_room"))
            return
        self._submit(self._emit_invite(), tracked=True)

    def sync_now(self) -> None:
        self._submit(self._serialized(self._sync_known_peers()), tracked=True)

    def stop(self) -> None:
        self._invalidate_join()
        if self._loop is None:
            self.status_changed.emit("NOT CONNECTED")
            return
        self._cancel_operations()
        self._submit(self._stop_endpoint())

    def shutdown(self) -> None:
        self._closing = True
        self._invalidate_join()
        loop = self._loop
        thread = self._thread
        if loop is None or thread is None:
            return
        self._cancel_operations()
        try:
            future = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
            future.result(timeout=10)
        except Exception as error:
            # Best-effort shutdown: the loop is stopping anyway, but a hung
            # or failed teardown hides real bugs, so report it.
            capture_exception(error)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=10)
        self._thread = None
        self._loop = None
        self._ready.clear()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and self._thread is not None and self._thread.is_alive():
            return self._loop
        available, reason = self.availability()
        if not available:
            self.status_changed.emit("UNAVAILABLE")
            self.failure.emit(self.strings.text("network.iroh_not_packaged"))
            raise IrohProtocolError(reason)
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="pomodorough-iroh",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(timeout=10) or self._loop is None:
            raise IrohProtocolError("Iroh event loop did not start.")
        return self._loop

    def _run_loop(self) -> None:
        import iroh

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        iroh.iroh_ffi.uniffi_set_event_loop(loop)
        self._loop = loop
        self._store = Store(self.database_path)
        self._session_lock = asyncio.Lock()
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            if self._store is not None:
                self._store.close()
                self._store = None
            self._session_lock = None
            loop.close()

    def _submit(
        self, coroutine: Coroutine[Any, Any, Any], *, tracked: bool = False
    ) -> Future[Any] | None:
        try:
            loop = self._ensure_loop()
        except IrohProtocolError:
            coroutine.close()
            return None
        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        if tracked:
            self._operations.add(future)

        def completed(result: Future[Any]) -> None:
            self._operations.discard(result)
            try:
                result.result()
            except (asyncio.CancelledError, CancelledError):
                return
            except Exception as error:
                # D32: background worker failure hides app bugs behind a
                # generic UNAVAILABLE status, so report it staying non-fatal.
                # Cancellation above stays silent (expected shutdown race).
                capture_exception(error)
                self.status_changed.emit("UNAVAILABLE")
                self.failure.emit(describe_failure(self.strings, error).sentence)

        future.add_done_callback(completed)
        return future

    def _cancel_operations(self) -> None:
        for future in tuple(self._operations):
            future.cancel()
        self._operations.clear()

    async def _start_room(self, room_id: str, *, emit_invite: bool) -> None:
        import iroh

        store = self._required_store()
        room_secret = store.iroh_room_secret(room_id)
        if (
            self._endpoint is not None
            and self._room_id == room_id
            and not self._endpoint.is_closed()
        ):
            if emit_invite or store.active_iroh_room_id == room_id:
                await self._emit_invite()
            return
        await self._stop_endpoint()
        self._v3_session = None
        self._ensure_v3_session(room_id, room_secret)
        owner = self._generation
        opened = await self._open_room_endpoint(iroh, owner)
        if opened is None:
            return
        endpoint, relay_ready = opened
        self._activate_room_endpoint(
            iroh, endpoint, room_id, room_secret, relay_ready
        )
        if emit_invite or store.active_iroh_room_id == room_id:
            await self._emit_invite()

    async def _open_room_endpoint(
        self, iroh: Any, owner: int
    ) -> tuple[Any, bool] | None:
        self.status_changed.emit("OPENING ROUTE")
        endpoint_secret = self.key_store.load_or_create()
        endpoint = await iroh.Endpoint.bind(
            iroh.EndpointOptions(
                preset=iroh.preset_n0(),
                secret_key=endpoint_secret,
                alpns=[ALPN_V3, ALPN],
            )
        )
        if owner != self._generation or self._closing:
            await endpoint.close()
            return None
        try:
            try:
                async with asyncio.timeout(8):
                    await endpoint.online()
                    while _endpoint_has_relay(endpoint) is False:
                        await asyncio.sleep(0.1)
            except TimeoutError:
                relay_ready = False
            else:
                relay_ready = True
        except asyncio.CancelledError:
            await endpoint.close()
            raise
        if owner != self._generation or self._closing:
            await endpoint.close()
            return None
        return endpoint, relay_ready

    def _activate_room_endpoint(
        self, iroh: Any, endpoint: Any, room_id: str,
        room_secret: bytes, relay_ready: bool,
    ) -> None:
        self._endpoint = endpoint
        self._room_id = room_id
        self._room_secret = room_secret
        self._ensure_v3_session(room_id, room_secret)
        self._endpoint_ticket = str(iroh.EndpointTicket.from_addr(endpoint.addr()))
        self._relay_ready = relay_ready
        self._generation += 1
        generation = self._generation
        self._accept_task = asyncio.create_task(self._accept_loop(generation))
        self._periodic_task = asyncio.create_task(self._periodic_sync(generation))
        self._emit_ready_status()
        self._emit_details()

    async def _stop_endpoint(self) -> None:
        self._generation += 1
        current = asyncio.current_task()
        tasks = [
            task
            for task in (self._accept_task, self._periodic_task)
            if task and task is not current
        ]
        tasks.extend(self._connection_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._accept_task = None
        self._periodic_task = None
        self._connection_tasks.clear()
        endpoint = self._endpoint
        self._endpoint = None
        self._endpoint_ticket = None
        self._room_id = None
        self._room_secret = None
        self._relay_ready = False
        self._invite_requested = False
        if endpoint is not None and not endpoint.is_closed():
            await endpoint.close()
        self.status_changed.emit("NOT CONNECTED")
        self.details_changed.emit({})

    async def _shutdown(self) -> None:
        self._closing = True
        await self._stop_endpoint()

    def _emit_invite_if_ready(self) -> None:
        self._invite_requested = True
        store = self._required_store()
        room_id, secret, _ticket = self._required_context()
        ticket = self._current_endpoint_ticket()
        room = store.iroh_room(room_id)
        if room is None:
            raise IrohProtocolError("Iroh room metadata is missing.")
        name = room.get("roomName")
        if self._ensure_v3_session(room_id, secret) is not None:
            invite = create_invite_v3(room_id, ROOM_KEY_EPOCH, secret, ticket, name)
        else:
            invite = create_invite(secret, ticket, name)
        self.invite_ready.emit(invite)

    async def _emit_invite(self) -> None:
        self._emit_invite_if_ready()

    async def _join_room(
        self, invite: RoomInvite | RoomInviteV3, generation: int | None = None,
        allowed: Callable[[], bool] | None = None,
        completions: Sequence[dict[str, Any]] = (),
    ) -> None:
        import iroh

        store = self._required_store()
        generation = self._join_generation if generation is None else generation
        origin = (store.replication_mode, store.active_iroh_room_id)
        try:
            await self._start_room(invite.room_id, emit_invite=False)
            endpoint = self._required_endpoint()
            parsed = iroh.EndpointTicket.from_string(invite.endpoint_ticket)
            if str(parsed.endpoint_addr().id()) != invite.endpoint_id:
                raise IrohProtocolError("Invite endpoint ticket identity changed.")
            by_log = isinstance(invite, RoomInviteV3)
            async with asyncio.timeout(30):
                connection = await endpoint.connect(
                    parsed.endpoint_addr(), ALPN_V3 if by_log else ALPN
                )
            if str(connection.remote_id()) != invite.endpoint_id:
                connection.close(1, b"ticket identity mismatch")
                raise IrohProtocolError("Connected endpoint does not match invite ticket.")
            copy = None
            if by_log:
                copy = await self._receive_room_copy(connection, invite)
            else:
                await self._exchange(connection)
            self._complete_join(
                invite.room_id, generation, allowed, origin, copy, completions
            )
        except Exception:
            await self._stop_endpoint()
            raise

    async def _receive_room_copy(
        self, connection: Any, invite: RoomInviteV3
    ) -> dict[str, Any]:
        core = getattr(self._required_store(), "_shared_core", None) or SharedCore()
        try:
            async with asyncio.timeout(30):
                stream = await connection.open_bi()
                return await receive_room_copy(
                    stream, invite, invite.endpoint_id, self.device_id,
                    core.dispatch, lock=self.workspace_lock,
                )
        finally:
            connection.close(0, b"done")

    def _complete_join(
        self, room_id: str, generation: int, allowed: Callable[[], bool] | None,
        origin: tuple[str, str | None], copy: dict[str, Any] | None = None,
        completions: Sequence[dict[str, Any]] = (),
    ) -> None:
        with self.workspace_lock:
            if generation != self._join_generation or self._closing:
                return
            store = self._required_store()
            if ((allowed is not None and not allowed())
                    or origin != (store.replication_mode, store.active_iroh_room_id)):
                raise IrohProtocolError("Iroh room join was superseded.")
            if copy is None:
                store.activate_joined_iroh_room(room_id)
            else:
                store.join_iroh_room_log(room_id, copy, completions)
            self._v3_session = None
            self.join_pending = False
            self.join_outcome = "joined"
            self.projection_changed.emit()
            self.joined.emit()
            self._emit_details()
            if (
                self._endpoint is not None
                and callable(getattr(self._endpoint, "addr", None))
                and self._room_id == room_id
                and self._room_secret is not None
                and self._endpoint_ticket is not None
            ):
                self._emit_invite_if_ready()

    async def _resume_join(
        self, room_id: str, generation: int | None = None,
        allowed: Callable[[], bool] | None = None,
    ) -> None:
        store = self._required_store()
        generation = self._join_generation if generation is None else generation
        origin = (store.replication_mode, store.active_iroh_room_id)
        await self._start_room(room_id, emit_invite=False)
        peers = store.iroh_peers(room_id)
        if not peers:
            raise IrohProtocolError("Incomplete Iroh room has no saved peer route.")
        import iroh

        last_error: Exception | None = None
        for peer in peers:
            try:
                ticket = iroh.EndpointTicket.from_string(peer["endpointTicket"])
                async with asyncio.timeout(30):
                    connection = await self._required_endpoint().connect(
                        ticket.endpoint_addr(), ALPN
                    )
                if str(connection.remote_id()) != peer["endpointId"]:
                    raise IrohProtocolError("Connected peer identity changed.")
                await self._exchange(connection)
                self._complete_join(room_id, generation, allowed, origin)
                return
            except Exception as error:
                last_error = error
        await self._stop_endpoint()
        raise IrohProtocolError(
            f"Incomplete Iroh room could not resume: {last_error or 'no reachable peer'}"
        )

    async def _accept_loop(self, generation: int) -> None:
        endpoint = self._required_endpoint()
        while generation == self._generation and not endpoint.is_closed():
            try:
                incoming = await endpoint.accept_next()
            except asyncio.CancelledError:
                raise
            except Exception:
                # D25 triage: accept_next failures are transient transport
                # noise (endpoint churn, runtime hiccups) on a hot loop with
                # 0.1s backoff; capturing every tick would spam Sentry.
                # Health surfaces via status/details plus the captured
                # shed/ignore failures below, so stay silent here.
                # D30 sampled-capture decision: still silent, no sampled
                # capture. Volume is per-tick hot-loop noise with no
                # per-event signal; degrading transport already reports via
                # the shed/ignore captures below.
                await asyncio.sleep(0.1)
                continue
            if incoming is None:
                return
            if len(self._connection_tasks) >= self.MAX_PENDING_HANDSHAKES:
                try:
                    await incoming.ignore()
                except Exception as error:
                    # Shed under load is by design, but a failed shed means
                    # the transport is degrading further; report it.
                    capture_exception(error)
                continue
            task = asyncio.create_task(
                self._accept_incoming(incoming, generation)
            )
            self._connection_tasks.add(task)
            task.add_done_callback(self._connection_tasks.discard)

    async def _accept_incoming(self, incoming: Any, generation: int) -> None:
        connection = None
        try:
            async with asyncio.timeout(self.HANDSHAKE_TIMEOUT):
                connection = await (await incoming.accept()).connect()
            if generation != self._generation or connection.alpn() not in (ALPN, ALPN_V3):
                connection.close(1, b"wrong protocol")
                return
            if connection.alpn() == ALPN_V3 and self._v3_session is None:
                connection.close(1, b"v3 session unavailable")
                return
            if self._authenticated_connections >= self.MAX_AUTHENTICATED_CONNECTIONS:
                connection.close(1, b"connection limit")
                return
            self._authenticated_connections += 1
            try:
                if connection.alpn() == ALPN_V3:
                    await self._handle_incoming_v3(connection)
                else:
                    await self._handle_incoming(connection, generation)
            finally:
                self._authenticated_connections -= 1
        except asyncio.CancelledError:
            raise
        except Exception:
            # D25 triage: handshake failures are peer-caused and frequent
            # (bad hello, timeout, protocol mismatch, superseded
            # generation) from untrusted remote input; capturing every bad
            # peer would spam Sentry and risk peer PII. The failed refusal
            # cleanup below stays captured (degrading transport) and join
            # outcome surfaces via failure/status signals, so only
            # close/refuse here and stay silent.
            # D30 sampled-capture decision: still silent, no sampled
            # capture. Even 1% would be untrusted-peer PII noise without
            # app-bug signal; refusal-cleanup failures stay captured.
            if connection is not None:
                connection.close(1, b"handshake failed")
            else:
                try:
                    await incoming.ignore()
                except Exception as error:
                    # The handshake already failed; a failed refusal cleanup
                    # hides peer-visible join breakage, so report it.
                    capture_exception(error)

    def set_v3_session(self, session: IrohV3RoomSession | None) -> None:
        self._v3_session = session

    def _ensure_v3_session(self, room_id: str, room_secret: bytes) -> IrohV3RoomSession | None:
        if self._v3_session is not None and self._v3_session.room_id == room_id:
            return self._v3_session
        store = self._store
        if store is None or not hasattr(store, "connection"):
            return self._v3_session
        if store.replication_mode != "iroh" or store.active_iroh_room_id != room_id:
            return None
        marker = EventLogRuntime(store).cutover()
        if not (isinstance(marker, dict) and marker.get("active") is True and marker.get("roomId") == room_id):
            return None
        core = getattr(store, "_shared_core", None) or SharedCore()
        peers = [peer["endpointId"] for peer in store.iroh_peers(room_id)]
        log_store = EventLogSyncStore(store.connection, self.device_id, core.dispatch)
        self._v3_session = IrohV3RoomSession(
            log_store, core.dispatch, room_secret, room_id=room_id, active_peer_ids=peers,
        )
        return self._v3_session

    def _reconcile_v3_projection_locked(self, accepted: int) -> bool:
        if accepted > 0:
            self._v3_projection_dirty = True
        if not getattr(self, "_v3_projection_dirty", False):
            return False
        store = self._store
        if store is None:
            return False
        EventLogRuntime(store).install_current_projection()
        self._v3_projection_dirty = False
        return True

    def _active_v3_session(self, peer_id: str) -> IrohV3RoomSession | None:
        session = self._v3_session
        if session is None and self._room_id and self._room_secret:
            session = self._ensure_v3_session(self._room_id, self._room_secret)
        if session is not None and peer_id not in session.membership.get("revokedPeerIds", ()):
            active = set(session.membership.get("activePeerIds") or ())
            if peer_id not in active:
                session.membership["activePeerIds"] = sorted(active | {peer_id})
        return session

    async def _handle_incoming_v3(self, connection: Any) -> None:
        peer_id = str(connection.remote_id())
        session = self._active_v3_session(peer_id)
        if session is None:
            connection.close(1, b"v3 session unavailable")
            return
        changed = False

        def on_applied(accepted: int) -> None:
            nonlocal changed
            changed = self._reconcile_v3_projection_locked(accepted) or changed

        try:
            async with asyncio.timeout(self.HANDSHAKE_TIMEOUT):
                stream = await connection.accept_bi()
            async with asyncio.timeout(30):
                await exchange_v3_responder(
                    stream, session, peer_id, lock=self.workspace_lock, on_applied=on_applied
                )
        finally:
            if changed:
                self.projection_changed.emit()
            connection.close(0, b"done")

    async def _sync_peer_v3(self, endpoint_addr: Any, expected_peer_id: str) -> bool:
        session = self._active_v3_session(expected_peer_id)
        if session is None or self._endpoint is None:
            return False
        try:
            async with asyncio.timeout(30):
                connection = await self._endpoint.connect(endpoint_addr, ALPN_V3)
        except Exception:  # noqa: BLE001 - peer may only support legacy ALPN v2
            return False
        if str(connection.remote_id()) != expected_peer_id:
            connection.close(1, b"peer identity mismatch")
            raise IrohProtocolError("Connected peer identity changed.")
        changed = False

        def on_applied(accepted: int) -> None:
            nonlocal changed
            changed = self._reconcile_v3_projection_locked(accepted) or changed

        try:
            async with asyncio.timeout(30):
                stream = await connection.open_bi()
                await exchange_v3_initiator(
                    stream, session, expected_peer_id, lock=self.workspace_lock, on_applied=on_applied
                )
            return True
        finally:
            if changed:
                self.projection_changed.emit()
            connection.close(0, b"done")

    async def _handle_incoming(self, connection: Any, generation: int) -> None:
        secret = self._required_context()[1]
        async with asyncio.timeout(self.HANDSHAKE_TIMEOUT):
            hello_stream = await connection.accept_bi()
        hello = await self._read_message(hello_stream.recv(), secret, 32 * 1024)
        if hello["kind"] != "hello":
            connection.close(1, b"hello required")
            return
        self._validate_hello(hello, str(connection.remote_id()))
        self._save_peer(hello, str(connection.remote_id()))
        await self._write_message(
            self._local_hello(hello["requestId"]), hello_stream.send(), secret
        )
        peer_caps = hello.get("capabilities")
        await self._exchange_after_hello(
            connection,
            generation,
            peer_caps if isinstance(peer_caps, list) else None,
        )

    async def _serve_requests(
        self,
        connection: Any,
        generation: int,
        peer_capabilities: list[str] | None = None,
    ) -> None:
        remote_id_fn = getattr(connection, "remote_id", None)
        remote_id = str(remote_id_fn()) if callable(remote_id_fn) else None
        while generation == self._generation and connection.close_reason() is None:
            try:
                async with asyncio.timeout(self.CONNECTION_IDLE_TIMEOUT):
                    stream = await connection.accept_bi()
                await self._handle_request(stream, peer_capabilities, remote_id=remote_id)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                return
            except Exception:
                # D25 triage: serving untrusted peer requests; expected
                # protocol errors already become error responses inside
                # _handle_request, so survivors are peer disconnects and
                # store/encode races. Capturing every disconnect would spam
                # Sentry; aggregate health surfaces via WAITING FOR PEERS /
                # ready status, so close and stay silent.
                # D28 re-triage: still silent by intent (peer-driven close
                # is the common case, not an app bug); no sampled capture
                # because even 1% would be peer-PII noise without signal.
                # D30 sampled-capture decision: re-affirmed silent, no
                # sampled capture.
                connection.close(0, b"connection ended")
                return

    async def _handle_request(
        self,
        stream: Any,
        peer_capabilities: list[str] | None = None,
        *,
        remote_id: str | None = None,
    ) -> None:
        room_id, secret, _ticket = self._required_context()
        try:
            request = await self._read_message(stream.recv(), secret)
        except IrohProtocolError:
            await stream.recv().stop(1)
            await stream.send().reset(1)
            return
        try:
            response = self._dispatch_request(
                room_id, request, peer_capabilities, remote_id=remote_id
            )
        except ImmutableConflict:
            response = self._error(
                request, "immutable_conflict", "Room requires immutable-ID repair."
            )
        except ValueError as error:
            response = self._error(request, "invalid_request", str(error))
        await self._write_message(response, stream.send(), secret)

    def _dispatch_request(
        self,
        room_id: str,
        request: dict[str, Any],
        peer_capabilities: list[str] | None,
        *,
        remote_id: str | None = None,
    ) -> dict[str, Any]:
        if request["roomId"] != room_id:
            return self._error(request, "wrong_room", "Request names a different room.")
        if request["kind"] == "inventory":
            excluded = _peer_excluded_domains(peer_capabilities)
            entries, cursor = self._inventory_for_peer(
                room_id, request["after"], request["limit"], excluded
            )
            return self._envelope(
                request["requestId"], "inventoryResult", entries=entries, next=cursor
            )
        if request["kind"] == "operations":
            try:
                records = self._required_store().iroh_operations(room_id, request["refs"])
            except KeyError:
                return self._error(request, "not_found", "Requested operation was not found.")
            return self._envelope(request["requestId"], "operationsResult", records=records)
        if request["kind"] == "peers":
            peers = self._gossip_peers(room_id, exclude_endpoint_id=remote_id)
            return self._envelope(request["requestId"], "peersResult", peers=peers)
        return self._error(
            request,
            "invalid_request",
            "Only inventory, operations, and peers requests are allowed after hello.",
        )

    def _gossip_peers(
        self, room_id: str, *, exclude_endpoint_id: str | None = None
    ) -> list[dict[str, Any]]:
        gossip: list[dict[str, Any]] = []
        for peer in self._required_store().iroh_peers(room_id):
            endpoint_id = peer.get("endpointId")
            ticket = peer.get("endpointTicket")
            device_id = peer.get("deviceId")
            if (
                not isinstance(endpoint_id, str)
                or not endpoint_id
                or endpoint_id == exclude_endpoint_id
                or not isinstance(ticket, str)
                or not 1 <= len(ticket.encode("utf-8")) <= MAX_ENDPOINT_TICKET
                or not valid_identifier(device_id)
            ):
                continue
            entry: dict[str, Any] = {
                "endpointId": endpoint_id,
                "endpointTicket": ticket,
                "deviceId": device_id,
            }
            display_name = peer.get("displayName")
            if isinstance(display_name, str) and 1 <= len(display_name) <= 64:
                entry["displayName"] = display_name
            gossip.append(entry)
            if len(gossip) >= MAX_PEERS:
                break
        return gossip

    async def _periodic_sync(self, generation: int) -> None:
        delay = 2.0
        while generation == self._generation:
            await self._refresh_online_route(generation)
            success = await self._serialized(self._sync_known_peers())
            delay = 15.0 if success else min(60.0, delay * 2)
            await asyncio.sleep(min(60.0, delay + random.uniform(0, delay * 0.2)))

    async def _sync_single_peer(
        self, peer: dict[str, Any], iroh: Any, semaphore: asyncio.Semaphore
    ) -> bool:
        async with semaphore:
            if self._endpoint is None or self._room_id is None:
                return False
            try:
                ticket = iroh.EndpointTicket.from_string(peer["endpointTicket"])
                if str(ticket.endpoint_addr().id()) != peer["endpointId"]:
                    raise IrohProtocolError("Saved peer ticket identity changed.")
                self.status_changed.emit(
                    f"EXCHANGING · {ticket.endpoint_addr().id().fmt_short().upper()}"
                )
                if await self._sync_peer_v3(ticket.endpoint_addr(), peer["endpointId"]):
                    return True
                async with asyncio.timeout(self.REQUEST_TIMEOUT):
                    connection = await self._endpoint.connect(ticket.endpoint_addr(), ALPN)
                if str(connection.remote_id()) != peer["endpointId"]:
                    raise IrohProtocolError("Connected peer identity changed.")
                await self._exchange(connection)
                return True
            except (ImmutableConflict, asyncio.CancelledError):
                raise
            except Exception:  # noqa: BLE001 - per-peer transient failure.
                # Reasoned silence (D30 sampled-capture decision: silent, no
                # sampled capture): peers flap offline, time out, or serve
                # stale tickets; one bad peer must not block the rest or
                # spam Sentry every sync tick. Aggregate outcome surfaces
                # via WAITING FOR PEERS / ready status below.
                return False

    async def _sync_known_peers(self) -> bool:
        if self._endpoint is None or self._room_id is None:
            return False
        try:
            self._required_store().capture_local_iroh_records()
        except ImmutableConflict:
            await self._stop_endpoint()
            self.status_changed.emit("REPAIR REQUIRED")
            self._emit_details()
            return False
        peers = self._required_store().iroh_peers(self._room_id)
        if not peers:
            self.status_changed.emit("WAITING FOR PEERS")
            self._emit_details()
            return True
        import iroh

        semaphore = asyncio.Semaphore(self.MAX_CONCURRENT_PEER_SYNCS)
        tasks = [
            asyncio.create_task(self._sync_single_peer(peer, iroh, semaphore))
            for peer in peers
        ]
        synchronized = False
        try:
            for done in asyncio.as_completed(tasks):
                if await done:
                    synchronized = True
        except ImmutableConflict:
            await self._cancel_peer_tasks(tasks)
            await self._stop_endpoint()
            self.status_changed.emit("REPAIR REQUIRED")
            self._emit_details()
            return False
        except BaseException:
            await self._cancel_peer_tasks(tasks)
            raise
        if synchronized:
            self._emit_ready_status()
        else:
            self.status_changed.emit("WAITING FOR PEERS")
        self._emit_details()
        return synchronized

    @staticmethod
    async def _cancel_peer_tasks(tasks: list[asyncio.Task[bool]]) -> None:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _perform_hello(self, connection: Any) -> list[str] | None:
        request_id = self._request_id()
        response = await self._request(
            connection, self._local_hello(request_id)
        )
        if response["kind"] != "hello" or response["requestId"] != request_id:
            raise IrohProtocolError("Peer did not return matching hello.")
        self._validate_hello(response, str(connection.remote_id()))
        self._save_peer(response, str(connection.remote_id()))
        caps = response.get("capabilities")
        return caps if isinstance(caps, list) else None

    def _inventory_for_peer(
        self,
        room_id: str,
        after: str | None,
        limit: int,
        excluded: frozenset[str],
    ) -> tuple[list[dict[str, str]], str | None]:
        store = self._required_store()
        if excluded:
            try:
                return store.iroh_inventory(
                    room_id, after, limit, exclude_domains=excluded
                )
            except TypeError:
                entries, cursor = store.iroh_inventory(room_id, after, limit)
                return [
                    item for item in entries if item.get("domain") not in excluded
                ], cursor
        return store.iroh_inventory(room_id, after, limit)

    async def _pull_until_converged(self, connection: Any) -> None:
        room_id = self._required_context()[0]
        store = self._required_store()
        while True:
            changed = False
            cursor = None
            while True:
                inventory = await self._request(
                    connection,
                    self._envelope(
                        self._request_id(),
                        "inventory",
                        after=cursor,
                        limit=MAX_INVENTORY,
                    ),
                )
                if inventory["kind"] != "inventoryResult":
                    raise IrohProtocolError("Peer returned wrong inventory response.")
                missing = store.missing_iroh_references(
                    room_id, inventory["entries"]
                )
                for start in range(0, len(missing), MAX_OPERATION_REFS):
                    references = missing[start : start + MAX_OPERATION_REFS]
                    advertised = {
                        (entry["domain"], entry["id"]): entry["digest"]
                        for entry in inventory["entries"]
                        if (entry["domain"], entry["id"])
                        in {(item["domain"], item["id"]) for item in references}
                    }
                    if await self._fetch_records(
                        connection, store, room_id, references, advertised
                    ):
                        changed = True
                        self.projection_changed.emit()
                next_cursor = inventory["next"]
                if next_cursor is not None and (
                    next_cursor == cursor
                    or not inventory["entries"]
                    or next_cursor
                    != inventory["entries"][-1]["domain"]
                    + "\0"
                    + inventory["entries"][-1]["id"]
                ):
                    raise IrohProtocolError("Peer inventory cursor did not advance correctly.")
                cursor = next_cursor
                if cursor is None:
                    break
            if not changed:
                break

    async def _fetch_records(
        self,
        connection: Any,
        store: Store,
        room_id: str,
        references: list[dict[str, str]],
        advertised_digests: dict[tuple[str, str], str],
    ) -> bool:
        result = await self._request(
            connection,
            self._envelope(self._request_id(), "operations", refs=references),
        )
        if result["kind"] != "operationsResult":
            raise IrohProtocolError("Peer returned wrong operations response.")
        returned = {
            (
                record["domain"],
                "genesis"
                if record["domain"] == "genesis"
                else record["operation"]["id"],
            )
            for record in result["records"]
        }
        expected = {(item["domain"], item["id"]) for item in references}
        if len(result["records"]) != len(references) or returned != expected:
            raise IrohProtocolError(
                "Peer returned a partial or unrequested operation set."
            )
        return store.insert_remote_iroh_records(
            room_id, result["records"], advertised_digests
        )

    async def _request(self, connection: Any, message: dict[str, Any]) -> dict[str, Any]:
        secret = self._required_context()[1]
        async with asyncio.timeout(30):
            stream = await connection.open_bi()
            await self._write_message(message, stream.send(), secret)
            response = await self._read_message(
                stream.recv(),
                secret,
                32 * 1024 if message["kind"] == "hello" else MAX_FRAME_BODY,
            )
        if response["requestId"] != message["requestId"]:
            raise IrohProtocolError("Peer response request ID does not match.")
        if response["roomId"] != message["roomId"]:
            raise IrohProtocolError("Peer response names a different room.")
        if response["kind"] == "error":
            if response["code"] == "immutable_conflict":
                raise ImmutableConflict(response["message"])
            raise IrohProtocolError(response["message"])
        return response

    async def _read_message(
        self, stream: Any, secret: bytes, maximum: int = MAX_FRAME_BODY
    ) -> dict[str, Any]:
        async with asyncio.timeout(self.REQUEST_TIMEOUT):
            frame = await stream.read_to_end(maximum + 36)
        return decode_message(decode_frame(frame, secret))

    async def _write_message(
        self, message: dict[str, Any], stream: Any, secret: bytes
    ) -> None:
        async with asyncio.timeout(30):
            await stream.write_all(encode_frame(encode_message(message), secret))
            await stream.finish()

    def _local_hello(self, request_id: str) -> dict[str, Any]:
        return self._envelope(
            request_id,
            "hello",
            deviceId=self.device_id,
            endpointTicket=self._current_endpoint_ticket(),
            platform=self._platform_name(),
            capabilities=list(PEER_CAPABILITIES),
        )

    def _validate_hello(self, hello: dict[str, Any], remote_id: str) -> None:
        import iroh

        room_id = self._required_context()[0]
        if (
            hello["kind"] != "hello"
            or hello["roomId"] != room_id
            or not valid_identifier(hello["deviceId"])
        ):
            raise IrohProtocolError("Peer hello is invalid or names another room.")
        ticket = iroh.EndpointTicket.from_string(hello["endpointTicket"])
        if str(ticket.endpoint_addr().id()) != remote_id:
            raise IrohProtocolError("Peer hello ticket does not match Iroh identity.")

    def _save_peer(self, hello: dict[str, Any], remote_id: str) -> None:
        capabilities = hello.get("capabilities")
        self._required_store().upsert_iroh_peer(
            self._required_context()[0],
            remote_id,
            hello["endpointTicket"],
            hello["deviceId"],
            hello.get("displayName"),
            int(time.time() * 1000),
            capabilities if isinstance(capabilities, list) else None,
        )
        self._emit_details()

    def _envelope(
        self, request_id: str, kind: str, **fields: Any
    ) -> dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "roomId": self._required_context()[0],
            "requestId": request_id,
            "kind": kind,
            **fields,
        }

    def _error(
        self, request: dict[str, Any], code: str, message: str
    ) -> dict[str, Any]:
        encoded = message.encode("utf-8", errors="replace")[:1024]
        safe_message = encoded.decode("utf-8", errors="ignore")
        return self._envelope(
            request["requestId"],
            "error",
            code=code,
            message=safe_message,
            retryable=code == "internal",
        )

    def _request_id(self) -> str:
        return reserve_uuid7(int(time.time() * 1000), 1, None)[0]

    def _emit_details(self) -> None:
        if self._room_id is None or self._store is None:
            self.details_changed.emit({})
            return
        room = self._store.iroh_room(self._room_id) or {}
        room["peers"] = self._store.iroh_peers(self._room_id)
        self.details_changed.emit(room)

    def _required_store(self) -> Store:
        if self._store is None:
            raise IrohProtocolError("Iroh storage worker is not running.")
        return self._store

    def _required_endpoint(self) -> Any:
        if self._endpoint is None:
            raise IrohProtocolError("Iroh endpoint is not running.")
        return self._endpoint

    def _required_context(self) -> tuple[str, bytes, str]:
        if self._room_id is None or self._room_secret is None or self._endpoint_ticket is None:
            raise IrohProtocolError("Iroh room endpoint is not ready.")
        return self._room_id, self._room_secret, self._endpoint_ticket

    def _current_endpoint_ticket(self) -> str:
        import iroh

        endpoint = self._required_endpoint()
        ticket = str(iroh.EndpointTicket.from_addr(endpoint.addr()))
        self._endpoint_ticket = ticket
        return ticket

    async def _refresh_online_route(self, generation: int) -> None:
        if self._endpoint is None:
            return
        if self._relay_ready:
            if _endpoint_has_relay(self._endpoint) is not False:
                return
            self._relay_ready = False
        try:
            async with asyncio.timeout(2):
                await self._endpoint.online()
        except TimeoutError:
            return
        if generation != self._generation or self._endpoint is None:
            return
        if _endpoint_has_relay(self._endpoint) is False:
            return
        self._relay_ready = True
        self._current_endpoint_ticket()
        self._emit_ready_status()
        active_room = (
            self._store is not None
            and self._room_id is not None
            and self._store.active_iroh_room_id == self._room_id
        )
        if self._invite_requested or active_room:
            await self._emit_invite()

    def _emit_ready_status(self) -> None:
        if self._endpoint is None:
            return
        route = "READY FOR PEERS" if self._relay_ready else "DIRECT ROUTE · RELAY WAITING"
        self.status_changed.emit(
            f"{route} · {self._endpoint.id().fmt_short().upper()}"
        )

    @staticmethod
    def _ticket_endpoint_id(ticket: str) -> str | None:
        try:
            import iroh

            return str(iroh.EndpointTicket.from_string(ticket).endpoint_addr().id())
        except Exception:
            return None

    async def _pull_peers(self, connection: Any) -> None:
        response = await self._request(
            connection, self._envelope(self._request_id(), "peers")
        )
        if response["kind"] != "peersResult":
            raise IrohProtocolError("Peer returned wrong peers response.")
        self._merge_gossip_peers(response["peers"])

    def _merge_gossip_peers(self, peers: list[dict[str, Any]]) -> bool:
        room_id = self._required_context()[0]
        store = self._required_store()
        self_id = str(self._required_endpoint().id())
        existing = {peer["endpointId"]: peer for peer in store.iroh_peers(room_id)}
        changed = False
        for entry in peers[:MAX_PEERS]:
            endpoint_id = entry["endpointId"]
            ticket = entry["endpointTicket"]
            if endpoint_id == self_id or self._ticket_endpoint_id(ticket) != endpoint_id:
                continue
            saved = existing.get(endpoint_id)
            if saved is not None:
                if saved.get("lastSeenAtMs") is not None or saved["endpointTicket"] == ticket:
                    continue
                last_seen = None
                capabilities = saved.get("capabilities")
            else:
                if len(existing) >= MAX_PEERS:
                    continue
                last_seen = None
                capabilities = None
            try:
                store.upsert_iroh_peer(
                    room_id,
                    endpoint_id,
                    ticket,
                    entry["deviceId"],
                    entry.get("displayName"),
                    last_seen,
                    capabilities,
                )
            except ValueError:
                continue
            existing[endpoint_id] = {
                "endpointId": endpoint_id,
                "endpointTicket": ticket,
                "lastSeenAtMs": last_seen,
                "capabilities": capabilities,
            }
            changed = True
        if changed:
            self._emit_details()
        return changed

    async def _exchange(self, connection: Any) -> None:
        try:
            peer_capabilities = await self._perform_hello(connection)
            await self._exchange_after_hello(
                connection, self._generation, peer_capabilities
            )
        finally:
            connection.close(0, b"sync complete")

    async def _exchange_after_hello(
        self,
        connection: Any,
        generation: int,
        peer_capabilities: list[str] | None = None,
    ) -> None:
        serving = asyncio.create_task(
            self._serve_requests(connection, generation, peer_capabilities)
        )
        try:
            await self._pull_until_converged(connection)
            if (
                isinstance(peer_capabilities, list)
                and "peer-gossip-v1" in peer_capabilities
            ):
                try:
                    await self._pull_peers(connection)
                except (ImmutableConflict, asyncio.CancelledError):
                    raise
                except Exception:  # noqa: BLE001 - peer gossip is best-effort after record sync.
                    pass
            await serving
        finally:
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)

    async def _serialized(self, coroutine: Coroutine[Any, Any, Any]) -> Any:
        lock = self._session_lock
        if lock is None:
            coroutine.close()
            raise IrohProtocolError("Iroh event loop is not ready.")
        started = False
        try:
            async with lock:
                started = True
                return await coroutine
        finally:
            if not started:
                coroutine.close()


__all__ = [
    "EndpointKeyStore",
    "IrohService",
    "RoomInvite",
    "parse_invite",
]
