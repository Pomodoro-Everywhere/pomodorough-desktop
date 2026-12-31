"""A focus that another device replaced must not hold up later automatic breaks."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from test_immutable_reconcile_v2 import MemorySecretStore

from pomodorough.storage import Store

START = 1_786_000_000_000
SECRET = bytes(range(32))


@pytest.fixture
def pair():
    clock = patch("time.time", return_value=(START + 130_000) / 1_000)
    with clock, tempfile.TemporaryDirectory() as folder:
        stores = [
            Store(Path(folder) / f"{name}.sqlite3", iroh_secret_store=MemorySecretStore())
            for name in ("here", "there")
        ]
        here, there = stores
        here.set_auto_start_breaks(True, now_ms=START - 5)
        room = here.create_iroh_room(SECRET, now_ms=START)
        there.prepare_iroh_join(room, SECRET, None, "endpoint-a", "ticket-a")
        _send(here, there, room)
        there.activate_joined_iroh_room(room)
        yield here, there, room
        for store in stores:
            store.close()


def _send(source: Store, target: Store, room: str) -> None:
    entries = source.iroh_inventory(room, None, 256)[0]
    references = [{"domain": entry["domain"], "id": entry["id"]} for entry in entries]
    target.insert_remote_iroh_records(room, source.iroh_operations(room, references))


def _act(store: Store, action: str, now_ms: int) -> None:
    timer = None if action == "start" else _current(store)
    durations = store.load()["settings"]["durationsMs"]
    store.queue_command(action, timer, "focus", durations, now_ms=now_ms)


def _current(store: Store) -> dict:
    return store.load(projection=True)["snapshot"]["canonicalTimer"]


@pytest.mark.parametrize("arrives_before_the_finish", [True, False])
def test_replaced_focus_does_not_block_the_next_break(
    pair, arrives_before_the_finish: bool
) -> None:
    here, there, room = pair
    _act(here, "start", START + 1_000)
    replaced = _current(here)
    _act(there, "start", START + 60_000)
    durations = here.load()["settings"]["durationsMs"]
    if arrives_before_the_finish:
        _send(there, here, room)
    here.queue_command("finish", replaced, "focus", durations, now_ms=START + 120_000)
    if not arrives_before_the_finish:
        _send(there, here, room)

    assert here.process_auto_break(require_canonical=False, now_ms=START + 121_200) == []
    assert _current(here)["status"] == "running"
    assert not here.has_pending_auto_break()

    _act(here, "cancel", START + 180_000)
    _act(here, "clear", START + 181_000)
    _act(here, "start", START + 190_000)
    _act(here, "finish", START + 250_000)
    started = here.process_auto_break(require_canonical=False, now_ms=START + 251_200)

    assert [(command["type"], command["phase"]) for command in started] == [
        ("start", "short_break")
    ]
