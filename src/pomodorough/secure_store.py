from __future__ import annotations

import base64
import ctypes
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from platformdirs import user_config_path


class SecureStoreError(OSError):
    pass


def is_infra_secure_store_error(error: BaseException) -> bool:
    """D73: infra-backed SecureStoreError carries an OSError/subprocess cause.

    Platform spawn/read/delete failures wrap OSError or
    subprocess.SubprocessError as __cause__/__context__. Malformed-data
    errors either chain ValueError (base64/JSON decode) or carry no cause
    with a malformed message. Only infra-backed errors report to Sentry.
    """
    seen: set[int] = set()
    stack: list[BaseException] = []
    cause = getattr(error, "__cause__", None)
    context = getattr(error, "__context__", None)
    if isinstance(cause, BaseException):
        stack.append(cause)
    if isinstance(context, BaseException):
        stack.append(context)
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (OSError, subprocess.SubprocessError)):
            # SecureStoreError itself is OSError; the cause chain holding
            # a distinct OSError/subprocess error proves infra failure.
            if current is not error:
                return True
        cause = getattr(current, "__cause__", None)
        context = getattr(current, "__context__", None)
        if isinstance(cause, BaseException):
            stack.append(cause)
        if isinstance(context, BaseException):
            stack.append(context)
    return False


def should_capture_secure_store_error(error: BaseException) -> bool:
    """D73: capture infra-backed errors, stay silent for malformed data."""
    if is_infra_secure_store_error(error):
        return True
    return "malformed" not in str(error).lower()


_WINDOWS_BLOB_LIMIT = 64 * 1024
_LINUX_SERVICE_SETUP = (
    "Start and unlock a Secret Service provider such as GNOME Keyring or "
    "Secret Service-enabled KWallet, then retry from your desktop session."
)
_LINUX_TOOL_MISSING = (
    "Linux secure storage is unavailable (secret-tool was not found). "
    "Install libsecret-tools (Debian/Ubuntu) or libsecret (Fedora/Arch). "
    + _LINUX_SERVICE_SETUP
)


def _read_capped_bytes(path: Path, limit: int) -> bytes:
    """Read a local secure blob with an oversize rejection."""
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise SecureStoreError("Secure value exceeds size limit.")
    return data


class SecretToolMissingError(SecureStoreError):
    """Linux has no ``secret-tool``; the user must install it."""


class SecretServiceUnavailableError(SecureStoreError):
    """Linux ``secret-tool`` ran but no unlocked Secret Service answered."""


class TokenCleanupPendingError(SecureStoreError):
    pass


class TokenCommitPendingError(SecureStoreError):
    """Credential secret durable but identity commit incomplete; retry."""

    def __init__(self, message: str = "", *, during_recovery: bool = False) -> None:
        super().__init__(message or "Secure credential commit is pending; retry.")
        self.during_recovery = during_recovery


class UncertainSecretStoreError(SecureStoreError):
    """Provider ran or may have run; mutation outcome is unknown.

    Callers must retain recovery state and retry instead of declaring
    an abort. Raised only after the availability check, so validation
    and tool-missing rejections stay plain SecureStoreError.
    """


class SecretStore(Protocol):
    def load(self, key: str) -> bytes | None: ...

    def save(self, key: str, secret: bytes) -> None: ...

    def delete(self, key: str) -> None: ...


_SECRET_MUTATION_LOCK = threading.RLock()


@contextmanager
def secret_store_lock(store: SecretStore | None, key: str) -> Iterator[None]:
    with _SECRET_MUTATION_LOCK:
        if isinstance(store, PlatformSecretStore):
            with store.lock(key):
                yield
        else:
            yield


@contextmanager
def token_store_lock(store: SecretStore | None, key: str, fallback: Path) -> Iterator[None]:
    fallback = fallback.resolve()
    with secret_store_lock(store, key), _file_lock(fallback.with_name(f".{fallback.name}.lock")):
        yield


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "r+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            if os.fstat(lock_file.fileno()).st_size == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _journal_global_lock_path(store: SecretStore | None) -> Path | None:
    """Cross-process file for journal serialization."""
    if not isinstance(store, PlatformSecretStore):
        return None
    try:
        sample = store._lock_path("__journal-global__")
    except Exception:
        return None
    return sample.parent / "journal-global.lock"


