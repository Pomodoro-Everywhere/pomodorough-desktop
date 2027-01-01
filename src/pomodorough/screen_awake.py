"""Keep the display awake while the clock shows a running timer.

Each desktop platform offers this without a new dependency: macOS ships
`caffeinate`, Windows has `SetThreadExecutionState`, and Linux desktops
implement the freedesktop ScreenSaver inhibit call on the session bus.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable

logger = logging.getLogger(__name__)

Release = Callable[[], None]

_WINDOWS_CONTINUOUS = 0x80000000
_WINDOWS_DISPLAY_REQUIRED = 0x00000002
_REASON = "A Pomodorough clock is showing a running timer"


def _hold_macos() -> Release:
    # -w ties the assertion to this process, so a crash cannot leave it held.
    process = subprocess.Popen(
        ["/usr/bin/caffeinate", "-d", "-w", str(os.getpid())],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    def release() -> None:
        process.terminate()
        process.wait(timeout=2)

    return release


def _hold_windows() -> Release:
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if not kernel32.SetThreadExecutionState(_WINDOWS_CONTINUOUS | _WINDOWS_DISPLAY_REQUIRED):
        raise OSError("SetThreadExecutionState refused the display request.")

    def release() -> None:
        kernel32.SetThreadExecutionState(_WINDOWS_CONTINUOUS)

    return release


def _hold_linux() -> Release:
    from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage

    screensaver = QDBusInterface(
        "org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
        "org.freedesktop.ScreenSaver", QDBusConnection.sessionBus(),
    )
    if not screensaver.isValid():
        raise OSError(screensaver.lastError().message() or "No screensaver service.")
    reply = screensaver.call("Inhibit", "Pomodorough", _REASON)
    if reply.type() == QDBusMessage.MessageType.ErrorMessage or not reply.arguments():
        raise OSError(reply.errorMessage() or "The screensaver refused to stay awake.")
    cookie = reply.arguments()[0]

    def release() -> None:
        screensaver.call("UnInhibit", cookie)

    return release


def platform_hold(platform: str = sys.platform) -> Callable[[], Release]:
    if platform == "darwin":
        return _hold_macos
    if platform == "win32":
        return _hold_windows
    return _hold_linux


class ScreenAwake:
    """Holds one wake request at a time; failures are logged, never raised."""

    def __init__(self, hold: Callable[[], Release] | None = None) -> None:
        self._hold = hold or platform_hold()
        self._release: Release | None = None

    @property
    def held(self) -> bool:
        return self._release is not None

    def hold(self) -> None:
        if self._release is not None:
            return
        try:
            self._release = self._hold()
        except (OSError, ImportError, AttributeError, subprocess.SubprocessError) as error:
            logger.warning("Could not keep the screen awake: %s", error)

    def release(self) -> None:
        release, self._release = self._release, None
        if release is None:
            return
        try:
            release()
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning("Could not let the screen sleep again: %s", error)
