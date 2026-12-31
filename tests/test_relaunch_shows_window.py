"""A second launch shows the running window, also when it is in the tray."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtNetwork import QLocalServer
from PySide6.QtWidgets import QApplication

from pomodorough import single_instance
from pomodorough.single_instance import (
    ask_running_instance_to_show,
    listen_for_launches,
    server_name,
)

_SECOND_LAUNCH = """
    import sys
    from PySide6.QtCore import QCoreApplication
    from pomodorough.single_instance import ask_running_instance_to_show

    app = QCoreApplication([])
    sys.exit(0 if ask_running_instance_to_show(sys.argv[1]) else 1)
"""


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def listen(app):
    servers: list[QLocalServer] = []

    def start(lock_path: str, show_window) -> None:
        server = listen_for_launches(lock_path, show_window)
        assert server is not None
        servers.append(server)

    yield start
    for server in servers:
        server.close()


def _launch_again(lock_path: str) -> subprocess.Popen[bytes]:
    code = textwrap.dedent(_SECOND_LAUNCH)
    return subprocess.Popen([sys.executable, "-c", code, lock_path])


def _wait_for(shown: list[bool]) -> None:
    loop = QEventLoop()
    poll = QTimer()
    poll.timeout.connect(lambda: loop.quit() if shown else None)
    poll.start(10)
    QTimer.singleShot(30_000, loop.quit)
    loop.exec()
    poll.stop()


def test_a_second_launch_shows_the_running_window(listen, tmp_path: Path) -> None:
    lock_path = str(tmp_path / "pomodorough.lock")
    shown: list[bool] = []
    listen(lock_path, lambda: shown.append(True))
    second = _launch_again(lock_path)
    _wait_for(shown)
    assert shown == [True]
    assert second.wait(timeout=30) == 0


def test_no_running_instance_takes_the_request(app, tmp_path: Path) -> None:
    assert not ask_running_instance_to_show(str(tmp_path / "pomodorough.lock"))


def test_a_running_instance_that_does_not_answer_is_reported(
    app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = str(tmp_path / "pomodorough.lock")
    busy = QLocalServer()
    assert busy.listen(server_name(lock_path))
    monkeypatch.setattr(single_instance, "_SHOWN_TIMEOUT_MS", 100)
    assert not ask_running_instance_to_show(lock_path)
    busy.close()


def test_each_data_folder_has_its_own_name(tmp_path: Path) -> None:
    first = server_name(str(tmp_path / "one" / "pomodorough.lock"))
    assert first != server_name(str(tmp_path / "two" / "pomodorough.lock"))
    assert first == server_name(str(tmp_path / "one" / "pomodorough.lock"))


@pytest.mark.skipif(sys.platform == "win32", reason="pipes leave no file")
def test_a_socket_left_by_a_crash_does_not_block(listen, tmp_path: Path) -> None:
    lock_path = str(tmp_path / "pomodorough.lock")
    crashed = textwrap.dedent(f"""
        import os
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtNetwork import QLocalServer
        app = QCoreApplication([])
        assert QLocalServer().listen({server_name(lock_path)!r})
        server = QLocalServer()
        server.listen({server_name(lock_path)!r})
        os._exit(0)
    """)
    subprocess.run([sys.executable, "-c", crashed], check=True, timeout=30)
    listen(lock_path, lambda: None)
