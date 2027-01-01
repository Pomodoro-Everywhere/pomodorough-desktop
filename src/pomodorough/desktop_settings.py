"""Device-only settings. Register shortcuts only after an explicit choice."""

from pathlib import Path
from typing import Callable

from PySide6.QtCore import QSettings, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QVBoxLayout, QWidget

from .device_role import DEFAULT_ROLE, ROLES, device_role
from .eliding_combo import ElidingComboBox
from .global_shortcuts import shortcut_backend
from .localization import Strings
from .wrapping_check_box import WrappingCheckBox


class DesktopSettings(QDialog):
    # The role lives in this device's INI file only; it is never synced.
    role_changed = Signal(str)

    def __init__(
        self, parent: QWidget, path: Path, strings: Strings, actions: dict[str, Callable[[], None]]
    ) -> None:
        super().__init__(parent)
        self.strings = strings
        self.actions = actions
        self.backend = shortcut_backend()
        self.registered = None
        self.prefs = QSettings(str(path), QSettings.Format.IniFormat)
        self.setWindowTitle(strings.text("desktop.title"))
        layout = QVBoxLayout(self)
        self._build_personalization(layout)
        self.automatic = WrappingCheckBox(strings.text("desktop.automatic"))
        layout.addWidget(self.automatic)
        self.choices: dict[str, ElidingComboBox] = {}
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        for name in actions:
            self.choices[name] = self._choice(name)
            form.addRow(strings.text(name), self.choices[name])
        layout.addLayout(form)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QDialogButtonBox()
        buttons.addButton(strings.text("desktop.save"), QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(strings.text("dialog.cancel"), QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._load()
        self._register()

    def _build_personalization(self, layout: QVBoxLayout) -> None:
        scope = QLabel(self.strings.text("desktop.scope"))
        scope.setWordWrap(True)
        layout.addWidget(scope)
        self.ambient = WrappingCheckBox(self.strings.text("desktop.rain"))
        layout.addWidget(self.ambient)
        self.flow_after_zero = WrappingCheckBox(self.strings.text("desktop.flow_after_zero"))
        layout.addWidget(self.flow_after_zero)
        self.role_choice = ElidingComboBox()
        self.role_choice.setAccessibleName(self.strings.text("role.title"))
        for role in ROLES:
            self.role_choice.addItem(self.strings.text(f"role.{role}"), role)
        role_form = QFormLayout()
        role_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        role_form.addRow(self.strings.text("role.title"), self.role_choice)
        layout.addLayout(role_form)

    def _choice(self, name: str) -> ElidingComboBox:
        combo = ElidingComboBox()
        combo.setAccessibleName(self.strings.text(name))
        combo.addItem(self.strings.text("desktop.disabled"))
        for number in range(1, 13):
            combo.addItem(QKeySequence(f"Ctrl+Shift+F{number}").toString(QKeySequence.NativeText))
        combo.setEnabled(self.backend is not None)
        return combo

    def _load(self) -> None:
        self.rain = self.prefs.value("rain", False, type=bool)
        self.ambient.setChecked(self.rain)
        self.keep_counting_after_zero = self.prefs.value("flowAfterZero", False, type=bool)
        self.flow_after_zero.setChecked(self.keep_counting_after_zero)
        self.auto_show = self.prefs.value("automatic", False, type=bool)
        self.automatic.setChecked(self.auto_show)
        self.role = device_role(self.prefs.value("deviceRole", DEFAULT_ROLE, type=str))
        self.role_choice.setCurrentIndex(ROLES.index(self.role))
        for name, combo in self.choices.items():
            value = self.prefs.value(name, 0, type=int)
            combo.setCurrentIndex(value if 0 <= value < combo.count() else 0)

    def reject(self) -> None:
        self._load()
        super().reject()

    def release(self) -> None:
        if self.registered is not None:
            self.registered.close()
            self.registered = None

    def _register(self) -> bool:
        chosen = [(combo.currentIndex(), self.actions[name]) for name, combo in self.choices.items()
                  if combo.currentIndex() > 0]
        if self.backend is None:
            self.status.setText(self.strings.text("desktop.unsupported"))
            return True
        if len(dict(chosen)) != len(chosen):
            self.status.setText(self.strings.text("desktop.duplicate"))
            return False
        self.release()
        try:
            if chosen:
                self.registered = self.backend(dict(chosen))
        except (AttributeError, OSError):
            self.status.setText(self.strings.text("desktop.unavailable"))
            return False
        self.status.setText(self.strings.text("desktop.detail"))
        return True

    def _save(self) -> None:
        if not self._register():
            message = self.status.text()
            self._load()
            self._register()
            self.status.setText(message)
            return
        self.auto_show = self.automatic.isChecked()
        self.prefs.setValue("automatic", self.auto_show)
        if self.backend is not None:
            for name, combo in self.choices.items():
                self.prefs.setValue(name, combo.currentIndex())
        self.prefs.setValue("rain", self.ambient.isChecked())
        self.prefs.setValue("flowAfterZero", self.flow_after_zero.isChecked())
        role = device_role(self.role_choice.currentData())
        self.prefs.setValue("deviceRole", role)
        self.prefs.sync()
        if self.prefs.status() != QSettings.Status.NoError:
            self.status.setText(self.strings.text("desktop.save_failed"))
            return
        self.rain = self.ambient.isChecked()
        self.keep_counting_after_zero = self.flow_after_zero.isChecked()
        self.accept()
        self._adopt_role(role)

    def set_role(self, role: str) -> None:
        """Change the role outside the dialog, as the way back to the whole app does."""
        role = device_role(role)
        self.prefs.setValue("deviceRole", role)
        self.prefs.sync()
        self.role_choice.setCurrentIndex(ROLES.index(role))
        self._adopt_role(role)

    def _adopt_role(self, role: str) -> None:
        if role == self.role:
            return
        self.role = role
        self.role_changed.emit(role)
