"""Databases from versions that kept a room's operations as records."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

import pytest
from room_logs import join_room, recorded_event_ids
from test_iroh_storage import MemorySecretStore

from pomodorough.core import task_from_title
from pomodorough.storage import Store

OLD_ROOM_TABLES = """
    ALTER TABLE iroh_rooms ADD COLUMN conflict TEXT;
    CREATE TABLE iroh_records (
        room_id TEXT NOT NULL REFERENCES iroh_rooms(room_id) ON DELETE CASCADE,
        domain TEXT NOT NULL,
        operation_id TEXT NOT NULL,
        device_id TEXT NOT NULL,
        digest TEXT NOT NULL,
        record TEXT NOT NULL,
        PRIMARY KEY(room_id, domain, operation_id)
    );
    CREATE TABLE iroh_conflicts (
        room_id TEXT NOT NULL REFERENCES iroh_rooms(room_id) ON DELETE CASCADE,
        domain TEXT NOT NULL,
        operation_id TEXT NOT NULL,
        local_digest TEXT NOT NULL,
        received_digest TEXT NOT NULL,
        received_record TEXT,
        detected_at_ms INTEGER NOT NULL,
        PRIMARY KEY(room_id, domain, operation_id, received_digest)
    );
    CREATE INDEX iroh_records_inventory ON iroh_records(room_id, domain, operation_id);
"""


class Profile:
    """One device's database file and its secrets, across app starts."""

    def __init__(self, directory: Path, name: str = "device") -> None:
        self.path = directory / f"{name}.sqlite3"
        self.secrets = MemorySecretStore()

    def open(self) -> closing[Store]:
        return closing(Store(self.path, iroh_secret_store=self.secrets))


@pytest.fixture
def profile(tmp_path: Path) -> Profile:
    return Profile(tmp_path)


def _secret(seed: int) -> bytes:
    return bytes([seed]) * 32


def _old_room(store: Store, seed: int, title: str) -> str:
    """A room with one task in its saved state and no event log."""
    room_id = store.create_iroh_room(_secret(seed), now_ms=seed)
    store.queue_task_operation("upsert", task_from_title(title))
    return room_id


def _write_records(store: Store, *room_ids: str) -> None:
    """Leaves the file as an older version did, with records for the rooms."""
    store.connection.commit()
    store.connection.executescript(OLD_ROOM_TABLES)
    store.connection.executemany(
        "INSERT INTO iroh_records VALUES (?, 'genesis', 'genesis', 'device', 'digest', '{}')",
        [(room_id,) for room_id in room_ids],
    )
    store.connection.commit()


def _titles(store: Store) -> list[str]:
    return [task["title"] for task in store.projected_state().tasks]


def _tables(store: Store) -> set[str]:
    return {
        row["name"]
        for row in store.connection.execute("SELECT name FROM sqlite_master")
    }


def _saved_workspace(store: Store, room_id: str) -> str:
    return store.connection.execute(
        "SELECT workspace FROM iroh_rooms WHERE room_id = ?", (room_id,)
    ).fetchone()["workspace"]


def test_open_room_keeps_its_state_and_loses_its_records(profile: Profile) -> None:
    with profile.open() as store:
        room_id = _old_room(store, 1, "Room task")
        # The open room counts as saved even without a genesis record.
        _write_records(store)
    with profile.open() as store:
        assert not {"iroh_records", "iroh_conflicts", "iroh_records_inventory"} & _tables(store)
        assert store.active_iroh_room_id == room_id
        assert _titles(store) == ["Room task"]
        store.start_iroh_room_log()
        assert _titles(store) == ["Room task"]
        assert _saved_workspace(store, room_id) != ""
    with profile.open() as store:
        assert _titles(store) == ["Room task"]


def test_closed_room_with_a_conflict_opens_again(profile: Profile) -> None:
    with profile.open() as store:
        room_id = _old_room(store, 1, "Room task")
        store.set_replication_mode("offline")
        _write_records(store, room_id)
        store.connection.execute("UPDATE iroh_rooms SET conflict = '{}'")
        store.connection.execute(
            "INSERT INTO iroh_conflicts VALUES (?, 'task', 'op', 'a', 'b', NULL, 1)",
            (room_id,),
        )
        store.connection.commit()
    with profile.open() as store:
        assert _titles(store) == []
        store.set_replication_mode("iroh")
        store.start_iroh_room_log()
        assert store.active_iroh_room_id == room_id
        assert _titles(store) == ["Room task"]


def test_join_that_never_opened_its_room_is_not_offered(profile: Profile) -> None:
    with profile.open() as store:
        opened = _old_room(store, 1, "Room task")
        store.set_replication_mode("offline")
        unopened = store.create_iroh_room(_secret(2), now_ms=2)
        store.set_replication_mode("offline")
        _write_records(store, opened)
    with profile.open() as store:
        assert _saved_workspace(store, unopened) == ""
        # The newer room has no state, so the older one is the room to open.
        store.set_replication_mode("iroh")
        assert store.active_iroh_room_id == opened


def test_only_an_unopened_join_leaves_no_room_to_open(profile: Profile) -> None:
    with profile.open() as store:
        store.create_iroh_room(_secret(2))
        store.set_replication_mode("offline")
        _write_records(store)
    with profile.open() as store, pytest.raises(ValueError, match="before selecting"):
        store.set_replication_mode("iroh")


def test_closed_room_with_its_own_log_needs_no_genesis_record(profile: Profile) -> None:
    with profile.open() as store:
        room_id = _old_room(store, 1, "Room task")
        store.start_iroh_room_log()
        events = recorded_event_ids(store)
        store.set_replication_mode("offline")
        _write_records(store)
    with profile.open() as store:
        store.set_replication_mode("iroh")
        assert store.active_iroh_room_id == room_id
        assert _titles(store) == ["Room task"]
        assert recorded_event_ids(store) == events


@pytest.fixture
def host(tmp_path: Path):
    """Another device with an open room that holds one task."""
    with Profile(tmp_path, "host").open() as store:
        _old_room(store, 7, "Host task")
        store.start_iroh_room_log()
        yield store


def test_joined_room_starts_with_the_peer_state_only(profile: Profile, host: Store) -> None:
    with profile.open() as store:
        store.queue_task_operation("upsert", task_from_title("Own task"))
        join_room(host, store, host.active_iroh_room_id, _secret(7))
        assert _titles(store) == ["Host task"]
        store.leave_iroh_room()
        assert _titles(store) == ["Own task"]


def test_join_from_inside_a_room_returns_to_the_own_board(
    profile: Profile, host: Store
) -> None:
    with profile.open() as store:
        store.queue_task_operation("upsert", task_from_title("Own task"))
        first = _old_room(store, 1, "First room task")
        store.start_iroh_room_log()
        join_room(host, store, host.active_iroh_room_id, _secret(7))
        assert _titles(store) == ["Host task"]
        store.leave_iroh_room()
        assert _titles(store) == ["Own task"]
        assert store.iroh_room(first) is not None


def test_joining_a_saved_room_again_keeps_its_unsent_edits(
    profile: Profile, host: Store
) -> None:
    room_id = host.active_iroh_room_id
    with profile.open() as store:
        join_room(host, store, room_id, _secret(7))
        store.queue_task_operation("upsert", task_from_title("Unsent task"))
        store.set_replication_mode("offline")
        join_room(host, store, room_id, _secret(7))
        assert sorted(_titles(store)) == ["Host task", "Unsent task"]
