from __future__ import annotations

import os
import signal
import sqlite3
import sys
from pathlib import Path
from PySide6.QtCore import QLockFile, QStandardPaths, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from .font_families import apply_brand_typeface
from .iroh_network import IrohService
from .network import CloudService
from .sentry_monitoring import capture_exception, init_sentry_from_environment
from .shared_core import SharedCoreError
from .single_instance import ask_running_instance_to_show, listen_for_launches
from .storage import Store, default_data_path
from .ui import MainWindow, resource_path


def _iroh_service(store: Store) -> IrohService:
    return IrohService(store.path, store.device_id)


def _close_store(store: Store) -> None:
    try:
        store.close()
    except (OSError, sqlite3.Error, SharedCoreError) as error:
        # D69: mirror D64 close guard — aboutToQuit slots must not raise;
        # WAL-checkpoint I/O can fail here, so capture instead of traceback.
        capture_exception(error)


SECOND_INSTANCE_EXIT_CODE = 1
SECOND_INSTANCE_MESSAGE = "Pomodorough is already running."


def _instance_lock() -> QLockFile:
    data_home = default_data_path().parent
    data_home.mkdir(parents=True, exist_ok=True)
    return QLockFile(str(data_home / "pomodorough.lock"))


def _legacy_instance_lock_busy(instance_lock: QLockFile) -> bool:
    raw_name = instance_lock.fileName()
    if not isinstance(raw_name, str) or not raw_name:
        return False
    legacy_dir = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppLocalDataLocation
    )
    if not legacy_dir:
        return False
    legacy_path = Path(legacy_dir) / "pomodorough.lock"
    if legacy_path == Path(raw_name) or not legacy_path.exists():
        return False
    legacy_lock = QLockFile(str(legacy_path))
    if legacy_lock.tryLock(0):
        legacy_lock.unlock()
        return False
    return True


def _report_second_instance() -> int:
    print(SECOND_INSTANCE_MESSAGE, file=sys.stderr)
    return SECOND_INSTANCE_EXIT_CODE


def _application() -> tuple[QApplication, QIcon]:
    app = QApplication(sys.argv)
    app.setApplicationName("Pomodorough")
    app.setApplicationDisplayName("Pomodorough")
    app.setOrganizationName("egigoka")
    app.setDesktopFileName("me.egigoka.Pomodorough")
    apply_brand_typeface(app)
    icon = QIcon(str(resource_path("icon.svg")))
    app.setWindowIcon(icon)
    app.setQuitOnLastWindowClosed(True)
    return app, icon


def main() -> int:
    init_sentry_from_environment()
    app, icon = _application()

    try:
        instance_lock = _instance_lock()
        if _legacy_instance_lock_busy(instance_lock) or not instance_lock.tryLock(0):
            if ask_running_instance_to_show(instance_lock.fileName()):
                return 0
            return _report_second_instance()
        store = Store()
        cloud = CloudService(store.device_id)
        iroh = _iroh_service(store)
        window = MainWindow(store, cloud, icon, iroh)
    except (OSError, sqlite3.Error, SharedCoreError) as error:
        # D57: startup owns the single report (Store.device_id never
        # captures); fail closed instead of running without identity.
        # D60: capture then return without re-raising: the global
        # excepthook installed by init_sentry_from_environment would
        # capture the same failure a second time (2 events per startup).
        # D63: SharedCoreError (wasm load via _default_shared_core) is
        # infra here too: capture + exit 1, never via traceback.
        capture_exception(error)
        return 1
    app.aboutToQuit.connect(window.shutdown)
    app.aboutToQuit.connect(cloud.shutdown)
    app.aboutToQuit.connect(iroh.shutdown)
    launches = listen_for_launches(instance_lock.fileName(), window._show_window)
    if launches is not None:
        app.aboutToQuit.connect(launches.close)
    app.aboutToQuit.connect(lambda: _close_store(store))
    window.show()

    screenshot_path = os.environ.get("POMODOROUGH_SCREENSHOT")
    if screenshot_path:
        def capture() -> None:
            window.grab().save(screenshot_path)
            window.quitting = True
            app.quit()

        QTimer.singleShot(1500, capture)

    signal.signal(signal.SIGINT, lambda *_args: app.quit())
    keepalive = QTimer()
    keepalive.start(500)
    keepalive.timeout.connect(lambda: None)
    return app.exec()
