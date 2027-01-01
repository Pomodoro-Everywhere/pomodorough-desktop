from __future__ import annotations

import sqlite3
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from pomodorough.core import task_from_title
from pomodorough.storage import Store
from room_logs import join_room, recorded_event_ids

ROOM_SECRET = bytes(range(32))


class MemorySecretStore:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def load(self, key: str) -> bytes | None:
        return self.values.get(key)

    def save(self, key: str, value: bytes) -> None:
        self.values[key] = value

    def delete(self, key: str) -> None:
        self.values.pop(key, None)


class CommitFailingConnection:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def __getattr__(self, name: str) -> object:
        return getattr(self.connection, name)

    def commit(self) -> None:
        raise sqlite3.OperationalError("forced commit failure")


class IrohStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "state.sqlite3"
        self.secrets = MemorySecretStore()
        self.store = Store(self.path, iroh_secret_store=self.secrets)

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def test_migration_is_transactional_and_idempotent(self) -> None:
        self.assertEqual(self.store.get_meta("irohSchemaVersion"), 1)
        expected = {"iroh_rooms", "iroh_peers"}
        tables = {
            str(row["name"])
            for row in self.store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        self.assertTrue(expected <= tables)

        self.store.close()
        self.store = Store(self.path, iroh_secret_store=self.secrets)
        self.assertEqual(self.store.get_meta("irohSchemaVersion"), 1)
        self.assertEqual(self.store.replication_mode, "centralized")

    def _seed_plaintext_room_capability(self) -> tuple[str, bytes, str]:
        secret = bytes(range(32))
        room_id = self.store.create_iroh_room(secret, "Legacy room")
        key = self.store._room_secret_key(room_id)
        self.store.connection.execute(
            "UPDATE iroh_rooms SET room_secret = ? WHERE room_id = ?",
            (secret, room_id),
        )
        self.store.connection.commit()
        self.secrets.delete(key)
        return room_id, secret, key

    def _room_secret_value(self, room_id: str) -> bytes:
        row = self.store.connection.execute(
            "SELECT room_secret FROM iroh_rooms WHERE room_id = ?", (room_id,)
        ).fetchone()
        self.assertIsNotNone(row)
        return row["room_secret"]

    def test_plaintext_capability_migration_compensates_later_sql_failure(self) -> None:
        room_id, secret, key = self._seed_plaintext_room_capability()

        with (
            patch.object(
                self.store,
                "_set_meta",
                side_effect=sqlite3.OperationalError("forced later SQL failure"),
            ),
            self.assertRaisesRegex(sqlite3.OperationalError, "forced later SQL failure"),
        ):
            self.store._migrate_local_schema()

        self.assertEqual(self._room_secret_value(room_id), secret)
        self.assertNotIn(key, self.secrets.values)

    def test_plaintext_capability_migration_compensates_commit_failure(self) -> None:
        room_id, secret, key = self._seed_plaintext_room_capability()
        connection = self.store.connection
        self.store.connection = CommitFailingConnection(connection)  # type: ignore[assignment]

        with self.assertRaisesRegex(sqlite3.OperationalError, "forced commit failure"):
            self.store._migrate_local_schema()

        self.store.connection = connection
        self.assertEqual(self._room_secret_value(room_id), secret)
        self.assertNotIn(key, self.secrets.values)

    def test_room_writes_are_durable_and_mode_switching_is_non_destructive(self) -> None:
        local_before = self.store.load()
        room_id = self._create_open_room()
        command = self.store.queue_command(
            "start",
            None,
            "focus",
            self.store.load()["settings"]["durationsMs"],
        )

        self.assertEqual(self.store.replication_mode, "iroh")
        self.assertEqual(self.store.load()["pending"], [])
        events = recorded_event_ids(self.store)
        self.assertEqual(len(events), 1)

        self.store.leave_iroh_room()
        self.assertEqual(self.store.replication_mode, "offline")
        self.assertEqual(self.store.load(), local_before)
        self.assertEqual(recorded_event_ids(self.store), [])

        self.store.set_replication_mode("centralized")
        self.store.set_replication_mode("iroh")
        self.assertEqual(self.store.active_iroh_room_id, room_id)
        self.assertEqual(
            self.store.load()["snapshot"]["canonicalTimer"]["id"],
            command["timerId"],
        )

        self.store.close()
        self.store = Store(self.path, iroh_secret_store=self.secrets)
        self.assertEqual(self.store.replication_mode, "iroh")
        self.assertEqual(recorded_event_ids(self.store), events)

    def test_selected_task_is_captured_and_survives_restart_and_deselection(self) -> None:
        task = task_from_title("Local room task")
        self.store.queue_task_operation("upsert", task, now_ms=999)
        room_id = self._create_open_room()

        self.store.set_selected_task_id(task["id"])

        loaded = self.store.load()
        self.assertEqual(loaded["settings"]["selectedTaskId"], task["id"])
        self.assertEqual(loaded["pendingSelectedTasks"], [])
        self.assertEqual(self._selected_for_a_joining_peer(room_id), task["id"])

        self.store.close()
        self.store = Store(self.path, iroh_secret_store=self.secrets)
        self.assertEqual(self.store.load()["settings"]["selectedTaskId"], task["id"])

        self.store.set_selected_task_id(None)
        self.assertIsNone(self._selected_for_a_joining_peer(room_id))
        self.assertIsNone(self.store.load()["settings"]["selectedTaskId"])

    def test_joined_room_and_room_switch_restore_selected_tasks(self) -> None:
        central_task = task_from_title("Central task")
        self.store.queue_task_operation("upsert", central_task, now_ms=1_000)
        self.store.set_selected_task_id(central_task["id"], now_ms=2_000)
        central_proof = self.store.delivery_proof()
        central_before = self.store.load()
        room_task = task_from_title("Room task")
        with self._second_store("host") as host:
            host.queue_task_operation("upsert", room_task, now_ms=1_000)
            host.set_selected_task_id(room_task["id"], now_ms=2_000)
            room_id = host.create_iroh_room(ROOM_SECRET)
            host.start_iroh_room_log()
            join_room(host, self.store, room_id, ROOM_SECRET)
        self.assertEqual(self.store.load()["settings"]["selectedTaskId"], room_task["id"])
        self.assertEqual(
            self.store.delivery_proof(),
            {domain: [] for domain in central_proof},
        )

        self.store.leave_iroh_room()
        self.assertEqual(self.store.load(), central_before)
        self.assertEqual(self.store.delivery_proof(), central_proof)
        self.store.set_replication_mode("iroh")
        self.assertEqual(self.store.load()["settings"]["selectedTaskId"], room_task["id"])
        self.assertEqual(
            self.store.delivery_proof(),
            {domain: [] for domain in central_proof},
        )

    def test_account_clear_preserves_room_selected_task_and_scrubs_return_workspace(self) -> None:
        for log_started in (True, False):
            with self.subTest(log_started=log_started):
                self._check_account_clear_in_a_room(log_started)
                self.store.close()
                self.path.unlink()
                self.store = Store(self.path, iroh_secret_store=self.secrets)

    def _check_account_clear_in_a_room(self, log_started: bool) -> None:
        central_task = task_from_title("Account task")
        self.store.queue_task_operation("upsert", central_task, now_ms=1_000)
        self.store.set_selected_task_id(central_task["id"], now_ms=2_000)
        snapshot = self.store.get_meta("snapshot")
        snapshot["user"] = {"id": "user-account"}
        self.store.set_meta("snapshot", snapshot)
        room_id = self.store.create_iroh_room(ROOM_SECRET)
        if log_started:
            self.store.start_iroh_room_log()
        room_task = task_from_title("Room-only task")
        self.store.queue_task_operation("upsert", room_task)
        self.store.set_selected_task_id(room_task["id"])

        self.store.reset_account_data()

        self.assertEqual(self.store.active_iroh_room_id, room_id)
        self.assertEqual(self.store.load()["settings"]["selectedTaskId"], room_task["id"])
        self.assertIsNone(self.store.load()["snapshot"]["user"])
        self.assertIn(room_task, self.store._projected_local_genesis()["tasks"])
        self.store.leave_iroh_room()
        self.assertIsNone(self.store.load()["settings"]["selectedTaskId"])
        self.assertEqual(self.store.load()["snapshot"]["tasks"], [])

    def _create_open_room(self) -> str:
        room_id = self.store.create_iroh_room(ROOM_SECRET, "Design desk")
        self.store.start_iroh_room_log()
        return room_id

    @contextmanager
    def _second_store(self, name: str) -> Iterator[Store]:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / name, iroh_secret_store=MemorySecretStore())
            try:
                yield store
            finally:
                store.close()

    def _selected_for_a_joining_peer(self, room_id: str) -> str | None:
        with self._second_store("joiner") as joiner:
            join_room(self.store, joiner, room_id, ROOM_SECRET)
            return joiner.load()["settings"]["selectedTaskId"]


if __name__ == "__main__":
    unittest.main()
