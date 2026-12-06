"""R55-D03: named confirm buttons and a translated Cancel in account dialogs.

The confirmation after Keep Local, Keep Remote or Keep Both replaces or
merges all account data, so it names the chosen action instead of a generic
Yes (DSK-21). Cancel in every account and room dialog comes from the string
table; Qt's standard button text stays English in every locale.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox
from test_r2_c_m3_timer_width import _timer_window

from pomodorough.delete_account_dialog import DeleteAccountDialog
from pomodorough.localization import Strings

LOCALES = pytest.mark.parametrize("locale", ["en", "ar-XB"])
STRATEGIES = {
    "replace_remote": ("resolution.confirm_local", "resolution.keep_local"),
    "keep_remote": ("resolution.confirm_remote", "resolution.keep_remote"),
    "merge": ("resolution.confirm_both", "resolution.keep_both"),
}
STANDARD_WORDS = {"&Yes", "Yes", "&No", "No", "&OK", "OK"}


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def _scripted_exec(seen: dict[str, Any], choose: str | None):
    """Replace exec: record the buttons, then click the chosen one."""

    def fake_exec(dialog: QMessageBox) -> int:
        cancel = dialog.button(QMessageBox.StandardButton.Cancel)
        destructive = [
            button
            for button in dialog.buttons()
            if dialog.buttonRole(button) == QMessageBox.ButtonRole.DestructiveRole
        ]
        seen.update(
            title=dialog.text(),
            texts=[button.text() for button in dialog.buttons()],
            destructive=[button.text() for button in destructive],
            cancel=cancel.text() if cancel is not None else None,
            cancel_role=dialog.buttonRole(cancel) if cancel is not None else None,
            safe_default=cancel is not None
            and dialog.defaultButton() is cancel
            and dialog.escapeButton() is cancel,
        )
        target = {"confirm": destructive[0] if destructive else None, "cancel": cancel}
        if choose is not None and target[choose] is not None:
            target[choose].click()
        return 0

    return fake_exec


def _assert_safe_cancel(seen: dict[str, Any], strings: Strings) -> None:
    assert seen["cancel"] == strings.text("dialog.cancel")
    assert seen["cancel_role"] == QMessageBox.ButtonRole.RejectRole
    assert seen["safe_default"]
    assert not STANDARD_WORDS & set(seen["texts"])


@LOCALES
@pytest.mark.parametrize("strategy", sorted(STRATEGIES))
@pytest.mark.parametrize(("choose", "confirmed"), [("confirm", True), ("cancel", False)])
def test_resolution_confirmation_names_the_chosen_action(
    app, tmp_path, locale, strategy, choose, confirmed
):
    title_key, action_key = STRATEGIES[strategy]
    with _timer_window(app, tmp_path, locale, "default") as window:
        strings = window.strings
        seen: dict[str, Any] = {}
        # A generic Yes/Cancel box from QMessageBox.warning would block
        # offscreen; answer it with Yes so the checks below fail instead.
        with (
            patch.object(QMessageBox, "exec", _scripted_exec(seen, choose)),
            patch.object(
                QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes
            ),
        ):
            assert window._confirm_history_resolution(strategy) is confirmed
    assert seen["title"] == strings.text(title_key)
    assert seen["destructive"] == [strings.text(action_key)]
    _assert_safe_cancel(seen, strings)


@LOCALES
@pytest.mark.parametrize(
    "ask",
    [
        "_prompt_history_resolution",
        "_choose_resolution_account_action",
        "_choose_account_switch_action",
    ],
)
def test_account_choice_dialogs_take_cancel_from_the_string_table(
    app, tmp_path, locale, ask
):
    with _timer_window(app, tmp_path, locale, "default") as window:
        seen: dict[str, Any] = {}
        with patch.object(QMessageBox, "exec", _scripted_exec(seen, "cancel")):
            assert getattr(window, ask)() is None
        _assert_safe_cancel(seen, window.strings)


@LOCALES
def test_sign_out_confirmation_takes_cancel_from_the_string_table(
    app, tmp_path, locale
):
    with _timer_window(app, tmp_path, locale, "default") as window:
        assert window.cloud.authenticated
        seen: dict[str, Any] = {}
        with patch.object(QMessageBox, "exec", _scripted_exec(seen, "cancel")):
            window._account_action()
        assert seen["destructive"] == [window.strings.text("account.sign_out")]
        _assert_safe_cancel(seen, window.strings)
        assert window.cloud.logout_calls == 0


@LOCALES
def test_delete_account_cancel_comes_from_the_string_table(app, locale):
    strings = Strings(locale)
    dialog = DeleteAccountDialog(None, strings)
    try:
        cancel = dialog.buttons.button(QDialogButtonBox.StandardButton.Cancel)
        assert cancel.text() == strings.text("dialog.cancel")
        role = dialog.buttons.buttonRole(cancel)
        assert role == QDialogButtonBox.ButtonRole.RejectRole
    finally:
        dialog.deleteLater()


def test_pseudo_locale_cancel_differs_from_english():
    # The ar-XB catalog is generated from English; a Cancel that matched
    # Qt's English text there would let the checks above pass untranslated.
    assert Strings("ar-XB").text("dialog.cancel") != Strings("en").text("dialog.cancel")