class SecretMutationJournal:
    """Serialize external mutations across commit/rollback + compensation.

    Lock order is thread, journal-global file, SQLite, per-key file.
    The outer journal holds thread and global across the inner SQLite
    transaction and the compensation after rollback. Per-key locks are
    held from first mutation until journal exit while global is held,
    so multi-key room and peer updates cannot deadlock.
    """

    def __init__(self, store: SecretStore) -> None:
        self._store = store
        self._snapshots: dict[str, bytes | None] = {}
        self._mutated: dict[str, bytes | None] = {}
        self._order: list[str] = []
        self._locks = ExitStack()
        self._thread_held = False

    def __enter__(self) -> SecretMutationJournal:
        _SECRET_MUTATION_LOCK.acquire()
        self._thread_held = True
        try:
            path = _journal_global_lock_path(self._store)
            if path is not None:
                self._locks.enter_context(_file_lock(path))
        except BaseException:
            _SECRET_MUTATION_LOCK.release()
            self._thread_held = False
            raise
        return self

    def __exit__(self, error_type: object, _error: object, _traceback: object) -> bool:
        try:
            if error_type is None:
                return False
            failures: list[BaseException] = []
            for key in reversed(self._order):
                try:
                    self._restore_key(key)
                except BaseException as error:
                    failures.append(error)
            if failures:
                raise SecureStoreError(
                    "Secure storage rollback failed after a transaction error."
                ) from failures[0]
            return False
        finally:
            self._release_locks()

    def save(self, key: str, secret: bytes) -> None:
        self._watch(key)
        self._store.save(key, secret)
        self._mutated[key] = secret

    def delete(self, key: str) -> None:
        self._watch(key)
        self._store.delete(key)
        self._mutated[key] = None

    def _watch(self, key: str) -> None:
        if key in self._snapshots:
            return
        self._locks.enter_context(secret_store_lock(self._store, key))
        self._snapshots[key] = self._store.load(key)
        self._order.append(key)

    def _restore_key(self, key: str) -> None:
        previous_secret = self._snapshots[key]
        if key not in self._mutated:
            if previous_secret is None:
                self._store.delete(key)
            else:
                self._store.save(key, previous_secret)
            return
        expected = self._mutated[key]
        try:
            current = self._store.load(key)
        except BaseException:
            current = expected
        if current != expected:
            return
        if previous_secret is None:
            self._store.delete(key)
        else:
            self._store.save(key, previous_secret)

    def _release_locks(self) -> None:
        try:
            self._locks.close()
        finally:
            if self._thread_held:
                _SECRET_MUTATION_LOCK.release()
                self._thread_held = False


_MACOS_ITEM_NOT_FOUND = -25300


@lru_cache(maxsize=1)
def _macos_frameworks() -> tuple[Any, Any]:
    security = ctypes.CDLL(
        "/System/Library/Frameworks/Security.framework/Security"
    )
    core = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    security.SecKeychainFindGenericPassword.restype = ctypes.c_int32
    security.SecKeychainAddGenericPassword.restype = ctypes.c_int32
    security.SecKeychainItemModifyAttributesAndData.restype = ctypes.c_int32
    security.SecKeychainItemDelete.restype = ctypes.c_int32
    security.SecKeychainItemFreeContent.restype = ctypes.c_int32
    core.CFRelease.argtypes = [ctypes.c_void_p]
    return security, core


def _macos_find(service: str, key: str) -> tuple[int, bytes | None, ctypes.c_void_p]:
    security, _core = _macos_frameworks()
    service_bytes = service.encode("utf-8")
    key_bytes = key.encode("utf-8")
    length = ctypes.c_uint32()
    data = ctypes.c_void_p()
    item = ctypes.c_void_p()
    status = security.SecKeychainFindGenericPassword(
        None,
        len(service_bytes),
        service_bytes,
        len(key_bytes),
        key_bytes,
        ctypes.byref(length),
        ctypes.byref(data),
        ctypes.byref(item),
    )
    secret = ctypes.string_at(data, length.value) if status == 0 else None
    if data.value:
        security.SecKeychainItemFreeContent(None, data)
    return status, secret, item


def _macos_release(item: ctypes.c_void_p) -> None:
    if item.value:
        _security, core = _macos_frameworks()
        core.CFRelease(item)


def _macos_require(operation: str, status: int) -> None:
    if status != 0:
        raise SecureStoreError(f"macOS Keychain {operation} failed with status {status}.")


def _macos_load(service: str, key: str) -> bytes | None:
    status, secret, item = _macos_find(service, key)
    try:
        if status == _MACOS_ITEM_NOT_FOUND:
            return None
        _macos_require("lookup", status)
        return secret
    finally:
        _macos_release(item)


def _macos_save(service: str, key: str, secret: bytes) -> None:
    status, _existing, item = _macos_find(service, key)
    security, _core = _macos_frameworks()
    buffer = ctypes.create_string_buffer(secret)
    try:
        if status == 0:
            result = security.SecKeychainItemModifyAttributesAndData(
                item, None, len(secret), ctypes.cast(buffer, ctypes.c_void_p)
            )
        elif status == _MACOS_ITEM_NOT_FOUND:
            service_bytes = service.encode("utf-8")
            key_bytes = key.encode("utf-8")
            created = ctypes.c_void_p()
            result = security.SecKeychainAddGenericPassword(
                None,
                len(service_bytes),
                service_bytes,
                len(key_bytes),
                key_bytes,
                len(secret),
                ctypes.cast(buffer, ctypes.c_void_p),
                ctypes.byref(created),
            )
            _macos_release(created)
        else:
            _macos_require("lookup before save", status)
            return
        _macos_require("save", result)
    finally:
        _macos_release(item)


