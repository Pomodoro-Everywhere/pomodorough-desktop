"""A focus that another device replaced must not hold up later automatic breaks."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from room_logs import exchange, join_room
from test_immutable_reconcile_v2 import MemorySecretStore

from pomodorough.storage import Store

START = 1_786_000_000_000
SECRET = bytes(range(32))
_clock = [START]


def _at(now_ms: int) -> int:
    """Moves the wall clock, which dates room events, to the time of an action."""
    _clock[0] = now_ms
    return now_ms


@pytest.fixture
def pair():
    _at(START)
    with patch("time.time", side_effect=lambda: _clock[0] / 1_000), tempfile.TemporaryDirectory() as folder:
        stores = [
            Store(Path(folder) / f"{name}.sqlite3", iroh_secret_store=MemorySecretStore())
            for name in ("here", "there")
        ]
        here, there = stores
        here.set_auto_start_breaks(True, now_ms=START - 5)
        room = here.create_iroh_room(SECRET, now_ms=START)
        here.start_iroh_room_log()
        join_room(here, there, room, SECRET)
        yield here, there, room
        for store in stores:
            store.close()


def _act(store: Store, action: str, now_ms: int) -> None:
    timer = None if action == "start" else _current(store)
    durations = store.load()["settings"]["durationsMs"]
    store.queue_command(action, timer, "focus", durations, now_ms=_at(now_ms))


def _current(store: Store) -> dict:
    return store.load(projection=True)["snapshot"]["canonicalTimer"]


def _statuses(store: Store) -> dict[str, str]:
    history = store.load(projection=True)["snapshot"]["history"]
    return {row["timerId"]: row["status"] for row in history}


def _started_by(store: Store, now_ms: int) -> list[tuple[str, str]]:
    started = store.process_auto_break(require_canonical=False, now_ms=_at(now_ms))
    return [(command["type"], command["phase"]) for command in started]


@pytest.mark.parametrize("arrives_before_the_finish", [True, False])
def test_replaced_focus_does_not_block_the_next_break(
    pair, arrives_before_the_finish: bool
) -> None:
    here, there, room = pair
    _act(here, "start", START + 1_000)
    replaced = _current(here)
    _act(there, "start", START + 60_000)
    running = _current(there)
    durations = here.load()["settings"]["durationsMs"]
    if arrives_before_the_finish:
        exchange(there, here, room)
    here.queue_command("finish", replaced, "focus", durations, now_ms=_at(START + 120_000))
    if not arrives_before_the_finish:
        exchange(there, here, room)

    # The focus that replaced it still runs, so the finish neither takes over nor starts a break.
    assert _started_by(here, START + 121_200) == []
    assert (_current(here)["id"], _current(here)["status"]) == (running["id"], "running")
    assert _statuses(here) == {replaced["id"]: "completed"}
    assert not here.has_pending_auto_break()

    _act(here, "cancel", START + 180_000)
    _act(here, "clear", START + 181_000)
    _act(here, "start", START + 190_000)
    _act(here, "finish", START + 250_000)

    assert _started_by(here, START + 251_200) == [("start", "short_break")]
    exchange(here, there, room)
    assert _current(there)["id"] == _current(here)["id"]
