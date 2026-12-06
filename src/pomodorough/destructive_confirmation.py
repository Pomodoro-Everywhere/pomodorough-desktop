"""Confirmation dialog for actions that discard local state."""

from __future__ import annotations

from PySide6.QtWidgets import QMessageBox, QPushButton, QWidget


def add_cancel_button(dialog: QMessageBox, label: str) -> QPushButton:
    """Add Cancel as the default and escape button, named from the string table.

    The standard button keeps its reject role; only its text changes, because
    Qt names standard buttons in English unless a Qt translation is loaded.
    """
    cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
    cancel.setText(label)
    dialog.setDefaultButton(cancel)
    dialog.setEscapeButton(cancel)
    return cancel


def confirm_destructive_action(
    parent: QWidget | None, *, title: str, detail: str, action: str, cancel: str
) -> bool:
    """Ask before a destructive action. True only when the user confirmed.

    The confirm button carries the action's name instead of a generic Yes.
    Cancel is the default and the escape button, so Enter or Escape never
    discards state by accident.
    """
    dialog = QMessageBox(parent)
    try:
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle(title)
        dialog.setText(title)
        dialog.setInformativeText(detail)
        confirm = dialog.addButton(action, QMessageBox.ButtonRole.DestructiveRole)
        add_cancel_button(dialog, cancel)
        dialog.exec()
        return dialog.clickedButton() is confirm
    finally:
        dialog.deleteLater()
