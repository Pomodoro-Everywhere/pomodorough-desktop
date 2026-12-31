"""Regression tests for QA v0.65.0 sync & UI fixes (S3, S4, S5, S6, U3, U6, U9)."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QWheelEvent
from PySide6.QtWidgets import QApplication

from pomodorough import app as app_module
from pomodorough.core import task_from_title
from pomodorough.iroh_network import EndpointKeyStore, IrohService
from pomodorough.iroh_protocol import (
    MAX_PEERS,
    PEER_CAPABILITIES,
    PROTOCOL_VERSION,
    ImmutableConflict,
    IrohProtocolError,
    decode_message,
    encode_message,
    room_id_for_secret,
)
from pomodorough.localization import Strings
from pomodorough.network_screen import NetworkScreen
from pomodorough.railway_palette import signal_accent
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store, utc_timestamp
from pomodorough.timer_state import build_timer_render_state
from pomodorough.today_screen import TodayScreen
from pomodorough.ui_views import MainWindowViewMixin
from test_immutable_reconcile_v2 import MemorySecretStore
from test_real_breaks import _window


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _wheel_up(widget: object) -> QWheelEvent:
    event = QWheelEvent(
        QPointF(5.0, 5.0),
        QPointF(5.0, 5.0),
        QPoint(0, 0),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(widget, event)  # type: ignore[arg-type]
    return event


def _sync_records_between(source: Store, target: Store, room_id: str) -> None:
    entries, _ = source.iroh_inventory(room_id, None, 1024)
    missing = target.missing_iroh_references(room_id, entries)
    if not missing:
        return
    records = source.iroh_operations(room_id, missing)
    missing_keys = {(m["domain"], m["id"]) for m in missing}
    digests = {
        (e["domain"], e["id"]): e["digest"]
        for e in entries
        if (e["domain"], e["id"]) in missing_keys
    }
    target.insert_remote_iroh_records(room_id, records, digests)


class S3PeerGossipAndConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.secret = bytes(range(32))
        self.room_id = room_id_for_secret(self.secret)
        self.store = Store(
            Path(self.tmp.name) / "state.sqlite3",
            shared_core=SharedCore(),
            iroh_secret_store=MemorySecretStore(),
        )
        self.store.create_iroh_room(self.secret, "Studio")
        self.service = IrohService(
            Path(self.tmp.name) / "state.sqlite3",
            "device-local-001",
            key_store=EndpointKeyStore(MemorySecretStore()),
        )
        self.service._store = self.store
        self.service._room_id = self.room_id
        self.service._room_secret = self.secret
        self.service._endpoint_ticket = "ticket-self"

    def tearDown(self) -> None:
        self.service._store = None
        self.service.shutdown()
        self.store.close()
        self.tmp.cleanup()

    def test_s3_peers_protocol_roundtrip_and_validation(self) -> None:
        self.assertIn("peer-gossip-v1", PEER_CAPABILITIES)
        req_id = "01950000-0000-7000-8000-000000000011"
        req = {
            "protocolVersion": PROTOCOL_VERSION,
            "roomId": self.room_id,
            "requestId": req_id,
            "kind": "peers",
        }
        self.assertEqual(decode_message(encode_message(req)), req)
        res = {
            "protocolVersion": PROTOCOL_VERSION,
            "roomId": self.room_id,
            "requestId": req_id,
            "kind": "peersResult",
            "peers": [
                {
                    "endpointId": "ep-peer-1",
                    "endpointTicket": "ticket-peer-1",
                    "deviceId": "device-peer-001",
                    "displayName": "Workstation",
                },
                {
                    "endpointId": "ep-peer-2",
                    "endpointTicket": "ticket-peer-2",
                    "deviceId": "device-peer-002",
                    "displayName": None,
                },
            ],
        }
        self.assertEqual(decode_message(encode_message(res)), res)
        with self.assertRaises(IrohProtocolError):
            encode_message({**req, "extra": 1})
        with self.assertRaises(IrohProtocolError):
            encode_message({**res, "peers": [res["peers"][0], res["peers"][0]]})
        with self.assertRaises(IrohProtocolError):
            encode_message(
                {
                    **res,
                    "peers": [
                        {
                            "endpointId": f"ep-{i}",
                            "endpointTicket": f"t-{i}",
                            "deviceId": f"device-peer-{i:04d}",
                        }
                        for i in range(MAX_PEERS + 1)
                    ],
                }
            )

    def test_s3_dispatch_peers_request_filters_invalid_and_excludes_requester(self) -> None:
        self.store.upsert_iroh_peer(
            self.room_id, "ep-requester", "t-req", "device-req-0001", "Req", 1000
        )
        self.store.upsert_iroh_peer(
            self.room_id, "ep-friend", "t-friend", "device-friend-01", "Friend", 2000
        )
        self.store.upsert_iroh_peer(
            self.room_id, "ep-pending", "t-pending", None, None, None
        )
        req = {
            "protocolVersion": PROTOCOL_VERSION,
            "roomId": self.room_id,
            "requestId": "01950000-0000-7000-8000-000000000012",
            "kind": "peers",
        }
        response = self.service._dispatch_request(
            self.room_id, req, ["peer-gossip-v1"], remote_id="ep-requester"
        )
        self.assertEqual(response["kind"], "peersResult")
        self.assertEqual(
            response["peers"],
            [
                {
                    "endpointId": "ep-friend",
                    "endpointTicket": "t-friend",
                    "deviceId": "device-friend-01",
                    "displayName": "Friend",
                }
            ],
        )

    async def test_s3_gossip_is_capability_gated_and_preserves_existing_peers(self) -> None:
        self.service._serve_requests = AsyncMock()
        self.service._pull_until_converged = AsyncMock()
        self.service._pull_peers = AsyncMock()
        await self.service._exchange_after_hello(
            Mock(), self.service._generation, ["retarget-v1", "task-plans-v1"]
        )
        self.service._pull_peers.assert_not_awaited()
        await self.service._exchange_after_hello(
            Mock(), self.service._generation, list(PEER_CAPABILITIES)
        )
        self.service._pull_peers.assert_awaited_once()

        self.store.upsert_iroh_peer(
            self.room_id,
            "ep-existing",
            "ticket-existing-v1",
            "device-existing-1",
            "Existing",
            55_000,
            ["retarget-v1"],
        )
        self.service._endpoint = SimpleNamespace(id=Mock(return_value="ep-self"))
        ticket_map = {
            "ticket-self": "ep-self",
            "ticket-bad": "ep-wrong",
            "ticket-existing-v1": "ep-existing",
            "ticket-new": "ep-new",
        }
        with patch.object(
            IrohService, "_ticket_endpoint_id", side_effect=lambda t: ticket_map.get(t)
        ):
            changed = self.service._merge_gossip_peers(
                [
                    {"endpointId": "ep-self", "endpointTicket": "ticket-self", "deviceId": "device-self-0001"},
                    {"endpointId": "ep-spoof", "endpointTicket": "ticket-bad", "deviceId": "device-spoof-001"},
                    {"endpointId": "ep-existing", "endpointTicket": "ticket-existing-v1", "deviceId": "device-existing-1"},
                    {"endpointId": "ep-new", "endpointTicket": "ticket-new", "deviceId": "device-new-00001", "displayName": "Peer B"},
                ]
            )
        self.assertTrue(changed)
        peers = {p["endpointId"]: p for p in self.store.iroh_peers(self.room_id)}
        self.assertEqual(set(peers), {"ep-existing", "ep-new"})
        self.assertEqual(peers["ep-existing"]["lastSeenAtMs"], 55_000)
        self.assertEqual(peers["ep-existing"]["capabilities"], ["retarget-v1"])
        self.assertIsNone(peers["ep-new"]["lastSeenAtMs"])

        # Directly-contacted peer keeps its fresher hello ticket; never-contacted peer updates.
        ticket_map["ticket-existing-stale"] = "ep-existing"
        ticket_map["ticket-new-v2"] = "ep-new"
        with patch.object(
            IrohService, "_ticket_endpoint_id", side_effect=lambda t: ticket_map.get(t)
        ):
            updated = self.service._merge_gossip_peers(
                [
                    {"endpointId": "ep-existing", "endpointTicket": "ticket-existing-stale", "deviceId": "device-existing-1"},
                    {"endpointId": "ep-new", "endpointTicket": "ticket-new-v2", "deviceId": "device-new-00001"},
                ]
            )
        self.assertTrue(updated)
        refreshed = {p["endpointId"]: p for p in self.store.iroh_peers(self.room_id)}
        self.assertEqual(refreshed["ep-existing"]["endpointTicket"], "ticket-existing-v1")
        self.assertEqual(refreshed["ep-existing"]["lastSeenAtMs"], 55_000)
        self.assertEqual(refreshed["ep-existing"]["capabilities"], ["retarget-v1"])
        self.assertEqual(refreshed["ep-new"]["endpointTicket"], "ticket-new-v2")

        # At MAX_PEERS capacity, an unknown entry is skipped (continue) so later saved peers update.
        for i in range(MAX_PEERS - len(refreshed)):
            self.store.upsert_iroh_peer(
                self.room_id, f"ep-fill-{i}", f"ticket-fill-{i}", f"device-fill-{i:04d}", None, None
            )
        ticket_map["ticket-extra-unknown"] = "ep-unknown-over-cap"
        ticket_map["ticket-new-v3"] = "ep-new"
        with patch.object(
            IrohService, "_ticket_endpoint_id", side_effect=lambda t: ticket_map.get(t)
        ):
            updated_at_cap = self.service._merge_gossip_peers(
                [
                    {"endpointId": "ep-unknown-over-cap", "endpointTicket": "ticket-extra-unknown", "deviceId": "device-unk-00001"},
                    {"endpointId": "ep-new", "endpointTicket": "ticket-new-v3", "deviceId": "device-new-00001"},
                ]
            )
        self.assertTrue(updated_at_cap)
        after_cap = {p["endpointId"]: p for p in self.store.iroh_peers(self.room_id)}
        self.assertNotIn("ep-unknown-over-cap", after_cap)
        self.assertEqual(after_cap["ep-new"]["endpointTicket"], "ticket-new-v3")

    async def test_s3_sync_known_peers_runs_concurrently(self) -> None:
        self.store.upsert_iroh_peer(self.room_id, "ep-slow", "t-slow", "device-slow-0001", None, 2000)
        self.store.upsert_iroh_peer(self.room_id, "ep-fast", "t-fast", "device-fast-0001", None, 1000)
        fast_done = asyncio.Event()

        class _FakeId:
            def __init__(self, value: str) -> None:
                self._value = value

            def __str__(self) -> str:
                return self._value

            def fmt_short(self) -> str:
                return self._value

        def make_ticket(raw: str) -> Any:
            ep = "ep-slow" if raw == "t-slow" else "ep-fast"
            addr = SimpleNamespace(ep=ep, id=lambda: _FakeId(ep))
            return SimpleNamespace(endpoint_addr=lambda: addr)

        async def connect(addr: Any, _alpn: bytes) -> Any:
            if addr.ep == "ep-slow":
                await fast_done.wait()
                raise TimeoutError("offline peer")
            return SimpleNamespace(remote_id=lambda: "ep-fast", open_bi=AsyncMock(), close=Mock())

        async def exchange(*_args: Any, **_kwargs: Any) -> None:
            fast_done.set()

        self.service._endpoint = SimpleNamespace(
            connect=connect,
            id=lambda: SimpleNamespace(fmt_short=lambda: "self"),
        )
        self.service.set_v3_session(SimpleNamespace(membership={}))
        fake_iroh = SimpleNamespace(
            EndpointTicket=SimpleNamespace(from_string=make_ticket)
        )
        with (
            patch.dict(sys.modules, {"iroh": fake_iroh}),
            patch("pomodorough.iroh_network.exchange_v3_initiator", exchange),
        ):
            ok = await asyncio.wait_for(self.service._sync_known_peers(), timeout=2.0)
        self.assertTrue(ok)
        self.assertTrue(fast_done.is_set())


class S4RemoteIrohPhaseAdvanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.secret = bytes(range(32))
        self.room_id = room_id_for_secret(self.secret)
        self.linux = Store(
            Path(self.tmp.name) / "linux.sqlite3",
            shared_core=SharedCore(),
            iroh_secret_store=MemorySecretStore(),
        )
        self.windows = Store(
            Path(self.tmp.name) / "windows.sqlite3",
            shared_core=SharedCore(),
            iroh_secret_store=MemorySecretStore(),
        )
        t0 = int(time.time() * 1000) - 60_000
        self.base_ms = t0 + 1_000
        self.linux.create_iroh_room(self.secret, "Shared", now_ms=t0)
        self.windows.prepare_iroh_join(
            self.room_id, self.secret, "Shared", "ep-linux", "ticket-linux", now_ms=t0
        )
        _sync_records_between(self.linux, self.windows, self.room_id)
        self.windows.activate_joined_iroh_room(self.room_id)

    def tearDown(self) -> None:
        self.linux.close()
        self.windows.close()
        self.tmp.cleanup()

    def _finish_phase_on_linux(self, phase: str, start_ms: int) -> None:
        durations = self.linux.load()["settings"]["durationsMs"]
        self.linux.set_selected_phase(phase)
        with patch("time.time", return_value=start_ms / 1000):
            self.linux.queue_command("start", None, phase, durations, now_ms=start_ms)
            state = self.linux.load(projection=True)
            timer = self.linux.projected_state(
                now_ms=start_ms + 1_000, state=state
            ).canonical_timer
            self.linux.queue_command(
                "finish", timer, phase, durations, now_ms=start_ms + 1_000
            )

    def test_s4_remote_focus_and_break_finish_advances_selected_phase(self) -> None:
        base = self.base_ms
        for cycle in range(1, 4):
            self._finish_phase_on_linux("focus", base + cycle * 5_000)
            _sync_records_between(self.linux, self.windows, self.room_id)
            self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "short_break")
            self._finish_phase_on_linux("short_break", base + cycle * 5_000 + 2_000)
            _sync_records_between(self.linux, self.windows, self.room_id)
            self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "focus")

        self._finish_phase_on_linux("focus", base + 25_000)
        _sync_records_between(self.linux, self.windows, self.room_id)
        self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "long_break")

        self._finish_phase_on_linux("long_break", base + 30_000)
        _sync_records_between(self.linux, self.windows, self.room_id)
        self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "focus")

    def test_s4_remote_finish_preserves_manual_phase_selection(self) -> None:
        self.windows.set_selected_phase("long_break")
        self._finish_phase_on_linux("focus", self.base_ms + 5_000)
        _sync_records_between(self.linux, self.windows, self.room_id)
        self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "long_break")

    def test_s4_batched_long_break_and_fifth_focus_advances_to_short_break(self) -> None:
        base = self.base_ms
        for cycle in range(1, 4):
            self._finish_phase_on_linux("focus", base + cycle * 5_000)
            self._finish_phase_on_linux("short_break", base + cycle * 5_000 + 2_000)
        self._finish_phase_on_linux("focus", base + 25_000)
        _sync_records_between(self.linux, self.windows, self.room_id)
        self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "long_break")

        # Batched sync delivers long_break completion + 5th focus completion together.
        self._finish_phase_on_linux("long_break", base + 30_000)
        self._finish_phase_on_linux("focus", base + 35_000)
        _sync_records_between(self.linux, self.windows, self.room_id)
        self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "short_break")

    def test_s4_out_of_order_focus_delivery_upgrades_short_break_to_long_break(self) -> None:
        base = self.base_ms
        # First peer delivers only the 4th (newest) focus session -> short_break.
        self._finish_phase_on_linux("focus", base + 25_000)
        _sync_records_between(self.linux, self.windows, self.room_id)
        self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "short_break")

        # Second peer delivers earlier 3 focus sessions from the same day -> upgrades to long_break.
        for idx, offset in enumerate((5_000, 10_000, 15_000), start=1):
            self._finish_phase_on_linux("focus", base + offset + idx)
        _sync_records_between(self.linux, self.windows, self.room_id)
        self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "long_break")

    def test_s4_local_fourth_focus_in_iroh_allows_batched_remote_advance(self) -> None:
        base = self.base_ms
        durations = self.windows.load()["settings"]["durationsMs"]
        for cycle in range(1, 4):
            self._finish_phase_on_linux("focus", base + cycle * 5_000)
            self._finish_phase_on_linux("short_break", base + cycle * 5_000 + 2_000)
        _sync_records_between(self.linux, self.windows, self.room_id)
        # Complete 4th focus locally on Windows -> sets long_break + automaticPhaseAdvance.
        with patch("time.time", return_value=(base + 25_000) / 1000):
            self.windows.queue_command("start", None, "focus", durations, now_ms=base + 25_000)
            state = self.windows.load(projection=True)
            timer = self.windows.projected_state(
                now_ms=base + 26_000, state=state
            ).canonical_timer
            self.windows.queue_command("finish", timer, "focus", durations, now_ms=base + 26_000)
        self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "long_break")
        _sync_records_between(self.windows, self.linux, self.room_id)

        # Remote peer finishes long_break + 5th focus in one batch -> Windows advances to short_break.
        self._finish_phase_on_linux("long_break", base + 30_000)
        self._finish_phase_on_linux("focus", base + 35_000)
        _sync_records_between(self.linux, self.windows, self.room_id)
        self.assertEqual(self.windows.load()["settings"]["selectedPhase"], "short_break")

    def test_s3_peers_timeout_does_not_abort_record_exchange(self) -> None:
        service = IrohService(
            Path(self.tmp.name) / "linux.sqlite3",
            "device-12345678",
            key_store=EndpointKeyStore(MemorySecretStore()),
        )
        pulled: list[str] = []

        async def fake_serve(*_args: Any, **_kwargs: Any) -> None:
            await asyncio.sleep(0)

        async def fake_pull(_connection: Any) -> None:
            pulled.append("records")

        async def failing_peers(_connection: Any) -> bool:
            raise TimeoutError("peers rpc timed out")

        service._serve_requests = fake_serve  # type: ignore[method-assign]
        service._pull_until_converged = fake_pull  # type: ignore[method-assign]
        service._pull_peers = failing_peers  # type: ignore[method-assign]
        asyncio.run(
            service._exchange_after_hello(
                SimpleNamespace(), 1, ["retarget-v1", "task-plans-v1", "peer-gossip-v1"]
            )
        )
        self.assertEqual(pulled, ["records"])

    def test_s3_immutable_conflict_cancels_stalled_sibling_immediately(self) -> None:
        service = IrohService(
            Path(self.tmp.name) / "linux.sqlite3",
            "device-12345678",
            key_store=EndpointKeyStore(MemorySecretStore()),
        )
        service._store = self.linux
        service._room_id = self.room_id
        service._room_secret = self.secret
        service._endpoint = SimpleNamespace(is_closed=lambda: False)
        self.linux.upsert_iroh_peer(self.room_id, "ep-conflict", "t1", "device-11111111", "C", 1)
        self.linux.upsert_iroh_peer(self.room_id, "ep-stalled", "t2", "device-22222222", "S", 1)

        sibling_cancelled = False
        statuses: list[str] = []
        service.status_changed.connect(statuses.append)

        async def fake_stop() -> None:
            service._endpoint = None

        async def fake_sync_single(peer: dict[str, Any], _iroh: Any, _sem: Any) -> bool:
            nonlocal sibling_cancelled
            if peer["endpointId"] == "ep-conflict":
                await asyncio.sleep(0.01)
                raise ImmutableConflict("conflict")
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                sibling_cancelled = True
                raise
            return True

        service._stop_endpoint = fake_stop  # type: ignore[method-assign]
        service._sync_single_peer = fake_sync_single  # type: ignore[method-assign]
        with patch.dict("sys.modules", {"iroh": SimpleNamespace()}):
            result = asyncio.run(service._sync_known_peers())
        self.assertFalse(result)
        self.assertTrue(sibling_cancelled)
        self.assertIn("REPAIR REQUIRED", statuses)


class S5S6U3U6U9UiTests(unittest.TestCase):
    def test_s5_idle_focus_dial_renders_synced_selected_task(self) -> None:
        _app()
        with tempfile.TemporaryDirectory() as tmp, _window(Path(tmp)) as window:
            task = task_from_title("Write quarterly r")
            window.store.queue_task_operation("upsert", task)
            window.store.set_selected_task_id(task["id"])
            window._load_state()
            window._render()
            self.assertEqual(window.clock.task_text, "Write quarterly r")

            window._select_phase("short_break")
            self.assertEqual(window.clock.task_text, "")

            window._select_phase("focus")
            self.assertEqual(window.clock.task_text, "Write quarterly r")

            window.store.queue_task_operation("delete", task)
            window._load_state()
            window._render()
            self.assertEqual(window.clock.task_text, "")

    def test_s6a_iroh_status_not_local_and_embedded_header_deduplicated(self) -> None:
        _app()
        with tempfile.TemporaryDirectory() as tmp, _window(Path(tmp)) as window:
            window.store.create_iroh_room(bytes(range(32)), "QA Room")
            window.replication_mode = "iroh"
            window._iroh_status = "READY FOR PEERS · ABCD"
            window._last_synced_ms = int(time.time() * 1000)
            window._load_state()
            window._render()
            self.assertNotIn("Saved on this device", window.network_screen.save_status.text())
            self.assertEqual(
                window.network_screen.save_status.text(),
                window.settings_screen.sync_health_label.text(),
            )
            self.assertIn("All changes synced", window.settings_screen.sync_health_label.text())
            self.assertTrue(window.network_screen._header_title.isHidden())
            self.assertTrue(window.network_screen.save_status.isHidden())

    def test_s6b_complete_join_and_start_room_emit_invite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret = bytes(range(32))
            room_id = room_id_for_secret(secret)
            store = Store(
                Path(tmp) / "state.sqlite3",
                shared_core=SharedCore(),
                iroh_secret_store=MemorySecretStore(),
            )
            try:
                store.create_iroh_room(secret, "Studio")
                copy = {
                    "type": "event_log_delta", "roomId": room_id, "keyEpoch": 1, "events": [],
                }
                service = IrohService(
                    Path(tmp) / "state.sqlite3",
                    "device-12345678",
                    key_store=EndpointKeyStore(MemorySecretStore()),
                )
                service._store = store
                service._room_id = room_id
                service._room_secret = secret
                service._endpoint_ticket = "endpoint-ticket-1"
                service._endpoint = SimpleNamespace(
                    addr=lambda: "addr-1", is_closed=lambda: False
                )
                invites: list[str] = []
                service.invite_ready.connect(invites.append)
                fake_iroh = SimpleNamespace(
                    EndpointTicket=SimpleNamespace(
                        from_addr=lambda _addr: "endpoint-ticket-live",
                        from_string=lambda _s: SimpleNamespace(
                            endpoint_addr=lambda: SimpleNamespace(id=lambda: "ep-live")
                        ),
                    )
                )
                with patch.dict(sys.modules, {"iroh": fake_iroh}):
                    asyncio.run(service._start_room(room_id, emit_invite=False))
                    service._complete_join(
                        room_id, 0, None,
                        (store.replication_mode, store.active_iroh_room_id), copy,
                    )
                self.assertEqual(len(invites), 2)
                self.assertTrue(all(inv.startswith("pomodorough3.") for inv in invites))
            finally:
                store.close()

    def test_s6c_no_room_hides_active_room_management_controls(self) -> None:
        _app()
        screen = NetworkScreen(Strings("en"), "iroh")
        screen.render(
            replication_mode="iroh",
            iroh_status="NOT CONNECTED",
            iroh_details={},
            invite="",
            room=None,
            available=True,
            unavailable_reason="",
            cloud_authenticated=False,
            cloud_deleting_account=False,
        )
        for widget in (
            screen.invite_output,
            screen.copy_invite_button,
            screen.refresh_invite_button,
            screen.sync_iroh_button,
            screen.leave_room_button,
        ):
            self.assertTrue(widget.isHidden())

        screen.render(
            replication_mode="iroh",
            iroh_status="JOINING ROOM",
            iroh_details={"joinPending": True},
            invite="",
            room=None,
            available=True,
            unavailable_reason="",
            cloud_authenticated=False,
            cloud_deleting_account=False,
        )
        self.assertTrue(screen.invite_output.isHidden())
        self.assertFalse(screen.leave_room_button.isHidden())

        screen.render(
            replication_mode="iroh",
            iroh_status="READY FOR PEERS",
            iroh_details={"peerCount": 1, "operationCount": 2},
            invite="pomodorough1.example",
            room={"roomId": "room-12345678", "roomName": "Studio", "peerCount": 1},
            available=True,
            unavailable_reason="",
            cloud_authenticated=False,
            cloud_deleting_account=False,
        )
        for widget in (
            screen.invite_output,
            screen.copy_invite_button,
            screen.refresh_invite_button,
            screen.sync_iroh_button,
            screen.leave_room_button,
        ):
            self.assertFalse(widget.isHidden())

    def test_u3_wheel_scroll_does_not_mutate_unfocused_spinbox_or_combobox(self) -> None:
        app = _app()
        with tempfile.TemporaryDirectory() as tmp, _window(Path(tmp)) as window:
            window.show()
            window._display_screen(2)
            app.processEvents()
            spin = window.settings_screen.duration_spins["long_break"]
            role_combo = window.settings_screen.role_choice
            route_combo = window.network_screen.replication_mode_combo
            for widget in (spin, role_combo, route_combo):
                widget.clearFocus()
            before_spin = spin.value()
            before_role = role_combo.currentIndex()
            before_route = route_combo.currentIndex()
            self.assertFalse(_wheel_up(spin).isAccepted())
            self.assertFalse(_wheel_up(role_combo).isAccepted())
            self.assertFalse(_wheel_up(route_combo).isAccepted())
            self.assertEqual(spin.value(), before_spin)
            self.assertEqual(role_combo.currentIndex(), before_role)
            self.assertEqual(route_combo.currentIndex(), before_route)

            spin.setFocus()
            app.processEvents()
            _wheel_up(spin)
            self.assertEqual(spin.value(), before_spin + 1)

    def test_u6_idle_next_phase_after_completion_omits_completed_badge(self) -> None:
        _app()
        screen = TodayScreen(Strings("en"))
        completed_focus = {
            "id": "timer-focus-done",
            "phase": "focus",
            "status": "completed",
            "plannedDurationMs": 25 * 60_000,
            "elapsedAtAnchorMs": 25 * 60_000,
            "anchorAt": utc_timestamp(1_790_000_000_000),
            "lastIntent": {"type": "finish", "commandId": "cmd-1", "occurredAt": utc_timestamp(1_790_000_000_000)},
        }
        durations = {"focus": 25 * 60_000, "short_break": 4 * 60_000, "long_break": 15 * 60_000}
        next_break = build_timer_render_state(
            completed_focus, selected_phase="short_break",
            settings={"durationsMs": durations}, now_ms=1_790_000_000_000,
        )
        screen.render_clock(next_break, [])
        self.assertEqual(screen.clock.time_text, "04:00")
        self.assertEqual(screen.clock._dial_labels(), ("SHORT BREAK", ""))
        self.assertIn("completed", screen.clock.accessibleDescription().lower())

        same_phase = build_timer_render_state(
            completed_focus, selected_phase="focus",
            settings={"durationsMs": durations}, now_ms=1_790_000_000_000,
        )
        screen.render_clock(same_phase, [])
        self.assertEqual(screen.clock._dial_labels(), ("FOCUS", "COMPLETED"))

    def test_u9_clock_role_focus_ring_button_outline_and_lock_directory(self) -> None:
        app = _app()
        sheet = MainWindowViewMixin._stylesheet()
        button_rule = next(line for line in sheet.splitlines() if line.startswith("QPushButton {"))
        self.assertIn("outline: none;", button_rule)
        self.assertIn("QPushButton:focus { border: 3px solid", sheet)

        with tempfile.TemporaryDirectory() as tmp:
            fake_db = Path(tmp) / "custom-data" / "pomodorough.sqlite3"
            with patch.object(app_module, "default_data_path", return_value=fake_db):
                lock = app_module._instance_lock()
            self.assertEqual(Path(lock.fileName()), fake_db.parent / "pomodorough.lock")

            with _window(Path(tmp)) as window:
                window.show()
                window._apply_device_role("dial")
                app.processEvents()
                self.assertEqual(window.clock.focusPolicy(), Qt.FocusPolicy.NoFocus)
                self.assertFalse(window.clock.hasFocus())

                window._apply_device_role("full")
                app.processEvents()
                self.assertEqual(window.clock.focusPolicy(), Qt.FocusPolicy.StrongFocus)
                window.clock.setFocus(Qt.FocusReason.TabFocusReason)
                app.processEvents()
                image = QImage(window.clock.size(), QImage.Format.Format_ARGB32)
                image.fill(Qt.GlobalColor.transparent)
                painter = QPainter(image)
                window.clock.render(painter, QPoint())
                painter.end()
                accent = QColor(signal_accent(window.clock.palette())).rgb()
                # Corners outside the circular disc must not have a red square outline.
                self.assertNotEqual(image.pixel(2, 2), accent)
                self.assertNotEqual(image.pixel(image.width() - 3, 2), accent)


if __name__ == "__main__":
    unittest.main()