def _macos_delete(service: str, key: str) -> None:
    status, _secret, item = _macos_find(service, key)
    try:
        if status == _MACOS_ITEM_NOT_FOUND:
            return
        _macos_require("lookup before delete", status)
        security, _core = _macos_frameworks()
        _macos_require("delete", security.SecKeychainItemDelete(item))
    finally:
        _macos_release(item)


class PlatformSecretStore:
    _SERVICE = "me.egigoka.pomodorough.iroh"

    def __init__(
        self,
        root: Path | None = None,
        *,
        service: str = _SERVICE,
        kind: str = "iroh",
        label: str = "Pomodorough Iroh",
    ) -> None:
        self.root = root or user_config_path(
            "pomodorough", appauthor=False, roaming=True
        ) / "iroh-secrets-v1"
        self.service = service
        self.kind = kind
        self.label = label

    def _lock_path(self, key: str) -> Path:
        if os.name == "nt":
            root, scope = self.root, key
        else:
            root = user_config_path("pomodorough", appauthor=False, roaming=True)
            namespace = self.service if sys_platform() == "darwin" else self.kind
            scope = f"{sys_platform()}\0{namespace}\0{key}"
        name = hashlib.sha256(scope.encode("utf-8")).hexdigest()
        return root / "secure-store-locks-v1" / f"{name}.lock"

    @contextmanager
    def lock(self, key: str) -> Iterator[None]:
        self._validate_key(key)
        with _file_lock(self._lock_path(key)):
            yield

    def availability(self) -> tuple[bool, str]:
        available, reason = self._tool_availability()
        if not available or os.name == "nt" or sys_platform() == "darwin":
            return available, reason
        # A missing item proves service access without writing or unlocking a vault.
        try:
            result = self._run(self._command("find", "availability:probe"))
            if result.returncode != 0 and not self._lookup_not_found(result):
                raise self._linux_service_error(result)
        except SecureStoreError as error:
            return False, str(error)
        return True, "Linux Secret Service reachable; unlock the keyring before saving credentials."

    def _tool_availability(self) -> tuple[bool, str]:
        if os.name == "nt":
            return True, "Windows Data Protection API ready"
        command = "security" if sys_platform() == "darwin" else "secret-tool"
        if shutil.which(command):
            return True, f"{command} secure storage ready"
        if command == "secret-tool":
            return False, _LINUX_TOOL_MISSING
        return False, f"{self.label} requires platform secure storage ({command} was not found)."

    def _require_tool(self) -> None:
        available, reason = self._tool_availability()
        if available:
            return
        if reason == _LINUX_TOOL_MISSING:
            raise SecretToolMissingError(reason)
        raise SecureStoreError(reason)

    def load(self, key: str) -> bytes | None:
        self._validate_key(key)
        if os.name == "nt":
            path = self._windows_path(key)
            try:
                encrypted = _read_capped_bytes(path, _WINDOWS_BLOB_LIMIT)
            except FileNotFoundError:
                return None
            except SecureStoreError:
                raise
            except OSError as error:
                raise SecureStoreError(f"Secure value could not be read: {error}") from error
            return self._windows_unprotect(encrypted)
        if sys_platform() == "darwin":
            return _macos_load(self.service, key)
        command = self._command("find", key)
        result = self._run(command)
        if result.returncode != 0:
            if self._lookup_not_found(result):
                return None
            raise self._linux_service_error(result)
        encoded = result.stdout.strip()
        if not encoded:
            return None
        try:
            return base64.b64decode(encoded, validate=True)
        except ValueError as error:
            raise SecureStoreError("Secure storage returned malformed data.") from error

    def save(self, key: str, secret: bytes) -> None:
        self._validate_key(key)
        if not isinstance(secret, bytes) or not secret:
            raise SecureStoreError("Secure value must contain bytes.")
        self._require_tool()
        try:
            self._save_after_availability(key, secret)
        except UncertainSecretStoreError:
            raise
        except SecureStoreError as error:
            # R50-D01: past availability the provider runs or may run,
            # so no SecureStoreError proves non-mutation. Chain the root
            # provider cause directly so cause-chain assertions keep
            # seeing the invocation result, and let the commit boundary
            # quarantine on the type.
            root = error.__cause__ if error.__cause__ is not None else error
            raise UncertainSecretStoreError(str(error)) from root

    def _save_after_availability(self, key: str, secret: bytes) -> None:
        if os.name == "nt":
            self._write_private(self._windows_path(key), self._windows_protect(secret))
            return
        if sys_platform() == "darwin":
            _macos_save(self.service, key, secret)
            return
        encoded = base64.b64encode(secret).decode("ascii")
        result = self._run(self._command("save", key), input_text=encoded)
        if result.returncode != 0:
            raise self._linux_service_error(result)

    def delete(self, key: str) -> None:
        self._validate_key(key)
        if os.name == "nt":
            try:
                self._windows_path(key).unlink()
            except FileNotFoundError:
                # D28: delete is idempotent; missing means already gone,
                # so success (not an error) and no Sentry signal.
                pass
            except OSError as error:
                raise SecureStoreError(f"Secure value could not be deleted: {error}") from error
            return
        if sys_platform() == "darwin":
            _macos_delete(self.service, key)
            return
        self._require_tool()
        result = self._run(self._command("delete", key))
        # secret-tool clear also exits silently with 1 when nothing matched.
        if self._lookup_not_found(result) and not result.stdout:
            lookup = self._run(self._command("find", key))
            if self._lookup_not_found(lookup) and not lookup.stdout:
                return
            if lookup.returncode != 0:
                raise self._linux_service_error(lookup)
        if result.returncode != 0:
            raise self._linux_service_error(result)

    @staticmethod
    def _linux_service_error(result: subprocess.CompletedProcess[str]) -> SecureStoreError:
        detail = result.stderr.strip() or "Secret Service rejected the operation."
        error = SecretServiceUnavailableError(
            f"Linux secure storage is unavailable: {detail} {_LINUX_SERVICE_SETUP}"
        )
        error.__cause__ = subprocess.CalledProcessError(result.returncode, result.args)
        return error

    def _command(self, operation: str, key: str) -> list[str]:
        if sys_platform() == "darwin":
            if operation == "find":
                return [
                    "security", "find-generic-password", "-s", self.service,
                    "-a", key, "-w",
                ]
            if operation == "save":
                return [
                    "security", "add-generic-password", "-U", "-s", self.service,
                    "-a", key, "-w",
                ]
            return [
                "security", "delete-generic-password", "-s", self.service,
                "-a", key,
            ]
        attributes = ["service", "pomodorough", "kind", self.kind, "key", key]
        if operation == "find":
            return ["secret-tool", "lookup", *attributes]
        if operation == "save":
            return ["secret-tool", "store", f"--label={self.label}", *attributes]
        return ["secret-tool", "clear", *attributes]

    @staticmethod
    def _lookup_not_found(result: subprocess.CompletedProcess[str]) -> bool:
        if sys_platform() == "darwin":
            return result.returncode == 44
        return result.returncode == 1 and not result.stderr.strip()

    def _run(
        self, command: list[str], *, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                command,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except FileNotFoundError as error:
            if command[0] != "secret-tool":
                raise SecureStoreError(f"Platform secure storage failed: {error}") from error
            raise SecretToolMissingError(_LINUX_TOOL_MISSING) from error
        except (OSError, subprocess.SubprocessError) as error:
            if command[0] == "secret-tool":
                raise SecretServiceUnavailableError(
                    f"Platform secure storage failed: {error} {_LINUX_SERVICE_SETUP}"
                ) from error
            raise SecureStoreError(f"Platform secure storage failed: {error}") from error

    def _validate_key(self, key: str) -> None:
        if not isinstance(key, str) or not key or len(key.encode("utf-8")) > 512:
            raise SecureStoreError("Secure storage key is invalid.")

    def _windows_path(self, key: str) -> Path:
        name = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.root / name

    @staticmethod
    def _windows_protect(secret: bytes) -> bytes:
        return _windows_crypt(secret, protect=True)

    @staticmethod
    def _windows_unprotect(secret: bytes) -> bytes:
        return _windows_crypt(secret, protect=False)

    @staticmethod
    def _write_private(path: Path, secret: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary = Path(temporary_name)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                descriptor = -1
                output.write(secret)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _windows_crypt(secret: bytes, *, protect: bool) -> bytes:
    if os.name != "nt":
        raise SecureStoreError("Windows Data Protection API is unavailable.")
    source_buffer = ctypes.create_string_buffer(secret)
    source = _DataBlob(
        len(secret), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte))
    )
    target = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    function = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    arguments = (
        ctypes.byref(source),
        None,
        None,
        None,
        None,
        0x1,
        ctypes.byref(target),
    )
    if not function(*arguments):
        raise SecureStoreError("Windows Data Protection API rejected secure credentials.")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)


def sys_platform() -> str:
    import sys

    return sys.platform


__all__ = [
    "PlatformSecretStore",
    "SecretMutationJournal",
    "SecureStoreError",
    "UncertainSecretStoreError",
    "is_infra_secure_store_error",
    "should_capture_secure_store_error",
]
