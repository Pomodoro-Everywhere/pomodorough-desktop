"""The selected phase follows sessions that end while the event log syncs."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from room_logs import exchange, join_room, recorded_event_ids, room_log
from test_iroh_storage import MemorySecretStore

from pomodorough.core import parse_timestamp_ms, task_from_title
from pomodorough.event_log_sync import CompactionPolicy
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store
from pomodorough.terminal import LocalTimer

START_MS = 1_786_000_000_000
SECRET = bytes(range(32))


@pytest.fixture(autouse=True)
def wall_clock() -> Iterator[Mock]:
    with patch("time.time", return_value=START_MS / 1000) as clock:
        yield clock


def _advance_to(now_ms: int) -> None:
    time.time.return_value = now_ms / 1000


@pytest.fixture
def stores(tmp_path: Path) -> Iterator[list[Store]]:
    core = SharedCore()
    opened = [
        Store(tmp_path / f"{name}.sqlite3", shared_core=core, iroh_secret_store=MemorySecretStore())
        for name in ("local", "peer")
    ]
    try:
        yield opened
    finally:
        for store in opened:
            store.close()


def _shared_room(local: Store, peer: Store) -> str:
    room_id = local.create_iroh_room(SECRET, now_ms=START_MS)
    local.start_iroh_room_log()
    join_room(local, peer, room_id, SECRET)
    return room_id


def _phase(store: Store) -> str:
    return store.load()["settings"]["selectedPhase"]


def _duration(store: Store, phase: str) -> int:
    return store.load()["settings"]["durationsMs"][phase]


def _timer(store: Store, now_ms: int) -> dict[str, Any] | None:
    state = store.load(projection=True)
    return store.projected_state(now_ms=now_ms, state=state).canonical_timer


def _start(store: Store, phase: str, now_ms: int) -> None:
    _advance_to(now_ms)
    durations = store.load()["settings"]["durationsMs"]
    store.set_selected_phase(phase)
    store.queue_command("start", None, phase, durations, now_ms=now_ms)


def _run_out(store: Store, phase: str, now_ms: int) -> int:
    """Starts a session and moves the clock to its end, with no tick yet."""
    _start(store, phase, now_ms)
    done_ms = now_ms + _duration(store, phase)
    _advance_to(done_ms)
    return done_ms


def _tick(store: Store, now_ms: int) -> None:
    """One terminal frame: it finishes a session that ran out."""
    controller = LocalTimer(store)
    controller.reload(now_ms=now_ms)
    controller.state(now_ms=now_ms, auto_finish=True)


def _press_finish(store: Store, phase: str, now_ms: int) -> None:
    _advance_to(now_ms)
    durations = store.load()["settings"]["durationsMs"]
    store.queue_command("finish", _timer(store, now_ms), phase, durations, now_ms=now_ms)


@pytest.mark.parametrize("auto_start", [False, True])
@pytest.mark.parametrize(
    ("phase", "following"),
    [("focus", "short_break"), ("short_break", "focus"), ("long_break", "focus")],
)
def test_a_session_that_runs_out_in_a_room_selects_the_next_phase(
    stores, phase, following, auto_start
) -> None:
    local, peer = stores
    room_id = _shared_room(local, peer)
    if auto_start:
        local.set_auto_start_breaks(True, now_ms=START_MS + 1)
    done_ms = _run_out(local, phase, START_MS + 1_000)

    _tick(local, done_ms)
    exchange(local, peer, room_id)

    assert _phase(local) == following
    if auto_start and phase == "focus":
        # The peer follows the break that is running.
        assert _timer(peer, done_ms)["phase"] == following
    else:
        assert _phase(peer) == following
    assert len(local.load()["snapshot"]["history"]) == 1


@pytest.mark.parametrize("before_tick", ["nothing", "sync", "edit"])
def test_only_the_device_that_started_a_focus_starts_its_break(stores, before_tick) -> None:
    local, peer = stores
    room_id = _shared_room(local, peer)
    local.set_auto_start_breaks(True, now_ms=START_MS + 1)
    done_ms = _run_out(local, "focus", START_MS + 1_000)
    exchange(local, peer, room_id)
    if before_tick == "sync":
        exchange(peer, local, room_id)
    elif before_tick == "edit":
        local.queue_task_operation("upsert", task_from_title("Read"), now_ms=done_ms)
    if before_tick != "nothing":
        assert _timer(local, done_ms - 1)["status"] == "running"

    _tick(peer, done_ms)
    assert not peer.process_auto_break(require_canonical=False, now_ms=done_ms + 2_000)
    _tick(local, done_ms)
    _tick(local, done_ms + 2_000)
    exchange(local, peer, room_id)

    for store in stores:
        timer = _timer(store, done_ms + 2_000)
        assert (timer["phase"], timer["status"]) == ("short_break", "running")
        assert _phase(store) == "short_break"


def test_a_focus_finished_late_and_its_break_ended_when_they_ran_out(stores) -> None:
    local, peer = stores
    room_id = _shared_room(local, peer)
    local.set_auto_start_breaks(True, now_ms=START_MS + 1)
    done_ms = _run_out(local, "focus", START_MS + 1_000)
    break_done_ms = done_ms + 1 + _duration(local, "short_break")
    opened_ms = done_ms + 3_600_000
    _advance_to(opened_ms)

    for seconds in range(3):
        _tick(local, opened_ms + seconds * 1_000)
    exchange(local, peer, room_id)

    for store in stores:
        history = store.load()["snapshot"]["history"]
        ended = [(row["phase"], parse_timestamp_ms(row["endedAt"])) for row in history]
        assert sorted(ended) == [("focus", done_ms), ("short_break", break_done_ms)]
        assert _phase(store) == "focus"


def test_the_window_starts_a_late_break_when_its_focus_ended(stores) -> None:
    local, peer = stores
    _shared_room(local, peer)
    local.set_auto_start_breaks(True, now_ms=START_MS + 1)
    done_ms = _run_out(local, "focus", START_MS + 1_000)
    break_done_ms = done_ms + 1 + _duration(local, "short_break")
    opened_ms = done_ms + 3_600_000

    # The window finishes the focus first and starts its break a moment later.
    _press_finish(local, "focus", opened_ms)
    _advance_to(opened_ms + 1_200)
    assert local.process_auto_break(require_canonical=False, now_ms=opened_ms + 1_200)

    history = local.load()["snapshot"]["history"]
    ended = [(row["phase"], parse_timestamp_ms(row["endedAt"])) for row in history]
    assert sorted(ended) == [("focus", done_ms), ("short_break", break_done_ms)]
    assert _phase(local) == "focus"


def test_a_log_compacted_after_the_end_keeps_the_own_focus_open(stores) -> None:
    local, peer = stores
    room_id = _shared_room(local, peer)
    local.set_auto_start_breaks(True, now_ms=START_MS + 1)
    done_ms = _run_out(local, "focus", START_MS + 1_000)
    later_ms = done_ms + 60_000
    _advance_to(later_ms)
    for title in ("Read", "Write", "Walk"):
        peer.queue_task_operation("upsert", task_from_title(title), now_ms=later_ms)
    exchange(peer, local, room_id)
    policy = CompactionPolicy(trigger_row_count=1, min_tail_events=1)
    assert room_log(local).maybe_compact_local(later_ms, policy)
    assert room_log(local).snapshot()["compactedAtMs"] > done_ms

    local._event_log_runtime.install_current_projection()

    assert _timer(local, done_ms - 1)["status"] == "running"
    _tick(local, later_ms)
    _tick(local, later_ms + 2_000)
    timer = _timer(local, later_ms + 2_000)
    assert (timer["phase"], timer["status"]) == ("short_break", "running")


def _sync_account(store: Store, now_ms: int, **changes: Any) -> None:
    """One page from a server that accepts everything this device sends."""
    request = store.v2_sync_payload()
    _log_epoch, last_seq = store._event_log_runtime.stream_cursor()
    events = [{**event, "seq": seq} for seq, event in enumerate(request["push"], start=last_seq + 1)]
    acks = [{"id": event["id"], "status": "accepted", "seq": event["seq"]} for event in events]
    page = {
        "logEpoch": 1, "baseSeq": last_seq, "headSeq": last_seq + len(events), "hasMore": False,
        "serverTimeMs": now_ms, "reset": False, "acks": acks, "events": events, **changes,
    }
    store.apply_v2_sync(page, request)


@patch("time.monotonic_ns", lambda: int(time.time() * 1_000_000_000))
def test_a_log_the_server_compacted_after_an_ended_late_break_keeps_it_ended(stores) -> None:
    store, _peer = stores
    store.begin_event_log_adoption(0, user={"id": "first"})
    _sync_account(store, START_MS)
    store.set_auto_start_breaks(True, now_ms=START_MS + 1)
    opened_ms = _run_out(store, "focus", START_MS + 1_000) + 3_600_000
    _advance_to(opened_ms)
    _tick(store, opened_ms)
    _tick(store, opened_ms + 2_000)
    shown = store.load()["snapshot"]["canonicalTimer"]
    assert (shown["phase"], shown["status"]) == ("short_break", "completed")
    _sync_account(store, opened_ms + 3_000)

    _sync_account(store, opened_ms + 4_000, compactedSeq=store._event_log_runtime.stream_cursor()[1])
    _tick(store, opened_ms + 5_000)

    assert recorded_event_ids(store) == []
    assert store.load()["snapshot"]["canonicalTimer"] == shown


@patch("time.monotonic_ns", lambda: int(time.time() * 1_000_000_000))
def test_a_log_the_server_compacted_after_the_end_leaves_the_own_focus_to_this_device(stores) -> None:
    store, _peer = stores
    store.begin_event_log_adoption(0, user={"id": "first"})
    _sync_account(store, START_MS)
    store.set_auto_start_breaks(True, now_ms=START_MS + 1)
    later_ms = _run_out(store, "focus", START_MS + 1_000) + 60_000
    _sync_account(store, START_MS + 2_000)
    _advance_to(later_ms)
    _log_epoch, last_seq = store._event_log_runtime.stream_cursor()
    edits = [
        {
            "id": f"edit-{number}", "deviceId": "peer", "originSeq": number, "seq": last_seq + number,
            "atMs": later_ms, "action": {"type": "pref.selectedTask", "taskId": None},
        }
        for number in (1, 2)
    ]
    _sync_account(store, later_ms, headSeq=last_seq + 2, events=edits)

    _sync_account(store, later_ms + 1_000, compactedSeq=last_seq + 1)

    assert store.load()["snapshot"]["canonicalTimer"]["status"] == "running"
    _tick(store, later_ms + 1_000)
    _tick(store, later_ms + 3_000)
    shown = store.load()["snapshot"]["canonicalTimer"]
    assert (shown["phase"], shown["status"]) == ("short_break", "running")
    assert [row["phase"] for row in store.load()["snapshot"]["history"]] == ["focus"]


def test_the_break_a_sync_started_first_is_not_started_again(stores) -> None:
    local, peer = stores
    room_id = _shared_room(local, peer)
    local.set_auto_start_breaks(True, now_ms=START_MS + 1)
    done_ms = _run_out(local, "focus", START_MS + 1_000)
    _tick(local, done_ms)
    _tick(local, done_ms + 2_000)
    recorded = recorded_event_ids(local)

    exchange(peer, local, room_id)
    _tick(local, done_ms + 3_000)

    assert recorded_event_ids(local) == recorded


def test_an_older_room_keeps_a_focus_that_ran_out_while_the_app_was_closed(stores) -> None:
    local, _peer = stores
    local.create_iroh_room(SECRET, now_ms=START_MS)
    local.set_auto_start_breaks(True, now_ms=START_MS + 1)
    _start(local, "focus", START_MS + 1_000)
    done_ms = START_MS + 1_000 + _duration(local, "focus")
    _advance_to(done_ms - 60_000)
    local.queue_task_operation("upsert", task_from_title("Read"), now_ms=done_ms - 60_000)
    _advance_to(done_ms)

    local.start_iroh_room_log()
    assert [task["title"] for task in local.load()["snapshot"]["tasks"]] == ["Read"]
    _tick(local, done_ms)
    _tick(local, done_ms + 2_000)

    timer = _timer(local, done_ms + 2_000)
    assert (timer["phase"], timer["status"]) == ("short_break", "running")
    assert [item["status"] for item in local.load()["snapshot"]["history"]] == ["completed"]


def test_an_older_room_keeps_a_finished_focus_finished(stores) -> None:
    local, _peer = stores
    local.create_iroh_room(SECRET, now_ms=START_MS)
    _start(local, "focus", START_MS + 1_000)
    _press_finish(local, "focus", START_MS + 61_000)

    local.start_iroh_room_log()
    _tick(local, START_MS + 62_000)

    assert recorded_event_ids(local) == []
    assert _timer(local, START_MS + 62_000) is None
    assert len(local.load()["snapshot"]["history"]) == 1


def test_joining_a_room_keeps_the_phase_of_an_older_session(stores) -> None:
    local, peer = stores
    room_id = local.create_iroh_room(SECRET, now_ms=START_MS)
    local.start_iroh_room_log()
    _start(local, "focus", START_MS + 1_000)
    _press_finish(local, "focus", START_MS + 2_000)

    join_room(local, peer, room_id, SECRET)

    assert _phase(peer) == "short_break"


class _AccountServer:
    """Numbers the pushed events and returns the ones a device has not seen."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def sync(self, store: Store) -> None:
        request = store.v2_sync_payload()
        first = len(self.events) + 1
        self.events += [{**event, "seq": seq} for seq, event in enumerate(request["push"], first)]
        pushed = self.events[first - 1:]
        store.apply_v2_sync({
            "logEpoch": 1, "baseSeq": request["afterSeq"], "headSeq": len(self.events), "hasMore": False,
            "serverTimeMs": int(time.time() * 1000), "reset": False,
            "acks": [{"id": e["id"], "status": "accepted", "seq": e["seq"]} for e in pushed],
            "events": [e for e in self.events if e["seq"] > request["afterSeq"]],
        }, request)


@pytest.fixture
def account(stores) -> _AccountServer:
    server = _AccountServer()
    for store in stores:
        store.begin_event_log_adoption(0, user={"id": "same-account"})
        server.sync(store)
        assert store.is_event_log_active()
    return server


def test_an_account_device_follows_a_finish_on_another_device(stores, account) -> None:
    local, peer = stores
    start_ms = START_MS + 1_000
    for following in ("short_break", "short_break", "short_break", "long_break"):
        for phase, expected in (("focus", following), (following, "focus")):
            _start(peer, phase, start_ms)
            _press_finish(peer, phase, start_ms + 1_000)
            account.sync(peer)
            account.sync(local)
            assert (_phase(peer), _phase(local)) == (expected, expected)
            start_ms += 5_000


def test_an_account_device_keeps_the_phase_its_user_chose(stores, account) -> None:
    local, peer = stores
    local.set_selected_phase("long_break")
    _start(peer, "focus", START_MS + 1_000)
    _press_finish(peer, "focus", START_MS + 2_000)

    account.sync(peer)
    account.sync(local)

    assert _phase(local) == "long_break"
