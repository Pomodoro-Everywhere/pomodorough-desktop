"""Suite-wide fixtures for the desktop tests."""

from __future__ import annotations

import ctypes
import os
import sys
import tempfile
from collections.abc import Iterator, MutableMapping
from pathlib import Path

import pytest

import lock_file_isolation
import real_secret_store_guard

real_secret_store_guard.install_audit_hook()
lock_file_isolation.WATCH.install()

def _raise_windows_stdio_limit(
    target: int = 8192, fallback: int = 2048, *, crt: object | None = None
) -> int | None:
    """Raise the MSVC CRT stdio stream limit for offscreen FreeType font files.

    Offscreen Qt on Windows opens system .ttf files from QT_QPA_FONTDIR through
    FreeType (FT_New_Face -> fopen), which shares the 512-stream CRT cap. Heavy
    xdist workers exhaust 512 streams mid-suite, making later font lookups fail.
    """
    candidates = (crt,) if crt is not None else ("ucrtbase", "msvcrt")
    for entry in candidates:
        try:
            library = ctypes.CDLL(entry) if isinstance(entry, str) else entry
            setter = getattr(library, "_setmaxstdio")
        except (OSError, AttributeError):
            continue
        for limit in (target, fallback):
            applied = int(setter(limit))
            if applied != -1:
                return applied
    return None


# R54-D14: one QApplication for the whole process, made before any test
# module runs. A module that only needs a core application then reuses it
# and cannot leave a bare QCoreApplication for a later widget test, which
# Qt aborts on. Test modules default to offscreen the same way.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.name == "nt" and os.environ["QT_QPA_PLATFORM"] == "offscreen":
    # Offscreen Qt on Windows loads fonts only from QT_QPA_FONTDIR and finds
    # none without it, so every label measured placeholder glyphs instead of
    # text. Point it at the system fonts so layout tests measure real text.
    os.environ.setdefault(
        "QT_QPA_FONTDIR",
        os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts"),
    )
    _raise_windows_stdio_limit()

# R55-D01: Linux runs measure text in DejaVu Sans (package fonts-dejavu-core),
# not whatever default family the machine has, so a local run and CI measure
# the same widths. The CI jobs also set FONTCONFIG_FILE to this file
# explicitly. macOS (CoreText) and Windows ignore fontconfig and test with
# their system fonts.
LINUX_TEST_FONT_CONFIG = Path(__file__).with_name("fonts") / "dejavu-sans.conf"
LINUX_TEST_FONT = "DejaVu Sans"


def pin_linux_test_font(platform: str, environ: MutableMapping[str, str]) -> None:
    """Point fontconfig at the test font unless the run names its own file.

    It must run before the QApplication exists, because Qt reads the
    fontconfig file once when it first builds its font database. A run that
    sets FONTCONFIG_FILE itself, for example to measure another family, keeps
    its own file.
    """
    if platform.startswith("linux"):
        environ.setdefault("FONTCONFIG_FILE", str(LINUX_TEST_FONT_CONFIG))


pin_linux_test_font(sys.platform, os.environ)

from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtGui import QFont, QFontInfo  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

APPLICATION = QApplication.instance() or QApplication([])


def resolved_font_family(font: QFont) -> str:
    """The family Qt draws with, without the foundry fontconfig appends."""
    return QFontInfo(font).family().split(" [")[0]


def _font_size_matches(current: QFont, target: QFont) -> bool:
    if target.pointSizeF() > 0:
        return current.pointSizeF() == target.pointSizeF()
    if target.pixelSize() > 0:
        return current.pixelSize() == target.pixelSize()
    return True


def _explicit_font_copy(target: QFont, family: str) -> QFont:
    restored = QFont(target)
    if family:
        restored.setFamily(family)
    if target.pointSizeF() > 0:
        restored.setPointSizeF(target.pointSizeF())
    elif target.pixelSize() > 0:
        restored.setPixelSize(target.pixelSize())
    return restored


