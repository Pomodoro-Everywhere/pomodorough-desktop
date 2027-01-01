"""Lets a second launch bring the running window forward."""

from __future__ import annotations

import hashlib
import logging
import sys
from collections.abc import Callable
from pathlib import Path

from PySide6.QtNetwork import QLocalServer, QLocalSocket

_CONNECT_TIMEOUT_MS = 1_000
_SHOWN_TIMEOUT_MS = 5_000
_SHOWN = b"shown"
_LOGGER = logging.getLogger(__name__)


def server_name(lock_path: str) -> str:
    """One name per data folder. The hash fits the socket path limit."""
    digest = hashlib.sha256(str(Path(lock_path)).encode("utf-8")).hexdigest()
    return f"pomodorough-{digest[:16]}"


def ask_running_instance_to_show(lock_path: str) -> bool:
    """Return whether a running instance answered that it showed its window."""
    _allow_running_instance_to_take_focus()
    socket = QLocalSocket()
    socket.connectToServer(server_name(lock_path))
    if not socket.waitForConnected(_CONNECT_TIMEOUT_MS):
        return False
    # The system accepts a connection even when the running instance hangs.
    return socket.waitForReadyRead(_SHOWN_TIMEOUT_MS)


def listen_for_launches(lock_path: str, show_window: Callable[[], None]) -> QLocalServer | None:
    """Show the window on each later launch.

    The caller holds the lock, and keeps the returned server for as long as it listens.
    """
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)

    def accept() -> None:
        while (connection := server.nextPendingConnection()) is not None:
            connection.disconnected.connect(connection.deleteLater)
            show_window()
            connection.write(_SHOWN)
            connection.waitForBytesWritten(_CONNECT_TIMEOUT_MS)

    server.newConnection.connect(accept)
    name = server_name(lock_path)
    # A crash leaves the socket file behind. The held lock proves that no
    # running instance owns it.
    QLocalServer.removeServer(name)
    if not server.listen(name):
        _LOGGER.warning("Later launches cannot show the window: %s", server.errorString())
        return None
    return server


def _allow_running_instance_to_take_focus() -> None:
    # Windows lets only the process that the user started take the foreground.
    if sys.platform != "win32":
        return
    import ctypes

    any_process = -1
    ctypes.windll.user32.AllowSetForegroundWindow(any_process)
