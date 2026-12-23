from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSettings

from .sync_attention import next_queued_since


class SyncQueueClock:
    """Remembers, on this device only, when queued changes started waiting.

    The time survives a restart, so changes that wait more than a day are
    noticed even when the app was closed in between. It is never synced.
    """

    def __init__(self, path: Path) -> None:
        self._settings = QSettings(str(path), QSettings.Format.IniFormat)
        stored = self._settings.value("queuedSinceMs")
        try:
            self.queued_since_ms: int | None = (
                None if stored is None else int(stored)
            )
        except (TypeError, ValueError):
            # A damaged value restarts the clock instead of raising an alarm.
            self.queued_since_ms = None

    def observe(self, waiting: int, now_ms: int) -> int | None:
        """Record the queue size; return when the queue first filled."""
        since = next_queued_since(self.queued_since_ms, waiting, now_ms)
        if since != self.queued_since_ms:
            self.queued_since_ms = since
            if since is None:
                self._settings.remove("queuedSinceMs")
            else:
                self._settings.setValue("queuedSinceMs", since)
            self._settings.sync()
        return since