def restore_application_font(
    app: QApplication, target: QFont, target_resolved_family: str | None = None
) -> None:
    """Restore QApplication.font() without using QFont(), which copies the active override."""
    expected_family = target_resolved_family or resolved_font_family(target)
    QApplication.setFont(QFont(target))
    current = QApplication.font()
    if resolved_font_family(current) != expected_family or not _font_size_matches(
        current, target
    ):
        QApplication.setFont(
            _explicit_font_copy(target, target.family() or expected_family)
        )
        if resolved_font_family(QApplication.font()) != expected_family:
            QApplication.setFont(_explicit_font_copy(target, expected_family))
    for _ in range(4):
        app.processEvents()


_INITIAL_APP_FONT = QFont(APPLICATION.font())
_INITIAL_APP_FONT_FAMILY = resolved_font_family(_INITIAL_APP_FONT)


def _restore_initial_app_font() -> None:
    """Undo any application font mutation left behind on a shared xdist worker."""
    current = QApplication.font()
    if (
        current == _INITIAL_APP_FONT
        and resolved_font_family(current) == _INITIAL_APP_FONT_FAMILY
        and _font_size_matches(current, _INITIAL_APP_FONT)
    ):
        return
    restore_application_font(APPLICATION, _INITIAL_APP_FONT, _INITIAL_APP_FONT_FAMILY)


def pinned_font_problem(
    platform: str, font_config: str | None, family: str
) -> str | None:
    """Why the pinned Linux test font is not in use, or None.

    A runner without the font package falls back to another family, which
    measures other text widths, so the run must stop instead of testing
    the layout in an unknown font.
    """
    if not platform.startswith("linux") or not font_config:
        return None
    if Path(font_config).resolve() != LINUX_TEST_FONT_CONFIG.resolve():
        return None
    if family.split(" [")[0] == LINUX_TEST_FONT:
        return None
    return (
        f"{font_config} pins {LINUX_TEST_FONT}, but Qt resolves {family}. "
        "Install fonts-dejavu-core, or set FONTCONFIG_FILE to another "
        "fontconfig file to test in another font."
    )


def _belongs_to_reused_window(widget: object) -> bool:
    current = widget
    while current is not None:
        if getattr(current, "_pomodorough_reused_window", False):
            return True
        parent = getattr(current, "parent", None)
        current = parent() if callable(parent) else None
    return False


def _release_top_level_widgets() -> None:
    """Destroy deferred-deleted objects and any top-level widgets a test leaked."""
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    leftover = [
        widget
        for widget in QApplication.topLevelWidgets()
        if not _belongs_to_reused_window(widget)
    ]
    if not leftover:
        return
    for widget in leftover:
        try:
            if hasattr(widget, "quitting"):
                widget.quitting = True
            for timer_name in ("tick_timer", "sync_timer"):
                timer = getattr(widget, timer_name, None)
                if timer is not None:
                    timer.stop()
            widget.close()
            widget.deleteLater()
        except RuntimeError:
            pass
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Iterator[None]:
    """Delete the objects a test released with deleteLater or left alive.

    The suite never runs a Qt event loop, and processEvents does not deliver
    a deferred delete posted outside one, so every released or unclosed
    window stayed alive for the rest of the process. Leftover windows made
    each later application font, palette or style change and each
    processEvents call slower, which pushed CI past its time limit. This
    runs after the fixture finalizers, so their deleteLater calls count too.
    """
    try:
        return (yield)
    finally:
        _release_top_level_widgets()
        _restore_initial_app_font()


def pytest_configure(config: pytest.Config) -> None:
    problem = pinned_font_problem(
        sys.platform,
        os.environ.get("FONTCONFIG_FILE"),
        QFontInfo(APPLICATION.font()).family(),
    )
    if problem is not None:
        raise pytest.UsageError(problem)
    config.addinivalue_line(
        "markers",
        "isolated_secret_service: the test starts its own private Secret Service "
        "session bus, so its child processes may run the installed secret-tool.",
    )


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """R54-D12: a credential store hit after the last test still fails the run.

    trylast keeps this after any other session-finish hook that still tears
    fixtures down, so a hit in such a teardown is not missed.
    """
    violations = real_secret_store_guard.STATE.take()
    if not violations:
        return
    message = "Credential store hits recorded after the last test:\n" + "\n".join(violations)
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(message, red=True)
    else:
        sys.stderr.write(message + "\n")
    if session.exitstatus in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(autouse=True)
