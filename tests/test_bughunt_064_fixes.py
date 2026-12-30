"""Regression tests for all Desktop 0.64.0 bughunt fixes (sync + UI)."""

from __future__ import annotations

import asyncio
import dataclasses
import time
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QMouseEvent, QPainter
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

from pomodorough.core import task_from_title
from pomodorough.iroh_network import IrohService
from pomodorough.iroh_protocol import (
    DOMAINS,
    PEER_CAPABILITIES,
    decode_message,
    encode_message,
    record_digest,
    validate_record,
)
from pomodorough.localization import Strings
from pomodorough.network import _annotate_sync_capabilities
from pomodorough.network_session import TimedDocument
from pomodorough.railway_palette import TICKET
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store, utc_timestamp
from pomodorough.storage_canonical_acknowledgements import (
    SUPERSEDED_FINISH_NOTICE_KEY,
)
from pomodorough.sync_attention import SyncAttention
from pomodorough.ui import MainWindow
from test_immutable_reconcile_v2 import MemorySecretStore
from test_real_breaks import _window
from test_ui import FakeCloud


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


class _FakeHeaders(dict):
    pass


class IrohInteropAndTaskPlansTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(
            Path(self.tmp.name) / "state.sqlite3",
            shared_core=SharedCore(),
            iroh_secret_store=MemorySecretStore(),
        )

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_hello_capabilities_accepts_unknown_and_both_retarget_names(self) -> None:
        self.assertEqual(
            PEER_CAPABILITIES, ("retarget-v1", "task-plans-v1", "peer-gossip-v1")
        )
        self.assertIn("taskPlan", DOMAINS)
        room_id = self.store.create_iroh_room(bytes(range(32)))
        hello = {
            "protocolVersion": 2,
            "roomId": room_id,
            "requestId": "01950000-0000-7000-8000-000000000001",
            "kind": "hello",
            "deviceId": "peer-device-1",
            "endpointTicket": "ticket-1",
            "platform": "android",
            "capabilities": ["timer-retarget-v1", "future-cap-v99"],
        }
        decoded = decode_message(encode_message(hello))
        self.assertEqual(decoded["capabilities"], ["timer-retarget-v1", "future-cap-v99"])
        self.store.upsert_iroh_peer(
            room_id,
            "peer-android",
            "ticket-1",
            "peer-device-1",
            None,
            capabilities=["timer-retarget-v1"],
        )
        self.assertTrue(self.store.iroh_peers_support(room_id, "retarget-v1"))
        self.assertTrue(self.store.iroh_peers_support(room_id, "timer-retarget-v1"))

    def test_iroh_task_plan_capture_projection_and_wire_compat_gate(self) -> None:
        room_id = self.store.create_iroh_room(bytes(range(32)))
        task = task_from_title("Plan in Iroh")
        now_ms = int(time.time() * 1000)
        self.store.queue_task_operation("upsert", task, now_ms=now_ms)
        self.store.apply_day_plan_action(
            {"type": "plan", "taskId": task["id"], "position": "last", "anchorTaskId": None},
            today="2026-12-26",
            now_ms=now_ms + 10,
        )
        entries, _ = self.store.iroh_inventory(room_id, None, 256)
        plan_entries = [e for e in entries if e["domain"] == "taskPlan"]
        self.assertEqual(len(plan_entries), 1)
        filtered, _ = self.store.iroh_inventory(
            room_id, None, 256, exclude_domains=frozenset({"taskPlan"})
        )
        self.assertEqual([e for e in filtered if e["domain"] == "taskPlan"], [])
        records = self.store.iroh_operations(
            room_id, [{"domain": "taskPlan", "id": plan_entries[0]["id"]}]
        )
        validate_record(records[0])
        # Apply the same taskPlan record onto a second peer store.
        peer_store = Store(
            Path(self.tmp.name) / "peer.sqlite3",
            shared_core=SharedCore(),
            iroh_secret_store=MemorySecretStore(),
        )
        try:
            peer_store.prepare_iroh_join(
                room_id, bytes(range(32)), None, "origin-ep", "ticket-origin"
            )
            all_refs = [{"domain": e["domain"], "id": e["id"]} for e in entries]
            all_records = self.store.iroh_operations(room_id, all_refs)
            digests = {(e["domain"], e["id"]): e["digest"] for e in entries}
            peer_store.insert_remote_iroh_records(room_id, all_records, digests)
            peer_store.activate_joined_iroh_room(room_id)
            plans = peer_store.stored_task_plans()
            self.assertEqual(len(plans), 1)
            self.assertEqual(plans[0]["taskId"], task["id"])
            self.assertEqual(plans[0]["day"], "2026-12-26")
            self.assertEqual(record_digest(records[0]), plan_entries[0]["digest"])
        finally:
            peer_store.close()

    def test_iroh_relay_wait_and_refresh_reemits_invite(self) -> None:
        _app()
        service = IrohService(Path(self.tmp.name) / "state.sqlite3", "device-12345678")

        class _Addr:
            def __init__(self, relay: str | None) -> None:
                self._relay = relay

            def relay_url(self) -> str | None:
                return self._relay

        class _Endpoint:
            def __init__(self) -> None:
                self.relay: str | None = None
                self.closed = False

            async def online(self) -> None:
                return None

            async def close(self) -> None:
                self.closed = True

            def addr(self) -> _Addr:
                return _Addr(self.relay)

        async def scenario() -> None:
            endpoint = _Endpoint()
            service._endpoint = endpoint
            service._generation = 3
            service._relay_ready = False
            service._invite_requested = True
            service._current_endpoint_ticket = Mock(return_value="ticket-with-relay")
            service._emit_ready_status = Mock()
            service._emit_invite = AsyncMock()

            await service._refresh_online_route(3)
            self.assertFalse(service._relay_ready)
            service._emit_invite.assert_not_awaited()

            endpoint.relay = "https://relay.example"
            await service._refresh_online_route(3)
            self.assertTrue(service._relay_ready)
            service._emit_invite.assert_awaited_once_with()

        asyncio.run(scenario())

    def test_iroh_serialized_closes_coroutine_on_cancel_without_warning(self) -> None:
        _app()
        service = IrohService(Path(self.tmp.name) / "state.sqlite3", "device-12345678")

        async def scenario() -> None:
            lock = asyncio.Lock()
            service._session_lock = lock
            await lock.acquire()

            async def inner() -> None:
                return None

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", RuntimeWarning)
                task = asyncio.create_task(service._serialized(inner()))
                await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                import gc

                gc.collect()
            runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
            self.assertEqual(runtime_warnings, [])

        asyncio.run(scenario())

    def test_iroh_capture_batches_more_than_255_pending_task_plan_edits(self) -> None:
        import uuid

        room_id = self.store.create_iroh_room(bytes(range(32)))
        now_ms = int(time.time() * 1000)
        # Seed 270 pending task-plan edits (> MAX_OPERATION_REFS = 255) directly
        # so capture_local_records_locked must split inserts across batches.
        with self.store._immediate_transaction():
            for idx in range(270):
                task_id = task_from_title(f"Batch task {idx}")["id"]
                edit_id = str(uuid.uuid4())
                payload = (
                    '{"editId":"'
                    + edit_id
                    + '","taskId":"'
                    + task_id
                    + '","day":"2026-12-26","rank":'
                    + str(idx + 1)
                    + ',"estimate":null,"updatedAtMs":'
                    + str(now_ms + idx)
                    + "}"
                )
                self.store.connection.execute(
                    "INSERT INTO pending_task_plan_edits(task_id, payload) VALUES (?, ?)",
                    (task_id, payload),
                )
        captured = self.store.capture_local_iroh_records()
        self.assertTrue(captured)
        remaining = self.store.connection.execute(
            "SELECT COUNT(*) AS count FROM pending_task_plan_edits"
        ).fetchone()["count"]
        self.assertEqual(remaining, 0)
        total_records = self.store.connection.execute(
            "SELECT COUNT(*) AS count FROM iroh_records WHERE room_id = ? AND domain = 'taskPlan'",
            (room_id,),
        ).fetchone()["count"]
        self.assertEqual(total_records, 270)


class CloudSyncCapabilityAndBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(
            Path(self.tmp.name) / "state.sqlite3",
            shared_core=SharedCore(),
            iroh_secret_store=MemorySecretStore(),
        )

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_open_ended_header_gating_strips_wire_payload_only(self) -> None:
        no_headers = _annotate_sync_capabilities(
            "https://example.test/api/v1/sync",
            SimpleNamespace(headers=_FakeHeaders()),
            {"revision": 1},
        )
        self.assertIs(no_headers.supports_open_ended, False)
        with_plans = _annotate_sync_capabilities(
            "https://example.test/api/v1/bootstrap/resolve",
            SimpleNamespace(headers=_FakeHeaders({"X-Pomodorough-Task-Plans": "1"})),
            {"revision": 1},
        )
        self.assertIs(with_plans.supports_open_ended, True)
        self.assertIs(with_plans.supports_task_plans, True)

        durations = self.store.load()["settings"]["durationsMs"]
        self.store.queue_command("start", None, "focus", durations, None, open_ended=True)
        self.store.set_server_supports_open_ended(False)
        payload = self.store.sync_payload()
        self.assertEqual(len(payload["commands"]), 1)
        self.assertNotIn("openEnded", payload["commands"][0])
        # Local pending command retains openEnded=True.
        self.assertIs(self.store.load()["pending"][0].get("openEnded"), True)

    def test_offline_finish_superseded_by_remote_cancel_surfaces_conflict_notice(self) -> None:
        now_ms = int(time.time() * 1000)
        durations = self.store.load()["settings"]["durationsMs"]
        start = self.store.queue_command(
            "start", None, "focus", durations, None, now_ms=now_ms - 5_000
        )
        running = self.store.projected_state(now_ms=now_ms - 4_000).canonical_timer
        finish = self.store.queue_command(
            "finish", running, "focus", durations, None, now_ms=now_ms - 1_000
        )
        request = self.store.sync_payload()
        response = {
            "revision": 2,
            "serverTime": utc_timestamp(now_ms),
            "serverHlcWallMs": now_ms,
            "serverHlcCounter": 1,
            "canonicalTimer": None,
            "history": [
                {
                    "id": start["timerId"],
                    "timerId": start["timerId"],
                    "phase": "focus",
                    "status": "cancelled",
                    "plannedDurationMs": durations["focus"],
                    "endedAt": utc_timestamp(now_ms - 2_000),
                }
            ],
            "tasks": [],
            "durationsMs": durations,
            "autoStartBreaks": False,
            "selectedTaskId": None,
            "acknowledgements": [
                {"commandId": start["id"], "outcome": "applied", "reason": ""},
                {"commandId": finish["id"], "outcome": "ignored", "reason": ""},
            ],
            "taskAcknowledgements": [],
            "durationAcknowledgements": [],
            "autoStartAcknowledgements": [],
            "selectedTaskAcknowledgements": [],
        }
        notices = self.store.apply_sync(response, request)
        self.assertEqual(notices, [SUPERSEDED_FINISH_NOTICE_KEY])
        _app()
        for locale in ("en", "ar-XB"):
            cloud = FakeCloud(authenticated=True)
            with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
                window = MainWindow(self.store, cloud, QIcon(), locale=locale)
            try:
                window.tick_timer.stop()
                window.sync_timer.stop()
                window._note_refused_changes(
                    (SUPERSEDED_FINISH_NOTICE_KEY, "Raw server detail", "sync.saved_at")
                )
                expected = Strings(locale).text(SUPERSEDED_FINISH_NOTICE_KEY)
                self.assertIn(expected, window.sync_attention_banner.label.text())
                self.assertIn("Raw server detail", window.sync_attention_banner.label.text())
                self.assertIn("sync.saved_at", window.sync_attention_banner.label.text())
            finally:
                window.quitting = True
                window.close()

    def test_http_400_uses_deduplicated_banner_not_modal_messagebox(self) -> None:
        _app()
        cloud = FakeCloud(authenticated=True)
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            window = MainWindow(self.store, cloud, QIcon())
        try:
            window.tick_timer.stop()
            window.sync_timer.stop()
            with patch.object(QMessageBox, "exec") as modal:
                window._sync_rejected("Server returned HTTP 400.")
                window._sync_rejected("Server returned HTTP 400.")
            modal.assert_not_called()
            self.assertEqual(
                window.sync_attention_banner.attention,
                SyncAttention.CHANGE_REFUSED,
            )
        finally:
            window.quitting = True
            window.close()

    def test_bootstrap_resolve_exchanges_completions_and_suppresses_historical_sound(self) -> None:
        _app()
        cloud = FakeCloud(authenticated=True)
        cloud.exchange_completions = MagicMock()
        cloud.exchange_task_plans = MagicMock()
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            window = MainWindow(self.store, cloud, QIcon())
        try:
            window.tick_timer.stop()
            window.sync_timer.stop()
            user = {"id": "user-1", "email": "u@example.com"}
            self.store.prepare_resolution(user, 0, "keep_remote")
            window._begin_history_resolution(user, "resolve", paused=False)
            now_ms = int(time.time() * 1000)
            durations = self.store.load()["settings"]["durationsMs"]
            response = TimedDocument(
                {
                    "revision": 3,
                    "accountIncarnation": "a" * 64,
                    "serverTime": utc_timestamp(now_ms),
                    "serverHlcWallMs": now_ms,
                    "serverHlcCounter": 1,
                    "canonicalTimer": {
                        "id": "historical-timer-1",
                        "phase": "focus",
                        "status": "completed",
                        "plannedDurationMs": durations["focus"],
                        "elapsedAtAnchorMs": durations["focus"],
                        "anchorAt": utc_timestamp(now_ms - 3_600_000),
                        "lastIntent": {
                            "type": "finish",
                            "commandId": "hist-cmd-1",
                            "occurredAt": utc_timestamp(now_ms - 3_600_000),
                        },
                    },
                    "history": [
                        {
                            "id": "historical-timer-1",
                            "timerId": "historical-timer-1",
                            "phase": "focus",
                            "status": "completed",
                            "plannedDurationMs": durations["focus"],
                            "completedAt": utc_timestamp(now_ms - 3_600_000),
                        }
                    ],
                    "tasks": [],
                    "durationsMs": durations,
                    "autoStartBreaks": False,
                    "selectedTaskId": None,
                    "acknowledgements": [],
                    "taskAcknowledgements": [],
                    "durationAcknowledgements": [],
                    "autoStartAcknowledgements": [],
                    "selectedTaskAcknowledgements": [],
                },
                {},
            )
            response.supports_completions = True
            response.supports_task_plans = True
            with patch.object(window, "_notify") as notify:
                window._apply_resolution(response)
            notify.assert_not_called()
            cloud.exchange_completions.assert_called_once()
            cloud.exchange_task_plans.assert_called_once()
        finally:
            window.quitting = True
            window.close()

    def test_bootstrap_capability_persistence_error_does_not_abort_resolution(self) -> None:
        import sqlite3

        _app()
        cloud = FakeCloud(authenticated=True)
        cloud.exchange_completions = MagicMock()
        cloud.exchange_task_plans = MagicMock()
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            window = MainWindow(self.store, cloud, QIcon())
        try:
            window.tick_timer.stop()
            window.sync_timer.stop()
            user = {"id": "user-1", "email": "u@example.com"}
            self.store.prepare_resolution(user, 0, "keep_remote")
            window._begin_history_resolution(user, "resolve", paused=False)
            now_ms = int(time.time() * 1000)
            durations = self.store.load()["settings"]["durationsMs"]
            response = TimedDocument(
                {
                    "revision": 4,
                    "accountIncarnation": "b" * 64,
                    "serverTime": utc_timestamp(now_ms),
                    "serverHlcWallMs": now_ms,
                    "serverHlcCounter": 1,
                    "canonicalTimer": None,
                    "history": [],
                    "tasks": [],
                    "durationsMs": durations,
                    "autoStartBreaks": False,
                    "selectedTaskId": None,
                    "acknowledgements": [],
                    "taskAcknowledgements": [],
                    "durationAcknowledgements": [],
                    "autoStartAcknowledgements": [],
                    "selectedTaskAcknowledgements": [],
                },
                {},
            )
            response.supports_open_ended = True
            response.supports_completions = True
            response.supports_task_plans = True
            with (
                patch.object(
                    self.store,
                    "set_server_supports_open_ended",
                    side_effect=sqlite3.OperationalError("disk locked"),
                ),
                patch.object(window, "_show_failure") as show_failure,
            ):
                window._apply_resolution(response)
            self.assertFalse(window._history_resolution_active)
            show_failure.assert_called_once()
            cloud.exchange_completions.assert_called_once()
            cloud.exchange_task_plans.assert_called_once()
        finally:
            window.quitting = True
            window.close()

    def test_remote_sync_suppresses_historical_but_alerts_fresh_completion(self) -> None:
        _app()
        cloud = FakeCloud(authenticated=True)
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            window = MainWindow(self.store, cloud, QIcon())
        try:
            window.tick_timer.stop()
            window.sync_timer.stop()
            now_ms = int(time.time() * 1000)
            window._session_started_ms = now_ms - 30_000
            window._projection_now_ms = now_ms
            window._historical_sync_kind = "remote"

            # Historical completion before session start -> suppressed.
            window.timer = {
                "id": "old-remote-timer",
                "phase": "focus",
                "status": "completed",
                "endedAt": utc_timestamp(now_ms - 3_600_000),
            }
            window._notified_timer_id = None
            window._suppress_historical_completion_alert(None)
            self.assertEqual(window._notified_timer_id, "old-remote-timer")

            # Fresh remote completion during current session -> NOT suppressed.
            window.timer = {
                "id": "fresh-remote-timer",
                "phase": "focus",
                "status": "completed",
                "endedAt": utc_timestamp(now_ms - 5_000),
            }
            window._notified_timer_id = None
            window._suppress_historical_completion_alert(None)
            self.assertIsNone(window._notified_timer_id)
        finally:
            window.quitting = True
            window.close()

    def test_sse_connected_paces_polling_and_prevents_self_echo_storm(self) -> None:
        _app()
        cloud = FakeCloud(authenticated=True)
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            window = MainWindow(self.store, cloud, QIcon())
        try:
            window.tick_timer.stop()
            self.assertEqual(window.sync_timer.interval(), 15_000)
            window._revision_stream_state_changed(True)
            self.assertEqual(window.sync_timer.interval(), 60_000)
            window._revision_stream_state_changed(False)
            self.assertEqual(window.sync_timer.interval(), 15_000)

            sync_ctrl = window.synchronization
            window.revision = 5
            sync_ctrl.sync_request = {"lastRevision": 5}
            cloud.busy = True
            sync_ctrl.remote_revision_available(6)
            # In-flight sync resolves to revision 6 before retry_sync runs.
            window.revision = 6
            cloud.busy = False
            sync_ctrl.sync_request = None
            called: list[bool] = []
            sync_ctrl._ports = dataclasses.replace(
                sync_ctrl._ports, synchronize=lambda: called.append(True)
            )
            sync_ctrl.retry_sync()
            self.assertEqual(called, [])
        finally:
            window.quitting = True
            window.close()


