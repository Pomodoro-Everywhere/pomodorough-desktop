"""Skip after a finished timer clears that timer for every replica.

A Skip on an ended timer used to change only the local phase, so other devices
in the room kept showing the finished timer and stayed on the break.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon
from test_ui import FakeCloud, MemorySecretStore

from pomodorough.shared_core import SharedCore, SharedCoreError
from pomodorough.storage import Store
from pomodorough.storage_completion import presented_timer
from pomodorough.terminal import InvalidAction, LocalTimer
from pomodorough.ui import MainWindow

START_MS = 1_786_000_000_000
FOCUS_MS = 25 * 60_000
DONE_MS = START_MS + FOCUS_MS
SECRET = bytes(range(32))


@pytest.fixture(scope="module")
def core() -> SharedCore:
    return SharedCore()


@pytest.fixture(autouse=True)
def wall_clock() -> Iterator[Mock]:
    with patch("time.time", return_value=START_MS / 1000) as clock:
        yield clock


def _advance_to(now_ms: int) -> None:
    time.time.return_value = now_ms / 1000


@pytest.fixture
def stores(tmp_path: Path, core: SharedCore) -> Iterator[list[Store]]:
    opened = [
        Store(
            tmp_path / f"{name}.sqlite3",
            shared_core=core,
            iroh_secret_store=MemorySecretStore(),
        )
        for name in ("skipping", "receiving")
    ]
    try:
        yield opened
    finally:
        for store in opened:
            store.close()


def _exchange(source: Store, target: Store, room_id: str) -> None:
    entries = source.iroh_inventory(room_id, None, 256)[0]
    references = [{"domain": entry["domain"], "id": entry["id"]} for entry in entries]
    digests = {(entry["domain"], entry["id"]): entry["digest"] for entry in entries}
    target.insert_remote_iroh_records(
        room_id, source.iroh_operations(room_id, references), digests
    )


def _start(store: Store, phase: str = "focus", now_ms: int = START_MS) -> None:
    store.set_selected_phase(phase)
    store.queue_command(
        "start", None, phase, store.load()["settings"]["durationsMs"], now_ms=now_ms
    )


def _queue_finish(store: Store, now_ms: int) -> None:
    store.queue_command(
        "finish",
        _timer(store, now_ms),
        "focus",
        store.load()["settings"]["durationsMs"],
        now_ms=now_ms,
    )


def _finish(store: Store) -> None:
    now_ms = DONE_MS - 60_000
    _advance_to(now_ms)
    _queue_finish(store, now_ms)
    _advance_to(DONE_MS)


def _room_with_finished_focus(stores: list[Store]) -> str:
    skipping, receiving = stores
    room_id = skipping.create_iroh_room(SECRET, now_ms=START_MS)
    receiving.prepare_iroh_join(room_id, SECRET, None, "endpoint-a", "ticket-a")
    _start(skipping)
    _exchange(skipping, receiving, room_id)
    receiving.activate_joined_iroh_room(room_id)
    _advance_to(DONE_MS)
    for store in stores:
        assert store.project_iroh_expiry(DONE_MS)
        assert _phase(store) == "short_break"
        assert _timer(store)["status"] == "completed"
    return room_id


def _phase(store: Store) -> str:
    return store.load()["settings"]["selectedPhase"]


def _timer(store: Store, now_ms: int = DONE_MS) -> dict | None:
    """The timer the board shows, as the main window reads it."""
    state = store.load(projection=True)
    return presented_timer(
        store.timer_action_projection(state, now_ms),
        state["snapshot"],
        state["projectionPending"],
    )


def _skip(store: Store) -> bool:
    return store.skip_phase(
        _phase(store), (_timer(store) or {}).get("id"), DONE_MS
    )


def test_skip_after_a_finished_focus_reaches_the_other_device(stores) -> None:
    skipping, receiving = stores
    room_id = _room_with_finished_focus(stores)

    assert _skip(skipping) is True
    assert _phase(skipping) == "focus"
    assert _timer(skipping) is None

    _exchange(skipping, receiving, room_id)
    assert _timer(receiving) is None
    assert _phase(receiving) == "focus"
    assert len(receiving.load()["snapshot"]["history"]) == 1


def test_a_received_skip_keeps_the_phase_the_user_chose(stores) -> None:
    skipping, receiving = stores
    room_id = _room_with_finished_focus(stores)
    receiving.set_selected_phase("long_break")

    _skip(skipping)
    _exchange(skipping, receiving, room_id)

    assert _timer(receiving) is None
    assert _phase(receiving) == "long_break"


def test_a_received_skip_restores_the_phase_after_a_local_finish(stores) -> None:
    skipping, receiving = stores
    room_id = skipping.create_iroh_room(SECRET, now_ms=START_MS)
    receiving.prepare_iroh_join(room_id, SECRET, None, "endpoint-a", "ticket-a")
    _exchange(skipping, receiving, room_id)
    receiving.activate_joined_iroh_room(room_id)
    _start(receiving)
    _finish(receiving)
    assert _phase(receiving) == "short_break"
    _exchange(receiving, skipping, room_id)
    skipping.set_selected_phase("short_break")

    assert _skip(skipping) is True
    _exchange(skipping, receiving, room_id)

    assert _timer(receiving) is None
    assert _phase(receiving) == "focus"


def test_skip_on_an_idle_board_stays_local(stores) -> None:
    store = stores[0]

    assert _skip(store) is False

    assert _phase(store) == "short_break"
    assert store.load()["pending"] == []


def test_skip_button_on_an_idle_board_moves_to_the_break(stores, window) -> None:
    window.today_screen.skip_requested.emit()

    assert window._selected_phase() == _phase(stores[0]) == "short_break"
    assert stores[0].load()["pending"] == []


def test_skip_queues_one_clear_with_the_phase_change(stores) -> None:
    store = stores[0]
    _start(store)
    _finish(store)
    timer = _timer(store)

    assert _skip(store) is True

    assert [row["type"] for row in store.load()["pending"]] == ["start", "finish", "clear"]
    assert store.load()["pending"][-1]["timerId"] == timer["id"]
    assert _phase(store) == "focus"


def test_skip_of_a_timer_no_longer_on_the_board_changes_nothing(stores) -> None:
    store = stores[0]
    _room_with_finished_focus(stores)
    timer_id = _timer(store)["id"]
    _skip(store)

    assert store.skip_phase(_phase(store), timer_id, DONE_MS) is False

    assert _phase(store) == "focus"


def test_a_failed_clear_rolls_back_the_finish_and_the_phase(stores) -> None:
    store = stores[0]
    _room_with_finished_focus(stores)
    version = store.get_meta("selectedPhaseVersion", 0)
    pending = store.load()["pending"]
    persist = store._persist_timer_command
    attempted = []

    def fail_on_clear(command_type: str, *args, **kwargs) -> dict:
        attempted.append((command_type, _phase(store)))
        if command_type == "clear":
            raise ValueError("full")
        return persist(command_type, *args, **kwargs)

    with (
        patch.object(store, "_persist_timer_command", side_effect=fail_on_clear),
        pytest.raises(ValueError, match="full"),
    ):
        _skip(store)

    assert attempted == [("finish", "short_break"), ("clear", "focus")]
    assert _phase(store) == "short_break"
    assert store.get_meta("selectedPhaseVersion", 0) == version
    assert store.load()["pending"] == pending
    assert _timer(store)["status"] == "completed"


def test_skip_cancels_the_waiting_automatic_break(stores) -> None:
    store = stores[0]
    store.set_auto_start_breaks(True, now_ms=START_MS - 1)
    _start(store)
    _finish(store)

    assert _skip(store) is True

    assert not store.process_auto_break(now_ms=DONE_MS + 2_000, require_canonical=False)
    assert _timer(store) is None


def test_terminal_skip_clears_the_finished_timer(stores) -> None:
    store = stores[0]
    _room_with_finished_focus(stores)
    controller = LocalTimer(store)
    controller.reload(now_ms=DONE_MS)

    controller._skip_typed_phase(DONE_MS)

    assert _timer(store) is None
    assert controller.selected_phase == "focus"
    assert controller.current_timer()["status"] == "idle"


def test_terminal_skip_works_with_automatic_breaks_on(stores) -> None:
    store = stores[0]
    store.set_auto_start_breaks(True, now_ms=START_MS - 1)
    _start(store)
    _advance_to(DONE_MS)
    controller = LocalTimer(store)
    controller.reload(now_ms=DONE_MS)
    assert controller.selected_phase == "focus"

    controller._skip_typed_phase(DONE_MS)

    assert controller.selected_phase == "short_break"
    assert _timer(store)["lastIntent"]["type"] == "finish"


def _replace_timer(peer: Store, other: Store, room_id: str) -> str:
    """The peer skips the finished timer, starts another, and tells ``other``."""
    _skip(peer)
    _start(peer, now_ms=DONE_MS + 1_000)
    _advance_to(DONE_MS + 2_000)
    _exchange(peer, other, room_id)
    return _timer(peer, DONE_MS + 2_000)["id"]


def test_terminal_skip_leaves_a_newer_running_timer_alone(stores) -> None:
    pressing, peer = stores
    room_id = _join_with_running_focus(stores)
    _advance_to(DONE_MS)
    controller = LocalTimer(pressing)
    controller.reload(now_ms=DONE_MS)
    newer_id = _replace_timer(peer, pressing, room_id)

    with pytest.raises(InvalidAction):
        controller._skip_typed_phase(DONE_MS + 2_000)

    running = _timer(pressing, DONE_MS + 2_000)
    assert (running["id"], running["status"]) == (newer_id, "running")


@pytest.fixture
def window(stores) -> Iterator[MainWindow]:
    app = QApplication.instance() or QApplication([])
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(
            stores[0], FakeCloud(authenticated=False), QIcon(), locale="en"
        )
    window.tick_timer.stop()
    window.sync_timer.stop()
    try:
        yield window
    finally:
        window.quitting = True
        window.shutdown()
        window.close()
        window.deleteLater()
        app.processEvents()


def test_skip_button_clears_the_finished_timer_and_syncs(stores, window) -> None:
    _room_with_finished_focus(stores)
    window._load_state()
    window._render()

    synced_phases = []
    with patch.object(
        window, "_sync", side_effect=lambda: synced_phases.append(_phase(stores[0]))
    ):
        window.today_screen.skip_requested.emit()

    assert synced_phases[-1] == "focus"
    assert window.timer is None
    assert window._selected_phase() == "focus"


def _join_with_running_focus(stores: list[Store]) -> str:
    skipping, peer = stores
    room_id = peer.create_iroh_room(SECRET, now_ms=START_MS)
    skipping.prepare_iroh_join(room_id, SECRET, None, "endpoint-a", "ticket-a")
    _start(peer)
    _exchange(peer, skipping, room_id)
    skipping.activate_joined_iroh_room(room_id)
    return room_id


def test_skip_button_into_the_break_leaves_the_peer_on_its_break(
    stores, window
) -> None:
    skipping, peer = stores
    room_id = _join_with_running_focus(stores)
    _finish(peer)
    _exchange(peer, skipping, room_id)
    skipping.set_selected_phase("focus")
    window._load_state()
    window._render()
    assert (window._selected_phase(), _phase(peer)) == ("focus", "short_break")

    window.today_screen.skip_requested.emit()
    _exchange(skipping, peer, room_id)

    assert _phase(skipping) == _phase(peer) == "short_break"
    assert _timer(peer)["status"] == "completed"


def test_skip_button_goes_where_its_label_says_after_natural_expiry(
    stores, window
) -> None:
    skipping, peer = stores
    room_id = _room_with_finished_focus(stores)
    window._load_state()
    window._select_phase("focus")

    window.today_screen.skip_requested.emit()
    _exchange(skipping, peer, room_id)

    assert window._selected_phase() == _phase(skipping) == "short_break"
    assert _phase(peer) == "short_break"


def test_skip_button_follows_the_window_clock_after_the_system_clock_moves_back(
    stores, window
) -> None:
    skipping, peer = stores
    room_id = _join_with_running_focus(stores)
    started_ms = time.monotonic_ns() // 1_000_000
    with patch("time.monotonic_ns", return_value=started_ms * 1_000_000) as monotonic:
        window._load_state()
        window._render()
        monotonic.return_value = (started_ms + FOCUS_MS) * 1_000_000
        _advance_to(START_MS - 60 * 60_000)
        window._load_state()
        window._render()
        assert window.timer["status"] == "completed"

        with patch.object(window, "_show_failure") as failure:
            window.today_screen.skip_requested.emit()
        failure.assert_not_called()
        _exchange(skipping, peer, room_id)

    assert window._selected_phase() == _phase(skipping) == "short_break"
    assert _timer(peer)["status"] == "completed"


def test_terminal_skip_follows_its_clock_after_the_system_clock_moves_back(
    stores,
) -> None:
    skipping, peer = stores
    room_id = _join_with_running_focus(stores)
    started_ms = time.monotonic_ns() // 1_000_000
    with patch("time.monotonic_ns", return_value=started_ms * 1_000_000) as monotonic:
        controller = LocalTimer(skipping)
        controller.reload()
        monotonic.return_value = (started_ms + FOCUS_MS) * 1_000_000
        _advance_to(START_MS - 60 * 60_000)
        controller.reload()
        assert controller.timer["status"] == "completed"

        controller._skip_typed_phase(None)
        _exchange(skipping, peer, room_id)

    assert controller.selected_phase == _phase(skipping) == "short_break"
    assert _timer(peer)["status"] == "completed"


def test_terminal_skip_into_the_break_leaves_the_peer_on_its_break(stores) -> None:
    skipping, peer = stores
    room_id = _join_with_running_focus(stores)
    _finish(peer)
    _exchange(peer, skipping, room_id)
    skipping.set_selected_phase("focus")
    controller = LocalTimer(skipping)
    controller.reload(now_ms=DONE_MS)
    assert controller.selected_phase == "focus"

    controller._skip_typed_phase(DONE_MS)
    _exchange(skipping, peer, room_id)

    assert controller.selected_phase == _phase(peer) == "short_break"


@pytest.mark.parametrize("finished_early", [True, False])
def test_skip_button_ignores_a_timer_the_peer_already_skipped(
    stores, window, finished_early
) -> None:
    pressing, peer = stores
    room_id = _room_with_finished_focus(stores)
    if finished_early:
        _queue_finish(pressing, DONE_MS)
        _exchange(pressing, peer, room_id)
    window._load_state()
    window._render()
    _skip(peer)
    _exchange(peer, pressing, room_id)
    assert window._selected_phase() == "short_break"
    records = pressing.iroh_inventory(room_id, None, 256)[0]

    with patch.object(window, "_show_failure") as failure:
        window.today_screen.skip_requested.emit()

    failure.assert_not_called()
    assert _phase(pressing) == _phase(peer) == "focus"
    assert window._selected_phase() == "focus"
    assert window.timer is None
    assert pressing.iroh_inventory(room_id, None, 256)[0] == records


def test_skip_button_with_a_stale_view_does_not_bring_the_timer_back(
    stores, window
) -> None:
    pressing, peer = stores
    room_id = _room_with_finished_focus(stores)
    window._load_state()
    window._render()
    _skip(peer)
    _exchange(peer, pressing, room_id)
    records = pressing.iroh_inventory(room_id, None, 256)[0]

    with patch.object(window, "_load_state"):
        window.today_screen.skip_requested.emit()

    assert pressing.iroh_inventory(room_id, None, 256)[0] == records


def test_retrying_a_failed_skip_leaves_a_newer_timer_alone(stores, window) -> None:
    pressing, peer = stores
    room_id = _room_with_finished_focus(stores)
    window._load_state()
    window._render()
    with (
        patch.object(pressing, "skip_phase", side_effect=SharedCoreError("broken")),
        patch.object(window, "_show_failure") as failure,
        patch("pomodorough.timer_interaction_controller.capture_exception"),
    ):
        window.today_screen.skip_requested.emit()
    newer_id = _replace_timer(peer, pressing, room_id)
    _queue_finish(peer, DONE_MS + 2_000)
    _exchange(peer, pressing, room_id)
    window._load_state()

    window._apply_outcome(failure.call_args.args[0].retry())

    assert _timer(pressing, DONE_MS + 2_000)["id"] == newer_id


def test_a_failed_skip_still_follows_the_peer(stores, window) -> None:
    pressing, peer = stores
    room_id = _room_with_finished_focus(stores)
    window._load_state()
    window._render()
    with (
        patch.object(pressing, "skip_phase", side_effect=SharedCoreError("broken")),
        patch.object(window, "_show_failure"),
        patch("pomodorough.timer_interaction_controller.capture_exception"),
    ):
        window.today_screen.skip_requested.emit()
    _exchange(pressing, peer, room_id)

    _skip(peer)
    _exchange(peer, pressing, room_id)

    assert _timer(pressing) is None
    assert _phase(pressing) == _phase(peer) == "focus"


def test_terminal_skip_ignores_a_timer_the_peer_already_skipped(stores) -> None:
    pressing, peer = stores
    room_id = _room_with_finished_focus(stores)
    controller = LocalTimer(pressing)
    controller.reload(now_ms=DONE_MS)
    _skip(peer)
    _exchange(peer, pressing, room_id)
    records = pressing.iroh_inventory(room_id, None, 256)[0]

    controller._skip_typed_phase(DONE_MS)

    assert pressing.iroh_inventory(room_id, None, 256)[0] == records
    assert controller.selected_phase == "focus"
    assert controller.current_timer()["status"] == "idle"


def test_skip_button_reports_a_storage_failure(stores, window) -> None:
    _room_with_finished_focus(stores)
    window._load_state()
    window._render()

    with (
        patch.object(stores[0], "skip_phase", side_effect=SharedCoreError("broken")),
        patch.object(window, "_show_failure") as failure,
        patch("pomodorough.timer_interaction_controller.capture_exception") as captured,
    ):
        window.today_screen.skip_requested.emit()

    captured.assert_called_once()
    failure.assert_called_once()
    assert window._selected_phase() == "short_break"


def _peer_finishes_focus(stores: list[Store]) -> str:
    receiving, peer = stores
    room_id = _join_with_running_focus(stores)
    _finish(peer)
    assert (_phase(receiving), _phase(peer)) == ("focus", "short_break")
    return room_id


def test_a_skip_undoes_the_advance_a_peer_finish_made(stores) -> None:
    receiving, peer = stores
    room_id = _peer_finishes_focus(stores)
    _exchange(peer, receiving, room_id)
    assert _phase(receiving) == "short_break"

    _skip(peer)
    _exchange(peer, receiving, room_id)

    assert _timer(receiving) is None
    assert _phase(receiving) == _phase(peer) == "focus"


def test_a_finish_and_its_skip_in_one_exchange_leave_focus_selected(stores) -> None:
    receiving, peer = stores
    room_id = _peer_finishes_focus(stores)

    _skip(peer)
    _exchange(peer, receiving, room_id)

    assert _timer(receiving) is None
    assert _phase(receiving) == _phase(peer) == "focus"
    assert len(receiving.load()["snapshot"]["history"]) == 1
