from __future__ import annotations

import base64
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import FunctionType, SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

from pomodorough import secure_store
from pomodorough.secure_store import (
    PlatformSecretStore,
    SecretMutationJournal,
    SecureStoreError,
)


@contextmanager
def posix_store_platform(platform):
    """Select a POSIX vault on any host without changing native file locking.

    The store checks ``os.name`` for Windows before it reads ``sys.platform``,
    so a mocked macOS or Linux platform on a Windows host needs a POSIX
    ``os.name`` too. The file lock keeps the host's ``os`` module, so it still
    uses ``msvcrt`` on Windows.
    """
    lock_function = secure_store._file_lock.__wrapped__
    native_lock = FunctionType(lock_function.__code__, {**lock_function.__globals__, "os": os})
    adapter_os = SimpleNamespace(**{**vars(os), "name": "posix"})
    with ExitStack() as stack:
        stack.enter_context(patch.object(secure_store, "os", adapter_os))
        stack.enter_context(patch.object(secure_store, "_file_lock", contextmanager(native_lock)))
        stack.enter_context(patch.object(secure_store, "sys_platform", return_value=platform))
        yield


@contextmanager
def linux_secret_store(root):
    """Select the Linux vault without changing pathlib or native file locking."""
    with ExitStack() as stack:
        stack.enter_context(posix_store_platform("linux"))
        stack.enter_context(patch.object(secure_store, "user_config_path", return_value=root))
        for name in ("_macos_load", "_macos_save", "_macos_delete"):
            stack.enter_context(patch.object(secure_store, name, side_effect=AssertionError("Native Keychain access")))
        for name in ("_windows_path", "_windows_protect", "_windows_unprotect"):
            stack.enter_context(patch.object(PlatformSecretStore, name, side_effect=AssertionError("Native DPAPI access")))
        yield


class PlatformSecretStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = PlatformSecretStore(self.root)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_linux_store_roundtrip_uses_scoped_attributes_and_base64(self) -> None:
        encoded = base64.b64encode(b"room capability").decode("ascii")
        responses = [
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, encoded + "\n", ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
        with (
            linux_secret_store(self.root),
            patch("pomodorough.secure_store.shutil.which", return_value="/bin/secret-tool"),
            patch("pomodorough.secure_store.subprocess.run", side_effect=responses) as run,
        ):
            self.store.save("room:alpha", b"room capability")
            loaded = self.store.load("room:alpha")
            self.store.delete("room:alpha")

        self.assertEqual(loaded, b"room capability")
        calls = run.call_args_list
        self.assertEqual(calls[0].kwargs["input"], encoded)
        self.assertEqual(calls[1].args[0][:2], ["secret-tool", "lookup"])
        self.assertEqual(calls[2].args[0][:2], ["secret-tool", "clear"])
        self.assertIn("room:alpha", calls[0].args[0])

    def test_malformed_platform_value_fails_closed(self) -> None:
        response = subprocess.CompletedProcess([], 0, "not base64!", "")
        with (
            linux_secret_store(self.root),
            patch("pomodorough.secure_store.subprocess.run", return_value=response),
            self.assertRaisesRegex(SecureStoreError, "malformed data"),
        ):
            self.store.load("endpoint-key")

    def test_missing_platform_value_returns_none(self) -> None:
        response = subprocess.CompletedProcess([], 1, "", "")
        with (
            linux_secret_store(self.root),
            patch("pomodorough.secure_store.subprocess.run", return_value=response),
        ):
            self.assertIsNone(self.store.load("endpoint-key"))

    def test_failed_journal_lookup_aborts_before_mutating_existing_secret(self) -> None:
        response = subprocess.CompletedProcess([], 1, "", "keyring is locked")
        with (
            linux_secret_store(self.root),
            patch("pomodorough.secure_store.shutil.which", return_value="/bin/secret-tool"),
            patch("pomodorough.secure_store.subprocess.run", return_value=response) as run,
            self.assertRaisesRegex(SecureStoreError, "keyring is locked"),
            SecretMutationJournal(self.store) as journal,
        ):
            journal.save("existing-key", b"replacement")

        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:2], ["secret-tool", "lookup"])

    def test_rejected_save_preserves_platform_error(self) -> None:
        response = subprocess.CompletedProcess([], 1, "", "keyring is locked")
        with (
            linux_secret_store(self.root),
            patch("pomodorough.secure_store.shutil.which", return_value="/bin/secret-tool"),
            patch("pomodorough.secure_store.subprocess.run", return_value=response),
            self.assertRaisesRegex(SecureStoreError, "keyring is locked"),
        ):
            self.store.save("endpoint-key", b"secret")

    def test_silent_clear_requires_confirmed_absence(self) -> None:
        missing = subprocess.CompletedProcess([], 1, "", "")
        with (
            linux_secret_store(self.root),
            patch("pomodorough.secure_store.shutil.which", return_value="/bin/secret-tool"),
            patch("pomodorough.secure_store.subprocess.run", side_effect=[missing, missing]) as run,
        ):
            self.store.delete("endpoint-key")
        clear, lookup = [call.args[0] for call in run.call_args_list]
        self.assertEqual(clear[:2], ["secret-tool", "clear"])
        self.assertEqual(lookup, ["secret-tool", "lookup", *clear[2:]])

    def test_silent_clear_rejects_retained_or_inaccessible_value(self) -> None:
        for lookup in (
            subprocess.CompletedProcess([], 0, "eA==", ""),
            subprocess.CompletedProcess([], 1, "", "locked"),
        ):
            with (
                linux_secret_store(self.root),
                patch("pomodorough.secure_store.shutil.which", return_value="/bin/secret-tool"),
                patch("pomodorough.secure_store.subprocess.run", side_effect=[
                    subprocess.CompletedProcess([], 1, "", ""), lookup,
                ]),
                self.assertRaises(SecureStoreError),
            ):
                self.store.delete("endpoint-key")

    def test_rejected_delete_preserves_platform_error(self) -> None:
        response = subprocess.CompletedProcess([], 1, "", "keyring is locked")
        with (
            linux_secret_store(self.root),
            patch("pomodorough.secure_store.shutil.which", return_value="/bin/secret-tool"),
            patch("pomodorough.secure_store.subprocess.run", return_value=response),
            self.assertRaisesRegex(SecureStoreError, "keyring is locked"),
        ):
            self.store.delete("endpoint-key")

    def test_unavailable_store_rejects_save_without_spawning_process(self) -> None:
        with (
            linux_secret_store(self.root),
            patch("pomodorough.secure_store.shutil.which", return_value=None),
            patch("pomodorough.secure_store.subprocess.run") as run,
        ):
            available, reason = self.store.availability()
            with self.assertRaisesRegex(SecureStoreError, "secret-tool was not found"):
                self.store.save("endpoint-key", b"secret")

        self.assertFalse(available)
        self.assertIn("secret-tool", reason)
        run.assert_not_called()

    def test_unavailable_store_rejects_delete_without_spawning_process(self) -> None:
        with (
            linux_secret_store(self.root),
            patch("pomodorough.secure_store.shutil.which", return_value=None),
            patch("pomodorough.secure_store.subprocess.run") as run,
            self.assertRaisesRegex(SecureStoreError, "secret-tool was not found"),
        ):
            self.store.delete("endpoint-key")

        run.assert_not_called()

    def test_invalid_keys_and_values_fail_before_platform_access(self) -> None:
        with patch("pomodorough.secure_store.subprocess.run") as run:
            for key in ("", b"bytes", "x" * 513):
                with self.subTest(key=key), self.assertRaises(SecureStoreError):
                    self.store.load(key)  # type: ignore[arg-type]
            for value in (b"", "text"):
                with self.subTest(value=value), self.assertRaises(SecureStoreError):
                    self.store.save("valid", value)  # type: ignore[arg-type]
        run.assert_not_called()

    def test_private_write_replaces_value_with_owner_only_permissions(self) -> None:
        path = self.root / "nested" / "credential"
        PlatformSecretStore._write_private(path, b"first")
        PlatformSecretStore._write_private(path, b"second")

        self.assertEqual(path.read_bytes(), b"second")
        if os.name != "nt" and hasattr(os, "fchmod"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])

    def test_process_failures_are_reported_as_secure_store_errors(self) -> None:
        with patch(
            "pomodorough.secure_store.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["secret-tool"], 15),
        ), self.assertRaisesRegex(SecureStoreError, "Platform secure storage failed"):
            self.store._run(["secret-tool", "lookup"])

    def test_macos_save_uses_in_process_keychain_api(self) -> None:
        with (
            patch.object(secure_store, "os", SimpleNamespace(**{**vars(os), "name": "posix"})),
            patch("pomodorough.secure_store.sys_platform", return_value="darwin"),
            patch.object(self.store, "_tool_availability", return_value=(True, "ready")),
            patch("pomodorough.secure_store._macos_save") as save,
            patch("pomodorough.secure_store.subprocess.run") as run,
        ):
            self.store.save("endpoint-key", b"secret")

        save.assert_called_once_with(
            self.store.service, "endpoint-key", b"secret"
        )
        run.assert_not_called()

    def test_interleaved_lookup_cannot_redirect_another_secret_save(self) -> None:
        def availability():
            self.store.load("active-session")
            return True, "ready"

        with (
            linux_secret_store(self.root),
            patch.object(self.store, "_tool_availability", side_effect=availability),
            patch.object(self.store, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
        ):
            self.store.save("pending-revocations", b"captured-session")

        self.assertEqual(run.call_args_list[0].args[0][-1], "active-session")
        self.assertEqual(run.call_args_list[1].args[0][-1], "pending-revocations")


class LinuxSecretStoreFixtureTests(unittest.TestCase):
    def test_adapter_isolation_preserves_paths_and_each_host_lock_branch(self) -> None:
        real_name = os.name
        real_path_type = type(Path())
        for host in ("posix", "nt"):
            windows = SimpleNamespace(locking=Mock(), LK_LOCK=1, LK_UNLCK=0)
            posix = SimpleNamespace(flock=Mock(), LOCK_EX=2, LOCK_UN=8)
            host_os = SimpleNamespace(**{**vars(os), "name": host})
            with (
                self.subTest(host=host),
                tempfile.TemporaryDirectory() as directory,
                patch(f"{__name__}.os", host_os),
                patch.object(secure_store, "os", host_os),
                patch.dict("sys.modules", {"msvcrt": windows, "fcntl": posix}),
                linux_secret_store(Path(directory)),
                patch.object(secure_store.shutil, "which", return_value="secret-tool"),
                patch.object(PlatformSecretStore, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
            ):
                store = PlatformSecretStore(Path(directory))
                self.assertIs(type(Path(directory)), real_path_type)
                self.assertEqual(__import__("os").name, real_name)
                with store.lock("session"):
                    store.save("session", b"synthetic")
                    self.assertIsNone(store.load("session"))
                    store.delete("session")
                self.assertEqual([entry.args[0][1] for entry in run.call_args_list], ["store", "lookup", "clear"])
                primitive = windows.locking if host == "nt" else posix.flock
                expected = [call(ANY, 1, 1), call(ANY, 0, 1)] if host == "nt" else [call(ANY, 2), call(ANY, 8)]
                self.assertEqual(primitive.call_args_list, expected)
                (posix.flock if host == "nt" else windows.locking).assert_not_called()
                self.assertEqual(store._lock_path("session").read_bytes(), b"\0" if host == "nt" else b"")
                run.return_value = subprocess.CompletedProcess([], 1, "", "keyring is locked")
                for operation, arguments in ((store.save, ("session", b"synthetic")),
                                             (store.load, ("session",)), (store.delete, ("session",))):
                    with self.assertRaisesRegex(SecureStoreError, "keyring is locked"):
                        operation(*arguments)


class MemorySecretStore:
    def __init__(self, values: dict[str, bytes]) -> None:
        self.values = dict(values)
        self.fail_save_key: str | None = None

    def load(self, key: str) -> bytes | None:
        return self.values.get(key)

    def save(self, key: str, value: bytes) -> None:
        if key == self.fail_save_key:
            raise OSError("restore failed")
        self.values[key] = value

    def delete(self, key: str) -> None:
        self.values.pop(key, None)


class SecretMutationJournalTests(unittest.TestCase):
    def test_successful_journal_commits_external_mutations(self) -> None:
        store = MemorySecretStore({"existing": b"before", "deleted": b"remove"})

        with SecretMutationJournal(store) as journal:
            journal.save("existing", b"after")
            journal.save("created", b"new")
            journal.delete("deleted")

        self.assertEqual(store.values, {"existing": b"after", "created": b"new"})

    def test_failed_transaction_restores_original_values_and_removes_new_keys(self) -> None:
        original = {"existing": b"before", "deleted": b"remove"}
        store = MemorySecretStore(original)

        with (
            self.assertRaisesRegex(RuntimeError, "transaction failed"),
            SecretMutationJournal(store) as journal,
        ):
            journal.save("existing", b"first")
            journal.save("existing", b"second")
            journal.save("created", b"new")
            journal.delete("deleted")
            raise RuntimeError("transaction failed")

        self.assertEqual(store.values, original)

    def test_rollback_failure_is_explicit_and_preserves_its_cause(self) -> None:
        store = MemorySecretStore({"existing": b"before"})

        with (
            self.assertRaisesRegex(SecureStoreError, "rollback failed") as raised,
            SecretMutationJournal(store) as journal,
        ):
            journal.save("existing", b"after")
            store.fail_save_key = "existing"
            raise RuntimeError("transaction failed")

        self.assertIsInstance(raised.exception.__cause__, OSError)
        self.assertEqual(store.values["existing"], b"after")


if __name__ == "__main__":
    unittest.main()