class DesktopUiAndPolishTests(unittest.TestCase):
    def test_flow_indicator_and_vector_pause_on_dial(self) -> None:
        _app()
        with _window(Path(self._tmp())) as window:
            window.desktop_settings.keep_counting_after_zero = True
            window._primary_action()
            self.assertTrue(window.clock.open_ended)
            phase_label, status_label = window.clock._dial_labels()
            self.assertIn("FOCUS", phase_label)
            self.assertEqual(status_label, "FLOW")
            window._issue("pause")
            image = QImage(240, 240, QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            window.clock.render(painter, QPoint())
            painter.end()
            self.assertFalse(image.isNull())

    def test_long_task_title_elides_without_horizontal_scrollbar(self) -> None:
        _app()
        with _window(Path(self._tmp())) as window:
            long_title = "VeryLongUnbrokenTaskTitleForElisionTesting_" * 6
            task = task_from_title(long_title)
            window.store.queue_task_operation("upsert", task)
            window.store.apply_day_plan_action(
                {"type": "plan", "taskId": task["id"], "position": "last", "anchorTaskId": None}
            )
            window._load_state()
            window._render()
            window.resize(920, 700)
            window.show()
            QApplication.processEvents()
            self.assertEqual(
                window.today_screen.scroll.horizontalScrollBarPolicy(),
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
            )
            row = window.today_screen.row_for_task(task["id"])
            self.assertIsNotNone(row)
            self.assertEqual(row.title_label.minimumSizeHint().width(), 0)

    def test_settings_scrolls_to_top_hides_iroh_and_fixes_sync_copy(self) -> None:
        _app()
        with _window(Path(self._tmp())) as window:
            window.show()
            window._display_screen(2)
            QApplication.processEvents()
            self.assertIsNone(window.network_screen._scroll)
            self.assertEqual(window.settings_screen.verticalScrollBar().value(), 0)
            self.assertFalse(window.replication_mode_combo.hasFocus())
            self.assertFalse(window.network_screen.iroh_panel.isVisible())
            self.assertNotIn("Not synced yet", window.settings_screen.sync_health_label.text())
            self.assertNotIn("Iroh v1", Strings("en").text("network.privacy"))
            self.assertNotIn("Ïrøh v1", Strings("ar-XB").text("network.privacy"))
            self.assertNotIn("above", Strings("en").text("today.empty_plan"))

    def test_ctrl_k_dialog_width_and_settings_gear_checked_contrast(self) -> None:
        _app()
        with _window(Path(self._tmp())) as window:
            window.typed_start_dialog.open_prompt()
            self.assertGreaterEqual(
                window.typed_start_dialog.minimumWidth(),
                window.typed_start_dialog.fontMetrics().averageCharWidth() * 52,
            )
            tiny_screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 320, 480))
            with patch.object(window.typed_start_dialog, "screen", return_value=tiny_screen):
                window.typed_start_dialog._update_minimum_width()
                self.assertLess(window.typed_start_dialog.minimumWidth(), 320)
                large_font = SimpleNamespace(averageCharWidth=lambda: 20)
                with patch.object(
                    window.typed_start_dialog, "fontMetrics", return_value=large_font
                ):
                    window.typed_start_dialog._update_minimum_width()
                    self.assertLessEqual(window.typed_start_dialog.minimumWidth(), 320)
            window.typed_start_dialog.close()
            self.assertTrue(window.settings_button.icon().isNull())
            window.settings_button.setChecked(True)
            ink = window.settings_button._gear_ink(QPainter())
            self.assertEqual(ink, QColor(TICKET))
            self.assertGreater(ink.lightness(), 150)

    def test_device_role_clock_and_remote_and_return_syncs_combobox(self) -> None:
        _app()
        with _window(Path(self._tmp())) as window:
            window.show()
            task = task_from_title("Focus on report")
            window.store.queue_task_operation("upsert", task)
            window.store.set_selected_task_id(task["id"])
            window._load_state()
            window._render()

            window.desktop_settings.set_role("remote")
            QApplication.processEvents()
            self.assertFalse(window.today_screen.finished_container.isVisibleTo(window))
            self.assertTrue(window.today_screen.remote_summary.isVisibleTo(window))
            self.assertIn("Focus", window.today_screen.remote_summary.text())
            self.assertEqual(window.today_screen.remote_task.text(), "Focus on report")

            window.role_back_button.click()
            QApplication.processEvents()
            self.assertEqual(window.settings_screen.role_choice.currentData(), "full")

            # Returning from dial/remote in wide mode restores now_divider even
            # when wide layout doesn't change; narrow keeps now_divider hidden.
            window.today_screen.apply_responsive_layout(1100, 720)
            self.assertTrue(window.today_screen.now_divider.isVisibleTo(window))
            window.today_screen.set_device_role("dial")
            self.assertFalse(window.today_screen.now_divider.isVisibleTo(window))
            window.today_screen.set_device_role("full")
            self.assertTrue(window.today_screen.now_divider.isVisibleTo(window))
            window.today_screen.apply_responsive_layout(700, 720)
            self.assertFalse(window.today_screen.now_divider.isVisibleTo(window))
            window.today_screen.set_device_role("remote")
            window.today_screen.set_device_role("full")
            self.assertFalse(window.today_screen.now_divider.isVisibleTo(window))

            window.desktop_settings.set_role("dial")
            QApplication.processEvents()
            self.assertTrue(window.today_screen.clock.isVisibleTo(window))
            self.assertGreater(window.today_screen.clock.height(), 0)
            move = QMouseEvent(
                QEvent.Type.MouseMove,
                QPointF(20, 20),
                QPointF(20, 20),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            window.eventFilter(window.today_screen, move)
            self.assertTrue(window.role_back_button.isVisibleTo(window))

    def test_open_route_sync_keeps_sync_section_focused_without_scrolling_to_top(self) -> None:
        _app()
        with _window(Path(self._tmp())) as window:
            window.resize(760, 420)
            window.show()
            window._open_route("sync")
            QApplication.processEvents()
            self.assertEqual(window.page_stack.currentIndex(), 2)
            self.assertTrue(window.replication_mode_combo.hasFocus())
            bar = window.settings_screen.verticalScrollBar()
            if bar.maximum() > 0:
                self.assertGreater(bar.value(), 0)

    def _tmp(self) -> str:
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name


if __name__ == "__main__":
    unittest.main()
