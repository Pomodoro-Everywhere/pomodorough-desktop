"""Regression tests for Sentry ``sync.mode`` tags and domain breadcrumbs."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import sentry_sdk
from sentry_sdk.transport import Transport

from pomodorough.account_resolution_controller import (
    AccountResolutionContext,
    AccountResolutionController,
    AccountResolutionPorts,
)
from pomodorough.core import task_from_title
from pomodorough.iroh_protocol import RoomInvite
from pomodorough.pending_task_deletion import record_pending_task_deletion
from pomodorough.projection_checkpoint_record import ProjectionCheckpointRow
from pomodorough.replication_controller import (
    ReplicationContext,
    ReplicationController,
    ReplicationPorts,
)
from pomodorough.sentry_monitoring import (
    POMODOROUGH_SENTRY_ALLOW_IN_TESTS_ENV_VAR,
    POMODOROUGH_SENTRY_DISABLE_ENV_VAR,
    POMODOROUGH_SENTRY_DSN_ENV_VAR,
    SENTRY_DSN_ENV_VAR,
    SYNC_MODE_TAG,
    add_domain_breadcrumb,
    capture_exception,
    capture_fallback_count,
    normalize_sync_mode,
    reset_capture_fallback_count,
    scrub_sentry_breadcrumb,
    scrub_sentry_event,
    set_sync_mode,
)
from pomodorough.shared_core import SharedCoreOperationError
from pomodorough.storage import Store
from pomodorough.storage_projection_checkpoint import (
    ProjectionCheckpointDependencies,
    ProjectionCheckpointStorage,
)
from pomodorough.timer_interaction_controller import (
    TimerInteractionContext,
    TimerInteractionController,
    TimerInteractionPorts,
)
from pomodorough.ui_controller import ApplicationController

DSN = "https://public@example.ingest.sentry.io/1"


class _MemoryTransport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict] = []

    def capture_envelope(self, envelope) -> None:  # type: ignore[override]
        payload = envelope.get_event()
        if payload is not None:
            self.events.append(payload)


@contextmanager
def _active_sentry_session():
    transport = _MemoryTransport()
    client = sentry_sdk.Client(
        dsn=DSN,
        transport=transport,
        default_integrations=False,
        include_local_variables=False,
        send_client_reports=False,
        server_name="",
        before_send=scrub_sentry_event,
        before_breadcrumb=scrub_sentry_breadcrumb,
    )
    env_overrides = {
        POMODOROUGH_SENTRY_ALLOW_IN_TESTS_ENV_VAR: "1",
    }
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            POMODOROUGH_SENTRY_DISABLE_ENV_VAR,
            SENTRY_DSN_ENV_VAR,
            POMODOROUGH_SENTRY_DSN_ENV_VAR,
        }
    }
    clean_env.update(env_overrides)
    try:
        with patch.dict(os.environ, clean_env, clear=True):
            with sentry_sdk.isolation_scope() as scope:
                scope.set_client(client)
                yield transport
    finally:
        client.close()


class _Strings:
    @staticmethod
    def text(key: str, **fields: object) -> str:
        return key + (":" + str(fields) if fields else "")


class SyncModeTagTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_capture_fallback_count()

    def test_normalize_sync_mode_maps_allowlisted_and_aliases(self) -> None:
        cases = {
            "local": "local",
            "offline": "local",
            "none": "local",
            "on_device": "local",
            "on-device": "local",
            "  OFFLINE  ": "local",
            "cloud": "cloud",
            "centralized": "cloud",
            "  Centralized ": "cloud",
            "iroh": "iroh",
            " IROH ": "iroh",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_sync_mode(raw), expected)

    def test_normalize_sync_mode_rejects_unexpected_and_pii_inputs(self) -> None:
        invalid: tuple[object, ...] = (
            "",
            "   ",
            "unknown",
            "p2p",
            "alice@example.com",
            "pomodorough1.secretinvite",
            "/Users/alice/state.sqlite3",
            None,
            42,
            ["local"],
            {"mode": "cloud"},
        )
        for candidate in invalid:
            with self.subTest(candidate=candidate):
                self.assertIsNone(normalize_sync_mode(candidate))

    def test_set_sync_mode_attaches_tag_to_captured_events(self) -> None:
        with _active_sentry_session() as transport:
            self.assertTrue(set_sync_mode("centralized"))
            self.assertFalse(set_sync_mode("alice@example.com"))
            capture_exception(RuntimeError("cloud probe"))
            self.assertTrue(set_sync_mode("offline"))
            capture_exception(RuntimeError("local probe"))
            self.assertTrue(set_sync_mode("iroh"))
            capture_exception(RuntimeError("iroh probe"))

        self.assertEqual(len(transport.events), 3)
        tags = [event.get("tags", {}).get(SYNC_MODE_TAG) for event in transport.events]
        self.assertEqual(tags, ["cloud", "local", "iroh"])
        for event in transport.events:
            self.assertNotIn("alice@example.com", json.dumps(event))

    def test_set_sync_mode_respects_disabled_and_inactive_states(self) -> None:
        # Default pytest environment blocks Sentry without explicit opt-in.
        self.assertFalse(set_sync_mode("cloud"))

        with _active_sentry_session() as transport:
            with patch.dict(os.environ, {POMODOROUGH_SENTRY_DISABLE_ENV_VAR: "1"}):
                self.assertFalse(set_sync_mode("cloud"))
            with patch.dict(os.environ, {SENTRY_DSN_ENV_VAR: ""}):
                self.assertFalse(set_sync_mode("iroh"))
            with patch.dict(os.environ, {POMODOROUGH_SENTRY_DSN_ENV_VAR: "   "}):
                self.assertFalse(set_sync_mode("local"))
            capture_exception(RuntimeError("untagged probe"))

        self.assertEqual(len(transport.events), 1)
        self.assertNotIn(SYNC_MODE_TAG, transport.events[0].get("tags", {}))

        # Opted in, but no active Sentry client installed.
        with patch.dict(
            os.environ, {POMODOROUGH_SENTRY_ALLOW_IN_TESTS_ENV_VAR: "1"}
        ):
            with sentry_sdk.isolation_scope():
                self.assertFalse(set_sync_mode("cloud"))

    def test_set_sync_mode_sdk_error_is_non_fatal_and_counted(self) -> None:
        fake_sdk = MagicMock()
        fake_sdk.get_client.return_value.is_active.return_value = True
        fake_sdk.set_tag.side_effect = RuntimeError("scope broken")
        with (
            patch.dict(
                os.environ,
                {POMODOROUGH_SENTRY_ALLOW_IN_TESTS_ENV_VAR: "1"},
                clear=True,
            ),
            patch.dict("sys.modules", {"sentry_sdk": fake_sdk}),
        ):
            self.assertFalse(set_sync_mode("cloud"))
        self.assertEqual(capture_fallback_count(), 1)


class DomainBreadcrumbTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_capture_fallback_count()

    def test_domain_breadcrumb_attaches_and_scrubs_all_pii_shapes(self) -> None:
        invite = "pomodorough1.eyJ2IjoxLCJyb29tSWQiOiJzZWNyZXQifQ"
        with _active_sentry_session() as transport:
            self.assertTrue(
                add_domain_breadcrumb(
                    "sync.mode",
                    "replication mode switched",
                    data={
                        "from_mode": "local",
                        "to_mode": "cloud",
                        "cancelled_join": False,
                        "retained": 4,
                        # Forbidden PII/payload keys must be dropped completely.
                        "task_title": "Secret Dentist Appointment",
                        "taskTitle": "Another Private Task",
                        "title": "Hidden Title",
                        "task_id": "task-secret-id",
                        "email": "alice@example.com",
                        "invite": invite,
                        "path": "/Users/alice/Library/state.sqlite3",
                        "file_path": "C:\\Users\\Bob\\pomodorough.db",
                        "room_id": "room-1234567890",
                        "owner_id": "user-987654",
                        "nested": {"secret": "never-emit"},
                    },
                )
            )
            # Even if PII slips into message or a benign key's value, scrub it.
            self.assertTrue(
                add_domain_breadcrumb(
                    "projection",
                    (
                        "failed for alice@example.com at /Users/alice/db.sqlite3 "
                        f"and /var/db/local.sqlite3 and D:\\private\\work.db "
                        f"with {invite} Bearer ya29.secret-tok 192.168.1.42"
                    ),
                    data={"reason": "bad /tmp/hidden.txt bob@example.org"},
                    level="warning",
                )
            )
            capture_exception(RuntimeError("breadcrumb check"))

        self.assertEqual(len(transport.events), 1)
        event = transport.events[0]
        serialized = json.dumps(event)
        for secret in (
            "Secret Dentist Appointment",
            "Another Private Task",
            "Hidden Title",
            "task-secret-id",
            "alice@example.com",
            "bob@example.org",
            invite,
            "/Users/alice",
            "state.sqlite3",
            "pomodorough.db",
            "local.sqlite3",
            "work.db",
            "hidden.txt",
            "room-1234567890",
            "user-987654",
            "never-emit",
            "ya29.secret-tok",
            "192.168.1.42",
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, serialized)

        crumbs = event["breadcrumbs"]["values"]
        self.assertEqual(len(crumbs), 2)
        self.assertEqual(crumbs[0]["category"], "sync.mode")
        self.assertEqual(crumbs[0]["message"], "replication mode switched")
        self.assertEqual(crumbs[0]["level"], "info")
        self.assertEqual(
            crumbs[0]["data"],
            {
                "from_mode": "local",
                "to_mode": "cloud",
                "cancelled_join": False,
                "retained": 4,
            },
        )
        self.assertEqual(crumbs[1]["category"], "projection")
        self.assertEqual(crumbs[1]["level"], "warning")

    def test_domain_breadcrumb_rejects_invalid_inputs_and_respects_opt_out(self) -> None:
        with _active_sentry_session() as transport:
            self.assertFalse(add_domain_breadcrumb("", "ok"))
            self.assertFalse(add_domain_breadcrumb("alice@example.com", "ok"))
            self.assertFalse(add_domain_breadcrumb("/Users/alice", "ok"))
            self.assertFalse(add_domain_breadcrumb("pomodorough1.secret", "ok"))
            self.assertFalse(add_domain_breadcrumb("a1234567890", "ok"))
            self.assertFalse(add_domain_breadcrumb("sync.mode", "   "))
            self.assertFalse(add_domain_breadcrumb("sync.mode", 123))  # type: ignore[arg-type]
            with patch.dict(os.environ, {POMODOROUGH_SENTRY_DISABLE_ENV_VAR: "1"}):
                self.assertFalse(add_domain_breadcrumb("sync.mode", "disabled"))
            capture_exception(RuntimeError("no invalid crumbs"))

        self.assertEqual(len(transport.events), 1)
        self.assertEqual(
            transport.events[0].get("breadcrumbs", {}).get("values", []),
            [],
        )

    def test_domain_breadcrumb_inactive_client_and_sdk_error_non_fatal(self) -> None:
        with patch.dict(
            os.environ, {POMODOROUGH_SENTRY_ALLOW_IN_TESTS_ENV_VAR: "1"}
        ):
            with sentry_sdk.isolation_scope():
                self.assertFalse(add_domain_breadcrumb("sync.mode", "inactive"))

        fake_sdk = MagicMock()
        fake_sdk.get_client.return_value.is_active.return_value = True
        fake_sdk.add_breadcrumb.side_effect = RuntimeError("breadcrumb fail")
        with (
            patch.dict(
                os.environ,
                {POMODOROUGH_SENTRY_ALLOW_IN_TESTS_ENV_VAR: "1"},
                clear=True,
            ),
            patch.dict("sys.modules", {"sentry_sdk": fake_sdk}),
        ):
            self.assertFalse(add_domain_breadcrumb("sync.mode", "boom"))
        self.assertEqual(capture_fallback_count(), 1)


class DomainBoundaryWiringTests(unittest.TestCase):
    def _replication_controller(self) -> tuple[ReplicationController, Mock, Mock, Mock]:
        store = Mock(replication_mode="offline", active_iroh_room_id="room-secret-999")
        store.create_iroh_room.return_value = "room-secret-999"
        cloud = Mock(busy=False)
        iroh = Mock(join_pending=False, join_outcome="joined")
        iroh.availability.return_value = (True, "")
        iroh.workspace_lock = Mock(__enter__=Mock(), __exit__=Mock(return_value=False))
        ports = ReplicationPorts(
            context=lambda: ReplicationContext(store, cloud, iroh, _Strings(), False),
            apply_outcome=Mock(),
            dialog_parent=Mock(return_value=None),  # type: ignore[arg-type]
            replication_mode_data=lambda idx: idx,
            set_replication_mode=Mock(),
            show_screen=Mock(),
            focus_create_room=Mock(),
            room_name_text=Mock(return_value="Private Room Name"),
            invite_text=Mock(return_value=""),
            clear_invite_input=Mock(),
            iroh_failure=Mock(),
            room_completions=Mock(return_value=[]),
        )
        return ReplicationController(ports), store, cloud, iroh

    def test_replication_mode_and_iroh_room_boundaries(self) -> None:
        controller, store, _cloud, _iroh = self._replication_controller()
        invite = RoomInvite(
            room_id="room-secret-999",
            room_secret=b"s" * 32,
            room_name="Private Room Name",
            endpoint_id="endpoint-secret-123",
            endpoint_ticket="ticket-secret-456",
        )
        with _active_sentry_session() as transport:
            controller.replication_mode_changed("centralized")
            controller._start_iroh_join(invite)
            controller.iroh_joined()
            with patch(
                "pomodorough.replication_controller.confirm_destructive_action",
                return_value=True,
            ):
                controller.leave_iroh_room()
            capture_exception(RuntimeError("replication trail"))

        self.assertEqual(len(transport.events), 1)
        event = transport.events[0]
        self.assertEqual(event["tags"][SYNC_MODE_TAG], "local")
        crumbs = event["breadcrumbs"]["values"]
        messages = [crumb["message"] for crumb in crumbs]
        self.assertEqual(
            messages,
            [
                "replication mode switched",
                "iroh room join started",
                "iroh room joined",
                "iroh room left",
            ],
        )
        self.assertEqual(
            crumbs[0]["data"],
            {"from_mode": "local", "to_mode": "cloud", "cancelled_join": False},
        )
        self.assertEqual(crumbs[-1]["data"], {"outcome": "left"})
        serialized = json.dumps(event)
        for secret in (
            "room-secret-999",
            "Private Room Name",
            "endpoint-secret-123",
            "ticket-secret-456",
        ):
            self.assertNotIn(secret, serialized)

    def test_bootstrap_choice_and_apply_boundaries(self) -> None:
        store = Mock()
        store.bootstrap_resolution_plan.return_value = {
            "strategy": None,
            "expectedRevision": 3,
        }
        store.pending_resolution.return_value = None
        store.apply_resolution.return_value = ["Merged note"]
        store.has_sendable_sync_operations.return_value = False
        cloud = Mock(authenticated=True, busy=False, deleting_account=False)
        ports = AccountResolutionPorts(
            context=lambda: AccountResolutionContext(
                store,
                cloud,
                _Strings(),
                {"id": "user-123", "email": "alice@example.com"},
            ),
            apply_outcome=Mock(),
            response_timing=Mock(return_value={}),
            dialog_parent=Mock(return_value=None),  # type: ignore[arg-type]
            present_account=Mock(),
            prompt_history_resolution=Mock(return_value="merge"),
            confirm_history_resolution=Mock(return_value=True),
            choose_resolution_account_action=Mock(return_value=None),
            choose_account_switch_action=Mock(return_value=None),
            continue_history_resolution=Mock(),
            bootstrap_ready=Mock(),
            signed_in=Mock(),
            clear_sync_request=Mock(),
        )
        controller = AccountResolutionController(ports)
        controller.history_resolution_active = True
        controller.resolution_user = {
            "id": "user-123",
            "email": "alice@example.com",
        }
        with _active_sentry_session() as transport:
            set_sync_mode("centralized")
            controller.bootstrap_ready({"revision": 3})
            controller.apply_resolution({"revision": 4})
            capture_exception(RuntimeError("bootstrap trail"))

        self.assertEqual(len(transport.events), 1)
        event = transport.events[0]
        self.assertEqual(event["tags"][SYNC_MODE_TAG], "cloud")
        crumbs = event["breadcrumbs"]["values"]
        self.assertEqual(
            [(c["category"], c["message"], c.get("data")) for c in crumbs],
            [
                (
                    "bootstrap",
                    "bootstrap strategy selected",
                    {"strategy": "merge", "source": "prompt"},
                ),
                (
                    "bootstrap",
                    "bootstrap resolution applied",
                    {"has_notices": True},
                ),
            ],
        )
        serialized = json.dumps(event)
        self.assertNotIn("alice@example.com", serialized)
        self.assertNotIn("user-123", serialized)
        self.assertNotIn("Merged note", serialized)

    def test_checkpoint_rejection_and_projection_error_boundaries(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.execute(
            "CREATE TABLE projection_checkpoint ("
            "slot INTEGER PRIMARY KEY, source_base TEXT, checkpoint_base TEXT, "
            "item_ids TEXT, items_sha256 TEXT)"
        )
        bad_row = ProjectionCheckpointRow("{", "{}", "{}", "badhash")
        connection.execute(
            "INSERT INTO projection_checkpoint VALUES (1, ?, ?, ?, ?)",
            (
                bad_row.source_base,
                bad_row.checkpoint_base,
                bad_row.item_ids,
                bad_row.items_sha256,
            ),
        )
        storage = ProjectionCheckpointStorage(
            ProjectionCheckpointDependencies(
                connection=connection,
                shared_core=Mock(),
                eligible=lambda: True,
            )
        )
        request = {"base": {}, "pending": {}, "now": 1}

        with _active_sentry_session() as transport:
            set_sync_mode("offline")
            self.assertEqual(storage.reduce(request), request)

            host = ApplicationController.__new__(ApplicationController)
            host.store = Mock()
            host.store.load_with_provisional_auto_breaks.side_effect = (
                SharedCoreOperationError("projection.apply.v2", "core failed")
            )
            host._owned_controller = lambda name: SimpleNamespace(deletion_pending=False)
            host._show_failure = Mock()
            host._load_state()

        connection.close()
        self.assertEqual(len(transport.events), 2)
        first_crumbs = transport.events[0]["breadcrumbs"]["values"]
        self.assertEqual(
            first_crumbs[-1]["category"], "projection.checkpoint"
        )
        self.assertEqual(first_crumbs[-1]["message"], "stored checkpoint rejected")
        self.assertEqual(first_crumbs[-1]["data"], {"reason": "decode"})
        self.assertEqual(transport.events[0]["tags"][SYNC_MODE_TAG], "local")

        second_crumbs = transport.events[1]["breadcrumbs"]["values"]
        self.assertEqual(second_crumbs[-1]["category"], "projection")
        self.assertEqual(second_crumbs[-1]["message"], "state projection failed")
        self.assertEqual(second_crumbs[-1]["data"], {"stage": "project"})

    def test_pending_task_deletion_breadcrumbs_leak_zero_task_title_or_id(self) -> None:
        secret_title = "Private Therapy Appointment alice@example.com"
        task = task_from_title(secret_title)
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite3")
            try:
                cloud = SimpleNamespace(authenticated=False, busy=False)
                ports = TimerInteractionPorts(
                    context=lambda: TimerInteractionContext(
                        store,
                        cloud,
                        False,
                        None,
                        {},
                        None,
                        [task],
                        {task["id"]: task},
                        0,
                        "offline",
                        False,
                    ),
                    apply_outcome=Mock(),
                    mutation_blocked=Mock(return_value=False),
                    issue_command=Mock(),
                    maybe_auto_start_break=Mock(),
                    notice=Mock(),
                    task_input_text=Mock(return_value=""),
                    clear_task_input=Mock(),
                    task_item_data=Mock(return_value=None),
                    invalidate_task_selector=Mock(),
                    render_task_selector=Mock(),
                    refresh_duration_spins=Mock(),
                    refresh_auto_breaks=Mock(),
                    stop_sound_timer=Mock(),
                    stop_completion_sound=Mock(),
                    set_stop_sound_control=Mock(),
                    complete_pending_task_delete=lambda: None,
                )
                controller = TimerInteractionController(ports)
                with _active_sentry_session() as transport:
                    set_sync_mode("offline")
                    self.assertTrue(
                        controller.begin_pending_task_delete(task["id"]).value
                    )
                    controller.withdraw_pending_task_delete()
                    record_pending_task_deletion(store, task["id"], None)
                    self.assertTrue(controller.adopt_recorded_task_delete().value)
                    controller.delete_task(task["id"])
                    capture_exception(RuntimeError("task deletion trail"))
            finally:
                store.close()

        self.assertEqual(len(transport.events), 1)
        event = transport.events[0]
        serialized = json.dumps(event)
        self.assertNotIn(secret_title, serialized)
        self.assertNotIn("Private Therapy Appointment", serialized)
        self.assertNotIn("alice@example.com", serialized)
        self.assertNotIn(task["id"], serialized)
        crumbs = event["breadcrumbs"]["values"]
        self.assertEqual(
            [(c["category"], c["message"]) for c in crumbs],
            [
                ("task.deletion", "pending task deletion recorded"),
                ("task.deletion", "pending task deletion withdrawn"),
                ("task.deletion", "recorded task deletion adopted"),
                ("task.deletion", "pending task deletion settled"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
