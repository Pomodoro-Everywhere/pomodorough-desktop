from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from pomodorough.iroh_protocol import ImmutableConflict, record_digest
from pomodorough.storage import Store
from room_records import room_operations


class MemorySecretStore:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def load(self, key: str) -> bytes | None:
        return self.values.get(key)

    def save(self, key: str, value: bytes) -> None:
        self.values[key] = value

    def delete(self, key: str) -> None:
        self.values.pop(key, None)


class IrohRecordPersistenceContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        path = Path(self.temporary.name) / "state.sqlite3"
        self.store = Store(path, iroh_secret_store=MemorySecretStore())
        self.room_id = self.store.create_iroh_room(bytes(range(32)))
        self.command = self.store.queue_command(
            "start",
            None,
            "focus",
            self.store.load()["settings"]["durationsMs"],
            now_ms=1_786_000_000_000,
        )

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def test_advertised_digest_mismatch_is_rejected_before_insertion(self) -> None:
        record = room_operations(self.store, self.room_id, [{"domain": "timer", "id": self.command["id"]}]
        )[0]
        before = self.store.iroh_room(self.room_id)["operationCount"]

        with self.assertRaisesRegex(ValueError, "advertised inventory digests"):
            self.store.insert_remote_iroh_records(
                self.room_id,
                [record],
                {("timer", self.command["id"]): "0" * 64},
            )

        self.assertEqual(self.store.iroh_room(self.room_id)["operationCount"], before)

    def test_changed_record_persists_evidence_and_blocks_replication(self) -> None:
        reference = {"domain": "timer", "id": self.command["id"]}
        original = room_operations(self.store, self.room_id, [reference])[0]
        changed = copy.deepcopy(original)
        changed["operation"]["plannedDurationMs"] += 60_000

        with self.assertRaisesRegex(ImmutableConflict, "different immutable payloads"):
            self.store.insert_remote_iroh_records(self.room_id, [changed])

        conflict = self.store.iroh_room(self.room_id)["conflict"]
        self.assertEqual(conflict["id"], self.command["id"])
        self.assertEqual(conflict["receivedDigest"], record_digest(changed))
        self.assertEqual(
            room_operations(self.store, self.room_id, [reference]), [original]
        )
        with self.assertRaisesRegex(ImmutableConflict, "requires repair"):
            self.store.insert_remote_iroh_records(self.room_id, [original])

    def test_timer_device_sequence_cannot_be_reused_by_another_operation(self) -> None:
        reference = {"domain": "timer", "id": self.command["id"]}
        conflicting = copy.deepcopy(
            room_operations(self.store, self.room_id, [reference])[0]
        )
        conflicting["operation"]["id"] = "command-conflicting-sequence"
        conflicting["operation"]["timerId"] = "timer-conflicting-sequence"
        before = self.store.iroh_room(self.room_id)["operationCount"]

        with self.assertRaisesRegex(ValueError, "reuses a device sequence"):
            self.store.insert_remote_iroh_records(self.room_id, [conflicting])

        self.assertEqual(self.store.iroh_room(self.room_id)["operationCount"], before)

    def test_duplicate_batch_and_unknown_room_are_atomic_rejections(self) -> None:
        record = room_operations(self.store, self.room_id, [{"domain": "timer", "id": self.command["id"]}]
        )[0]
        before = self.store.iroh_room(self.room_id)["operationCount"]

        with self.assertRaisesRegex(ValueError, "duplicate references"):
            self.store.insert_remote_iroh_records(self.room_id, [record, record])
        with self.assertRaisesRegex(ValueError, "room does not exist"):
            self.store._iroh_record_storage.insert_locked("unknown-room", [])

        self.assertEqual(self.store.iroh_room(self.room_id)["operationCount"], before)


if __name__ == "__main__":
    unittest.main()
