"""Device-only settings. Register shortcuts only after an explicit choice."""

from pathlib import Path
from typing import Callable

from PySide6.QtCore import QSettings
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QVBoxLayout, QWidget

from .eliding_combo import ElidingComboBox
from .global_shortcuts import shortcut_backend
from .localization import Strings
from .wrapping_check_box import WrappingCheckBox


class DesktopSettings(QDialog):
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
        self.theme = ElidingComboBox()
        label = QLabel(self.strings.text("desktop.theme"))
        label.setBuddy(self.theme)
        self.theme.setAccessibleName(label.text())
        self.theme.addItem(self.strings.text("desktop.alpine"))
        self.theme.addItem(self.strings.text("desktop.dusk"))
        layout.addWidget(label)
        layout.addWidget(self.theme)
        self.ambient = WrappingCheckBox(self.strings.text("desktop.rain"))
        layout.addWidget(self.ambient)

    def _choice(self, name: str) -> ElidingComboBox:
        combo = ElidingComboBox()
        combo.setAccessibleName(self.strings.text(name))
        combo.addItem(self.strings.text("desktop.disabled"))
        for number in range(1, 13):
            combo.addItem(QKeySequence(f"Ctrl+Shift+F{number}").toString(QKeySequence.NativeText))
        combo.setEnabled(self.backend is not None)
        return combo

    def _load(self) -> None:
        self.dusk = self.prefs.value("dusk", False, type=bool)
        self.rain = self.prefs.value("rain", False, type=bool)
        self.theme.setCurrentIndex(int(self.dusk))
        self.ambient.setChecked(self.rain)
        self.auto_show = self.prefs.value("automatic", False, type=bool)
        self.automatic.setChecked(self.auto_show)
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
        self.prefs.setValue("dusk", self.theme.currentIndex() == 1)
        self.prefs.setValue("rain", self.ambient.isChecked())
        self.prefs.sync()
        if self.prefs.status() != QSettings.Status.NoError:
            self.status.setText(self.strings.text("desktop.save_failed"))
            return
        self.dusk = self.theme.currentIndex() == 1
        self.rain = self.ambient.isChecked()
        self.accept()
