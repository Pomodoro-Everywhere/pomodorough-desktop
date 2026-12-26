"""Regression tests for R56-D04: account_button accessibility after mode switches.

Switching out of Pomodorough Cloud mode disables account_button and overwrites
its toolTip and accessibleName with the inactive strings. Switching back to
Cloud mode must restore toolTip and accessibleName to match the current account
presentation (signed out, signed in & synced, pending, resolution, or switch).
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from pomodorough.storage import Store
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, FakeIroh, MemorySecretStore
from v2_core_double import V2EmulatingSharedCore


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


@contextmanager
def _cloud_window(
    app: QApplication,
    tmp_path: Path,
    *,
    authenticated: bool = False,
    initial_mode: str = "centralized",
    with_iroh_room: bool = True,
) -> Iterator[MainWindow]:
    store = Store(
        tmp_path / "state.sqlite3",
        iroh_secret_store=MemorySecretStore(),
        shared_core=V2EmulatingSharedCore(),
    )
    if with_iroh_room:
        store.create_iroh_room(secrets.token_bytes(32), "test-room")
    store.set_replication_mode(initial_mode)
    cloud = FakeCloud(authenticated=authenticated)
    iroh = FakeIroh(available=True)
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        window = MainWindow(store, cloud, QIcon(), iroh=iroh, locale="en")
    try:
        yield window
    finally:
        window.quitting = True
        window.shutdown()
        window.close()
        window.deleteLater()
        app.processEvents()
        store.close()


def _assert_inactive_account_button(window: MainWindow) -> None:
    button = window.account_button
    assert not button.isEnabled()
    assert button.toolTip() == window.strings.text("network.account_inactive")
    assert button.accessibleName() == window.strings.text(
        "network.account_inactive_accessible"
    )


def test_signed_out_centralized_iroh_centralized_restores_a11y(
    app: QApplication, tmp_path: Path
) -> None:
    with _cloud_window(app, tmp_path, authenticated=False) as window:
        expected = window.strings.text("account.sign_in_google")
        assert window.account_button.isEnabled()
        assert window.account_button.accessibleName() == expected
        assert window.account_button.toolTip() == expected

        window._replication_mode_changed("iroh")
        _assert_inactive_account_button(window)

        window._replication_mode_changed("centralized")
        assert window.account_button.isEnabled()
        assert window.account_button.accessibleName() == expected
        assert window.account_button.toolTip() == expected

        window.iroh.status_changed.emit("NOT CONNECTED")
        assert window.account_button.isEnabled()
        assert window.account_button.accessibleName() == expected
        assert window.account_button.toolTip() == expected


@pytest.mark.parametrize(
    ("synced", "resolution", "switch_user", "tooltip_key", "a11y_key"),
    [
        # Quiet sync: synced and pending present the same signed-in button.
        (True, False, None, "account.signed_in_tooltip", "account.signed_in"),
        (False, False, None, "account.signed_in_tooltip", "account.signed_in"),
        (
            False,
            True,
            None,
            "account.resolution_tooltip",
            "account.resolution_required",
        ),
        (
            False,
            False,
            {"id": "other-user"},
            "account.switch_tooltip",
            "account.switch_required",
        ),
    ],
)
def test_signed_in_centralized_iroh_centralized_restores_a11y(
    app: QApplication,
    tmp_path: Path,
    synced: bool,
    resolution: bool,
    switch_user: dict[str, str] | None,
    tooltip_key: str,
    a11y_key: str,
) -> None:
    with _cloud_window(app, tmp_path, authenticated=True) as window:
        window._history_resolution_active = resolution
        window._account_switch_user = switch_user
        window._set_account_state(synced)
        expected_tip = window.strings.text(tooltip_key)
        expected_a11y = window.strings.text(a11y_key)
        assert window.account_button.toolTip() == expected_tip
        assert window.account_button.accessibleName() == expected_a11y

        window._replication_mode_changed("iroh")
        _assert_inactive_account_button(window)

        window._replication_mode_changed("centralized")
        assert window.account_button.isEnabled()
        assert window.account_button.toolTip() == expected_tip
        assert window.account_button.accessibleName() == expected_a11y


def test_offline_to_centralized_signed_out_restores_sign_in_a11y(
    app: QApplication, tmp_path: Path
) -> None:
    with _cloud_window(
        app, tmp_path, authenticated=False, initial_mode="offline"
    ) as window:
        _assert_inactive_account_button(window)

        window._replication_mode_changed("centralized")
        expected = window.strings.text("account.sign_in_google")
        assert window.account_button.isEnabled()
        assert window.account_button.toolTip() == expected
        assert window.account_button.accessibleName() == expected


def test_account_state_update_while_in_iroh_keeps_inactive_a11y_until_cloud(
    app: QApplication, tmp_path: Path
) -> None:
    with _cloud_window(app, tmp_path, authenticated=True) as window:
        window._set_account_state(True)
        window._replication_mode_changed("iroh")
        _assert_inactive_account_button(window)

        # Background sign-out / expiry while inactive must not leak active a11y.
        window.cloud.authenticated = False
        window._set_account_state(False)
        _assert_inactive_account_button(window)

        # Returning to Cloud surfaces the updated signed-out state.
        window._replication_mode_changed("centralized")
        expected = window.strings.text("account.sign_in_google")
        assert window.account_button.isEnabled()
        assert window.account_button.toolTip() == expected
        assert window.account_button.accessibleName() == expected
