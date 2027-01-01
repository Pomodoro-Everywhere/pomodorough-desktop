from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock


from pomodorough.core import (
    elapsed_ms,
    parse_timestamp_ms,
    project_auto_start_breaks,
    project_durations,
    rebuild_tasks,
    task_from_title,
)
from pomodorough.storage import MAX_SAFE_INTEGER, Store
from pomodorough.storage_canonical_reconciliation import (
    validated_reconciliation_dependencies,
    validated_reconciliation_id_sets,
)
from pomodorough.storage_canonical_validation import valid_canonical_timer, valid_history_item
from pomodorough.uuid7 import UUID7_RANDOM_MAX, reserve_uuid7, uuid7_from_parts


class PureBranchMatrixTests(unittest.TestCase):
    def test_uuid7_rejects_typed_bounds_and_entropy_exhaustion(self) -> None:
        for timestamp, random_value in ((True, 0), (-1, 0), (0, True), (0, -1)):
            with self.subTest(timestamp=timestamp, random=random_value), self.assertRaises(ValueError):
                uuid7_from_parts(timestamp, random_value)
        for count in (True, 0, UUID7_RANDOM_MAX + 2):
            with self.subTest(count=count), self.assertRaises(ValueError):
                reserve_uuid7(1, count, None)
        with self.assertRaisesRegex(ValueError, "entropy lacks"):
            reserve_uuid7(1, 2, None, entropy=lambda _size: b"\xff" * 10)

    def test_compatibility_projections_ignore_invalid_and_accept_valid_operations(self) -> None:
        task = task_from_title("Matrix task")
        operations = [
            {"taskId": "", "type": "upsert", "title": "ignored"},
            {"taskId": task["id"], "type": "upsert", "title": 1},
            {"taskId": task["id"], "type": "upsert", "title": "Wrong"},
            {"taskId": task["id"], "type": "upsert", "title": task["title"]},
        ]
        self.assertEqual(rebuild_tasks([], operations), [task])
        self.assertTrue(project_auto_start_breaks(False, [{"enabled": "yes"}, {"enabled": True}]))
        durations = project_durations({}, [{"phase": "focus", "durationMs": True}, {"phase": "focus", "durationMs": 1_800_000}])
        self.assertEqual(durations["focus"], 1_800_000)
        self.assertIsNone(parse_timestamp_ms("2025-01-01T00:00:00"))
        self.assertEqual(elapsed_ms(None, 1), 0)

    def test_storage_scalar_validators_cover_malformed_shapes_and_bounds(self) -> None:
        for value in (True, "60000"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Store._duration_ms(value)
        for value in (True, MAX_SAFE_INTEGER + 1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Store._signed_safe_integer(value, "value")
        with self.assertRaises(ValueError):
            Store._server_clock_sample([])
        sample = {"offsetMs": 0, "uncertaintyMs": 1, "acquiredPhysicalMs": 100, "acquiredMonotonicMs": 100, "acquiredTrustedMs": 100}
        with self.assertRaises(ValueError):
            Store._server_clock_sample({**sample, "extra": 1})
        self.assertIsNone(Store._projected_trusted_time(sample, 100, 99))
        with self.assertRaises(ValueError):
            Store._logical_clock("bad")
        with self.assertRaises(ValueError):
            Store._operation_clock({"occurredAt": "bad", "hlcWallMs": 1, "hlcCounter": 0})

    def test_only_a_focus_may_be_open_ended_and_run_past_its_plan(self) -> None:
        timer = {
            "id": "timer", "phase": "focus", "status": "running", "plannedDurationMs": 1_500_000,
            "elapsedAtAnchorMs": 2_000_000, "anchorAt": "2026-07-21T12:00:00Z",
            "startedAt": "2026-07-21T11:00:00Z", "openEnded": True,
        }
        item = {
            "id": "history", "timerId": "timer", "phase": "focus", "status": "completed",
            "plannedDurationMs": 1_500_000, "elapsedMs": 2_000_000, "startedAt": "2026-07-21T11:00:00Z", "endedAt": "2026-07-21T12:00:00Z",
            "openEnded": True,
        }
        self.assertTrue(valid_canonical_timer(timer, Store._duration_ms))
        self.assertTrue(valid_history_item(item, Store._duration_ms))
        timer["elapsedAtAnchorMs"] = item["elapsedMs"] = 0
        for change in ({"openEnded": False}, {"openEnded": 1}, {"phase": "short_break"}):
            with self.subTest(change=change):
                self.assertFalse(valid_canonical_timer({**timer, **change}, Store._duration_ms))
                self.assertFalse(valid_history_item({**item, **change}, Store._duration_ms))

    def test_canonical_timer_rejects_a_malformed_last_intent(self) -> None:
        intent = {"type": "start", "commandId": "command", "occurredAt": "2026-07-21T12:00:00Z"}
        timer = {
            "id": "timer", "phase": "focus", "status": "running", "plannedDurationMs": 1_500_000,
            "elapsedAtAnchorMs": 0, "anchorAt": "2026-07-21T12:00:00Z",
        }
        for valid in (None, intent):
            self.assertTrue(valid_canonical_timer({**timer, "lastIntent": valid}, Store._duration_ms))
        malformed = (
            "bad", {}, {**intent, "type": "unknown"}, {**intent, "commandId": ""}, {**intent, "commandId": 1},
            {**intent, "occurredAt": "bad"}, {**intent, "occurredAt": None}, {**intent, "occurredAt": 1},
        )
        for value in malformed:
            with self.subTest(value=value):
                self.assertFalse(valid_canonical_timer({**timer, "lastIntent": value}, Store._duration_ms))

    def test_reconciliation_id_sets_reject_bad_types_duplicates_and_unavailable_ids(self) -> None:
        canonical = {"acknowledgements": []}
        local = {"a": {}, "b": {}}
        invalid = ValueError("invalid")
        cases = (
            {"droppedTimerOperationIds": "bad", "promotedTimerOperationIds": [], "droppedTimerIds": []},
            {"droppedTimerOperationIds": ["a", "a"], "promotedTimerOperationIds": [], "droppedTimerIds": []},
            {"droppedTimerOperationIds": ["missing"], "promotedTimerOperationIds": [], "droppedTimerIds": []},
            {"droppedTimerOperationIds": ["a"], "promotedTimerOperationIds": ["a"], "droppedTimerIds": []},
        )
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validated_reconciliation_id_sets(value, local, canonical, invalid)

    def test_reconciliation_dependencies_validate_shape_graph_and_generated_dates(self) -> None:
        commands = [{"id": "a"}, {"id": "b"}]
        invalid = ValueError("invalid")
        cases = (
            {},
            ["bad"],
            [{"operationId": "a", "dependsOnOperationId": "a"}],
            [{"operationId": "missing", "dependsOnOperationId": "a"}],
            [{"operationId": "b", "dependsOnOperationId": "a", "generatedBreak": True, "sourceDayStart": 1, "sourceDayEnd": "x"}],
        )
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validated_reconciliation_dependencies(value, commands, invalid)
        valid = [{"operationId": "b", "dependsOnOperationId": "a", "generatedBreak": True, "sourceDayStart": "2025-01-01", "sourceDayEnd": "2025-01-02"}]
        self.assertEqual(validated_reconciliation_dependencies(valid, commands, invalid), valid)

class StoreBranchMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "matrix.sqlite3", iroh_secret_store=Mock())

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def test_public_mutation_validation_boundaries(self) -> None:
        for operation in (
            lambda: self.store.set_selected_phase("unknown"),
            lambda: self.store.set_auto_start_breaks(1),
            lambda: self.store.set_selected_task_id(""),
            lambda: self.store.queue_task_operation("rename", {"id": "x", "title": "x"}),
            lambda: self.store.queue_duration_operation("unknown", 60_000),
        ):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                operation()
    def test_persisted_shape_and_clock_guards(self) -> None:
        self.store._set_meta("commandPhysicalTimes", [])
        with self.assertRaises(ValueError):
            self.store._command_physical_times()
        with self.assertRaises(ValueError):
            self.store._pending_object("[]", "operation")
        self.store._set_meta("deviceId", None)
        with self.assertRaises(ValueError):
            self.store._preflight_pending_queues()
        with self.assertRaises(ValueError):
            Store._validate_pending_clock_coverage(([{"hlcWallMs": 2, "hlcCounter": 0}],), (1, 0), True)
        with self.assertRaises(ValueError):
            self.store._reserve_generation(100, sequence_count=-1)

    def test_a_stored_duration_change_must_match_its_row_and_bounds(self) -> None:
        self.store.queue_duration_operation("focus", 1_800_000)
        row = self.store.connection.execute("SELECT id, payload FROM pending_duration_operations").fetchone()
        operation = json.loads(row["payload"])
        self.store._preflight_pending_queues()
        for change in (
            {"durationMs": 59_999}, {"durationMs": "1800000"}, {"id": ""}, {"id": "another"},
            {"phase": "unknown"}, {"phase": "short_break"},
        ):
            self.store.connection.execute(
                "UPDATE pending_duration_operations SET payload = ? WHERE id = ?",
                (json.dumps({**operation, **change}), row["id"]),
            )
            with self.subTest(change=change), self.assertRaisesRegex(
                ValueError, "Pending duration operation is invalid"
            ):
                self.store._preflight_pending_queues()

    def test_a_stored_duration_change_needs_a_known_phase(self) -> None:
        self.store.queue_duration_operation("focus", 1_800_000)
        row = self.store.connection.execute("SELECT id, payload FROM pending_duration_operations").fetchone()
        operation = json.loads(row["payload"])
        missing = {key: value for key, value in operation.items() if key != "phase"}
        for phase, payload in (("focus", missing), ("unknown", {**operation, "phase": "unknown"})):
            self.store.connection.execute(
                "UPDATE pending_duration_operations SET phase = ?, payload = ? WHERE id = ?",
                (phase, json.dumps(payload), row["id"]),
            )
            with self.subTest(phase=phase), self.assertRaisesRegex(
                ValueError, "Pending duration operation is invalid"
            ):
                self.store._preflight_pending_queues()

    def test_a_stored_task_change_must_match_its_row_and_title(self) -> None:
        operation = self.store.queue_task_operation("upsert", task_from_title("Alpha task"))
        self.store._preflight_pending_queues()
        untitled = {"id": operation["id"], "taskId": operation["taskId"], "type": "unknown"}
        for change in (
            untitled, {"title": "Different title"}, {"title": ""}, {"taskId": "another"}, {"taskId": ""},
            {"id": "another"}, {"id": ""}, {"type": "unknown"}, {"type": "delete"}, {"type": "rename"},
            {"type": "rename", "title": "\nNew title"}, {"type": "rename", "title": "New title", "taskId": ""},
        ):
            self.store.connection.execute(
                "UPDATE pending_task_operations SET payload = ? WHERE id = ?",
                (json.dumps(change if change is untitled else {**operation, **change}), operation["id"]),
            )
            with self.subTest(change=change), self.assertRaisesRegex(
                ValueError, "Pending task operation is invalid"
            ):
                self.store._preflight_pending_queues()

    def test_projection_contract_guards_invalid_shapes(self) -> None:
        base = {"canonicalTimer": None, "history": [], "tasks": [], "durationsMs": {"focus": 1_500_000, "shortBreak": 300_000, "longBreak": 900_000}, "autoStartBreaks": False, "selectedTaskId": None}
        mutations = (
            {**base, "canonicalTimer": []},
            {**base, "history": [1]},
            {**base, "autoStartBreaks": 0},
            {**base, "selectedTaskId": 1},
            {**base, "selectedTaskId": "missing"},
        )
        for projection in mutations:
            with self.subTest(projection=projection), self.assertRaises(ValueError):
                self.store._validated_projection_state(projection, context="matrix")
        with self.assertRaises(ValueError):
            self.store._project_operation(self.store._normalize_settings({}), state=self.store.load())

    def test_physical_projection_retains_unusable_values(self) -> None:
        self.assertEqual(self.store._physical_timestamp(123), 123)
        self.assertEqual(self.store._physical_timestamp("bad"), "bad")
        snapshot = {"canonicalTimer": None, "history": ["bad", {"id": "ok"}]}
        self.assertEqual(self.store._physical_snapshot(snapshot)["history"][0], "bad")
        command = {"id": "missing"}
        self.assertEqual(self.store._physical_pending_commands([command]), [command])


class MemorySecrets:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def load(self, key: str) -> bytes | None:
        return self.values.get(key)

    def save(self, key: str, value: bytes) -> None:
        self.values[key] = value

    def delete(self, key: str) -> None:
        self.values.pop(key, None)


class ReplicationStorageBranchMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.secrets = MemorySecrets()
        self.store = Store(
            Path(self.temp.name) / "replication.sqlite3",
            iroh_secret_store=self.secrets,  # type: ignore[arg-type]
        )
        self.rooms = self.store._replication_storage._rooms
        self.transactions = self.store._replication_storage._transactions

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def test_room_creation_rejects_names_duplicates_and_invalid_join_metadata(self) -> None:
        for name in ("", "x" * 65):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.rooms.create_room(bytes(32), name)
        room_id = self.rooms.create_room(bytes(32), "Matrix")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.rooms.create_room(bytes(32), "Matrix")
        with self.assertRaisesRegex(ValueError, "metadata"):
            self.rooms.prepare_join("bad", bytes(32), None, "peer", "ticket")
        self.assertEqual(self.rooms.room_secret(room_id), bytes(32))

    def test_existing_join_checks_secret_and_reuses_valid_room(self) -> None:
        secret = bytes(range(32))
        room_id = self.rooms.create_room(secret)
        self.rooms.prepare_join(room_id, secret, None, "peer-a", "ticket-a")
        self.assertEqual(self.transactions.peers(room_id)[0]["endpointTicket"], "ticket-a")
        with self.assertRaisesRegex(ValueError, "credentials"):
            self.rooms._validate_existing_join_locked(
                room_id, bytes(reversed(range(32)))
            )

    def test_discard_and_activation_fail_closed_for_active_and_missing_rooms(self) -> None:
        room_id = self.rooms.create_room(bytes(32))
        self.transactions.upsert_peer(room_id, "peer-a", "ticket-a", None, None)
        with self.assertRaisesRegex(ValueError, "Active"):
            self.rooms.discard_inactive_room(room_id)
        self.rooms.set_mode("offline")
        self.rooms.discard_inactive_room(room_id)
        self.assertIsNone(self.rooms.room(room_id))
        self.assertEqual(self.secrets.values, {})
        join_log = Mock()
        with self.assertRaisesRegex(ValueError, "Joined Iroh room"):
            self.rooms.activate_joined_room(room_id, join_log)
        join_log.assert_not_called()
        self.assertEqual(self.store.replication_mode, "offline")

    def test_mode_and_secret_guards_cover_missing_and_corrupt_state(self) -> None:
        with self.assertRaises(ValueError):
            self.rooms.set_mode("peer-to-peer")
        self.rooms.set_mode("centralized")
        with self.assertRaisesRegex(ValueError, "No Iroh room"):
            self.rooms.leave_room()
        with self.assertRaisesRegex(ValueError, "before selecting"):
            self.rooms.set_mode("iroh")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.rooms.room_secret("missing")
        room_id = self.rooms.create_room(bytes(32))
        key = self.store._room_secret_key(room_id)
        self.secrets.values[key] = b"short"
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.rooms.room_secret(room_id)

    def test_peers_with_missing_or_empty_details_are_rejected(self) -> None:
        cases = (("", "ticket", None), ("peer", "", None), ("peer", "ticket", ""))
        for endpoint, ticket, name in cases:
            with self.subTest(endpoint=endpoint, ticket=ticket, name=name), self.assertRaises(ValueError):
                self.transactions.upsert_peer("room", endpoint, ticket, None, name)

    def test_peer_capabilities_round_trip_and_reject_duplicates(self) -> None:
        room_id = self.rooms.create_room(bytes(32))
        self.transactions.upsert_peer(
            room_id, "peer-a", "ticket-a", None, None, capabilities=["sync-v3"]
        )
        self.assertEqual(
            self.transactions.peers(room_id)[0]["capabilities"], ["sync-v3"]
        )
        with self.assertRaisesRegex(ValueError, "capabilities are invalid"):
            self.transactions.upsert_peer(
                room_id, "peer-b", "ticket-b", None, None,
                capabilities=["sync-v3", "sync-v3"],
            )
        self.assertEqual(len(self.transactions.peers(room_id)), 1)

    def test_peer_capabilities_fail_closed_when_missing_or_not_utf8(self) -> None:
        room_id = self.rooms.create_room(bytes(32))
        self.transactions.upsert_peer(room_id, "peer-a", "ticket-a", None, None)
        key = self.store._peer_ticket_key(room_id, "peer-a")
        self.secrets.values.pop(key)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.transactions.peers(room_id)
        self.secrets.values[key] = b"\xff"
        with self.assertRaisesRegex(ValueError, "invalid"):
            self.transactions.peers(room_id)
        self.store.connection.execute(
            "DELETE FROM iroh_peers WHERE room_id = ?", (room_id,)
        )
        self.assertEqual(self.transactions.peers(room_id), [])


if __name__ == "__main__":
    unittest.main()