def real_secret_store_guard_state(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[real_secret_store_guard.GuardState]:
    """R54-D12: no test may read, write or delete a real credential store."""
    state = real_secret_store_guard.STATE
    # A hit recorded since the last teardown came from a leftover thread, a
    # later fixture's teardown or a wider-scoped fixture. Production code may
    # have swallowed it, so it fails this test instead of being dropped.
    leftover = state.take()
    if leftover:
        pytest.fail(
            "Credential store hits recorded between tests:\n" + "\n".join(leftover),
            pytrace=False,
        )
    state.test = request.node.nodeid
    real_secret_store_guard.patch_store_backends(monkeypatch)
    monkeypatch.setenv(real_secret_store_guard.TEST_ENVIRONMENT_KEY, request.node.nodeid)
    if request.node.get_closest_marker("isolated_secret_service") is None:
        child_path = real_secret_store_guard.child_python_path(os.environ.get("PYTHONPATH"))
        monkeypatch.setenv("PYTHONPATH", child_path)
    yield state
    state.test = "<outside a test>"
    # A hit inside a worker thread or a broad handler may not fail the test
    # body, so every recorded hit fails the test here.
    violations = state.take()
    if violations:
        pytest.fail("\n".join(violations), pytrace=False)


@pytest.fixture(autouse=True)
def isolated_lock_folder(
    real_secret_store_guard_state: real_secret_store_guard.GuardState,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Path]:
    """R54-D12 follow-up: every lock file a test opens stays under a temp folder.

    It depends on the secret store guard so the guard reads the real config
    folder before this fixture redirects it.
    """
    watch = lock_file_isolation.WATCH
    base = tmp_path_factory.getbasetemp()
    watch.add_temp_root(base)
    watch.test = request.node.nodeid
    watch.take()
    # mkdtemp picks a fresh name without listing the folder, unlike mktemp.
    profile = Path(tempfile.mkdtemp(prefix="profile-", dir=base))
    # Imported here so collecting the suite does not import the client modules early.
    from pomodorough import network
    from pomodorough.secure_store import PlatformSecretStore

    # The token store puts its fallback lock next to its session file.
    monkeypatch.setattr(network, "user_config_path", lock_file_isolation.fixed_config_path(profile))
    lock_path = lock_file_isolation.rebased_lock_path(PlatformSecretStore._lock_path, profile)
    monkeypatch.setattr(PlatformSecretStore, "_lock_path", lock_path)
    yield profile
    watch.test = "<outside a test>"
    violations = watch.take()
    if violations:
        pytest.fail("\n".join(violations), pytrace=False)


@pytest.fixture(autouse=True)
def fast_test_sqlite_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip physical fsync barriers on disposable test SQLite files.

    WAL mode, transactions, locks, and multi-process visibility stay identical,
    while avoiding NTFS/APFS FlushFileBuffers stalls on hundreds of test commits.
    """
    from pomodorough.storage import Store

    original = Store._enable_write_ahead_log

    def enable_wal_without_disk_sync(store: Store) -> None:
        original(store)
        store.connection.execute("PRAGMA synchronous=OFF")

    monkeypatch.setattr(Store, "_enable_write_ahead_log", enable_wal_without_disk_sync)


def _shard_for_position(position: int, shard_total: int) -> int:
    """Deterministic snake assignment so 2-locale parametrized suites split evenly."""
    block, offset = divmod(position, shard_total)
    return offset if block % 2 == 0 else shard_total - 1 - offset


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--pomodorough-shard",
        action="store",
        default="",
        help="Optional deterministic balanced shard selector (i/n).",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Optional deterministic balanced sharding via --pomodorough-shard=i/n."""
    raw = str(config.getoption("--pomodorough-shard") or "").strip()
    if not raw:
        return
    parts = raw.split("/")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        raise pytest.UsageError(f"Invalid --pomodorough-shard={raw!r}; expected i/n")
    shard_index, shard_total = int(parts[0]), int(parts[1])
    if not (1 <= shard_index <= shard_total):
        raise pytest.UsageError(f"--pomodorough-shard={raw!r} out of range")
    items[:] = [
        item
        for position, item in enumerate(items)
        if _shard_for_position(position, shard_total) == shard_index - 1
    ]
