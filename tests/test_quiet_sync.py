"""Quiet sync (DESIGN 4): healthy sync says nothing; five cases ask the user."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from pomodorough.controller_outcomes import (
    EmitFailure,
    NoteRefusedChanges,
    ShowStatus,
    done,
)
from pomodorough.storage import Store
from pomodorough.sync_attention import (
    WAIT_LIMIT_MS,
    SyncAttention,
    SyncSignals,
    choose_attention,
    next_queued_since,
)
from pomodorough.sync_queue_clock import SyncQueueClock
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, FakeIroh, MemorySecretStore
from v2_core_double import V2EmulatingSharedCore


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@contextmanager
def _window(tmp_path: Path, *, authenticated: bool = True) -> Iterator[MainWindow]:
    store = Store(
        tmp_path / "state.sqlite3",
        iroh_secret_store=MemorySecretStore(),
        shared_core=V2EmulatingSharedCore(),
    )
    store.set_replication_mode("centralized")
    cloud = FakeCloud(authenticated=authenticated)
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(store, cloud, QIcon(), iroh=FakeIroh(), locale="en")
    try:
        yield window
    finally:
        window.quitting = True
        window.shutdown()


def test_healthy_states_choose_nothing() -> None:
    assert choose_attention(SyncSignals()) is None
    waiting_a_while = SyncSignals(queued_since_ms=0, now_ms=WAIT_LIMIT_MS)
    assert choose_attention(waiting_a_while) is None


def test_cases_come_one_at_a_time_highest_first() -> None:
    every = SyncSignals(
        sign_in_expired=True,
        choice_needed=True,
        change_refused=True,
        storage_failed=True,
        queued_since_ms=0,
        now_ms=WAIT_LIMIT_MS + 1,
    )
    order = []
    fields = [
        "sign_in_expired",
        "choice_needed",
        "change_refused",
        "storage_failed",
    ]
    signals = every
    for field in fields:
        order.append(choose_attention(signals))
        signals = SyncSignals(
            **{
                **{name: getattr(signals, name) for name in fields},
                field: False,
                "queued_since_ms": 0,
                "now_ms": WAIT_LIMIT_MS + 1,
            }
        )
    order.append(choose_attention(signals))
    assert order == list(SyncAttention)


def test_queue_clock_keeps_the_first_fill_and_forgets_an_empty_queue() -> None:
    assert next_queued_since(None, 0, 5) is None
    assert next_queued_since(None, 2, 5) == 5
    assert next_queued_since(5, 3, 9) == 5
    assert next_queued_since(5, 0, 9) is None


def test_queue_clock_survives_a_restart_and_a_damaged_value(tmp_path: Path) -> None:
    path = tmp_path / "sync_attention.ini"
    assert SyncQueueClock(path).observe(1, 100) == 100
    assert SyncQueueClock(path).observe(4, 900) == 100
    assert SyncQueueClock(path).observe(0, 950) is None
    assert SyncQueueClock(path).queued_since_ms is None
    path.write_text("[General]\nqueuedSinceMs=soon\n", encoding="utf-8")
    assert SyncQueueClock(path).queued_since_ms is None


def test_banner_sits_between_header_and_pages(app: QApplication, tmp_path: Path) -> None:
    with _window(tmp_path) as window:
        layout = window.outer_layout
        band = layout.indexOf(window._header_band)
        banner = layout.indexOf(window.sync_attention_banner)
        pages = layout.indexOf(window.page_stack)
        assert band < banner < pages
        assert window.sync_attention_banner.isHidden()
        assert not window.settings_button.attention()


def test_synced_and_pending_account_button_look_the_same(
    app: QApplication, tmp_path: Path
) -> None:
    with _window(tmp_path) as window:
        window._set_account_state(True)
        synced = window.account_button.text()
        window._set_account_state(False)
        assert window.account_button.text() == synced == "Account"
        assert window.sync_attention_banner.isHidden()


def test_refused_change_shows_one_message_and_a_dot(
    app: QApplication, tmp_path: Path
) -> None:
    with _window(tmp_path) as window:
        window._apply_outcome(done(NoteRefusedChanges(("Task was deleted",))))
        banner = window.sync_attention_banner
        assert not banner.isHidden()
        assert banner.attention is SyncAttention.CHANGE_REFUSED
        assert "Task was deleted" in banner.label.text()
        assert window.settings_button.attention()
        banner.action_button.click()
        assert banner.isHidden()
        assert not window.settings_button.attention()


def test_expired_sign_in_outranks_a_refused_change_and_signs_in(
    app: QApplication, tmp_path: Path
) -> None:
    with _window(tmp_path) as window:
        window._apply_outcome(done(NoteRefusedChanges(("refused",))))
        window.cloud.authenticated = False
        window._session_expired()
        banner = window.sync_attention_banner
        assert banner.attention is SyncAttention.SIGN_IN_EXPIRED
        with patch.object(window, "_account_action") as account_action:
            banner.action_button.click()
        account_action.assert_called_once_with()
        window.cloud.authenticated = True
        window._render_sync_attention()
        assert banner.attention is SyncAttention.CHANGE_REFUSED


def test_changes_waiting_over_a_day_offer_sync_now(
    app: QApplication, tmp_path: Path
) -> None:
    with _window(tmp_path) as window:
        window._waiting = 2
        window._sync_queue_clock.observe(0, 0)
        window._sync_queue_clock.observe(2, 1)
        window._render_sync_attention()
        banner = window.sync_attention_banner
        assert banner.attention is SyncAttention.WAITING_TOO_LONG
        with patch.object(window, "_sync") as sync:
            banner.action_button.click()
        sync.assert_called_once_with()


def test_storage_failure_shows_the_message_and_opens_sync(
    app: QApplication, tmp_path: Path
) -> None:
    with _window(tmp_path) as window:
        with patch.object(window, "_show_failure_sentence"):
            window._show_failure(EmitFailure(OSError("disk gone")))
        banner = window.sync_attention_banner
        assert banner.attention is SyncAttention.STORAGE_FAILED
        banner.action_button.click()
        assert window.page_stack.currentWidget() is window.settings_screen
        assert banner.isHidden()


def test_sync_screen_names_the_last_sync_time_and_queue(
    app: QApplication, tmp_path: Path
) -> None:
    with _window(tmp_path) as window:
        window._note_account_state(True)
        window._render_save_status()
        assert window.network_screen.save_status.text().startswith("Synced at ")
        window._waiting = 3
        window._account_synced = False
        window._render_save_status()
        status = window.network_screen.save_status.text()
        assert status.startswith("3 changes waiting · Last synced at ")


def test_background_sync_failure_leaves_the_status_bar_empty(
    app: QApplication, tmp_path: Path
) -> None:
    with _window(tmp_path) as window:
        window._sync_request = {"commands": []}
        outcome = window._owned_controller("synchronization").cloud_failure("offline")
        assert ShowStatus not in tuple(map(type, outcome.effects))


def test_signed_in_account_button_is_not_clamped_to_square(
    app: QApplication, tmp_path: Path
) -> None:
    with _window(tmp_path) as window:
        window._set_account_state(True)
        button = window.account_button
        assert button.text() == "Account"
        assert button.property("authenticated") is True
        assert button.property("compact") is False
        assert 'QPushButton#accountButton[authenticated="true"]' not in window.styleSheet()
        assert button.sizeHint().width() >= button.fontMetrics().horizontalAdvance("Account")


def test_inactive_sync_routes_never_raise_waiting_or_expired_banners(
    app: QApplication, tmp_path: Path
) -> None:
    with _window(tmp_path, authenticated=False) as window:
        window._waiting = 2
        window._sync_queue_clock.observe(2, 1)
        window._render_sync_attention()
        assert window.sync_attention_banner.isHidden()
        window._session_expired()
        assert window.sync_attention_banner.attention is SyncAttention.SIGN_IN_EXPIRED
        window.replication_mode = "offline"
        window._render_sync_attention()
        assert window.sync_attention_banner.isHidden()


def test_offline_restart_keeps_queued_age_for_a_persisted_cloud_account(
    app: QApplication, tmp_path: Path
) -> None:
    clock_path = tmp_path / "sync_attention.ini"
    SyncQueueClock(clock_path).observe(1, 1_000)
    store = Store(
        tmp_path / "state.sqlite3",
        iroh_secret_store=MemorySecretStore(),
        shared_core=V2EmulatingSharedCore(),
    )
    store.set_replication_mode("centralized")
    store.set_user({"id": "user-1", "username": "alex"})
    store.queue_duration_operation("focus", 1_500_000)
    cloud = FakeCloud(authenticated=False)
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(store, cloud, QIcon(), iroh=FakeIroh(), locale="en")
    try:
        assert SyncQueueClock(clock_path).queued_since_ms == 1_000
        assert window.sync_attention_banner.attention is SyncAttention.WAITING_TOO_LONG
    finally:
        window.quitting = True
        window.shutdown()
