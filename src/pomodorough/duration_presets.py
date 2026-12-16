"""Device-local duration sets. Applying one uses the normal synced preferences."""

import json

from PySide6.QtCore import QSettings, Signal
from PySide6.QtWidgets import QMenu, QPushButton, QSpinBox

from .core import PHASES
from .localization import Strings


class DurationPresets(QMenu):
    apply_requested = Signal(dict)
    save_failed = Signal(str)

    def __init__(
        self, button: QPushButton, prefs: QSettings, strings: Strings, spins: dict[str, QSpinBox]
    ) -> None:
        super().__init__(button)
        self.prefs = prefs
        self.strings = strings
        self.spins = spins
        self.forget = QMenu(strings.text("preset.forget"), self)
        self.aboutToShow.connect(self.refresh)
        button.setMenu(self)

    def _load(self) -> list[list[int]]:
        try:
            values = json.loads(self.prefs.value("durationPresets", "[]"))
        except (ValueError, TypeError):
            return []
        if not isinstance(values, list):
            return []
        return [item for item in values if self._valid(item)]

    def _valid(self, item: object) -> bool:
        if not isinstance(item, list) or len(item) != len(PHASES):
            return False
        return all(
            type(value) is int and self.spins[phase].minimum() <= value <= self.spins[phase].maximum()
            for phase, value in zip(PHASES, item)
        )

    def _save(self, values: list[list[int]]) -> None:
        self.prefs.setValue("durationPresets", json.dumps(values))
        self.prefs.sync()
        if self.prefs.status() != QSettings.Status.NoError:
            self.save_failed.emit(self.strings.text("desktop.save_failed"))

    def _label(self, item: list[int]) -> str:
        return self.strings.text("preset.minutes", values=" / ".join(map(str, item)))

    def refresh(self) -> None:
        self.clear()
        current = [self.spins[phase].value() for phase in PHASES]
        saved = self._load()
        self.addSection(self.strings.text("preset.order"))
        save = self.addAction(self.strings.text("preset.save", durations=self._label(current)))
        save.setEnabled(current not in saved)
        save.triggered.connect(lambda: self._save([current, *saved]))
        if not saved:
            return
        self.addSeparator()
        self.forget.clear()
        for item in saved:
            label = self._label(item)
            apply = self.addAction(label)
            apply.setEnabled(item != current)
            apply.triggered.connect(lambda checked=False, item=item: self._apply(item))
            self.forget.addAction(label).triggered.connect(
                lambda checked=False, item=item: self._save([row for row in saved if row != item])
            )
        self.addMenu(self.forget)

    def _apply(self, item: list[int]) -> None:
        if self._valid(item):
            self.apply_requested.emit({phase: value * 60_000 for phase, value in zip(PHASES, item)})
