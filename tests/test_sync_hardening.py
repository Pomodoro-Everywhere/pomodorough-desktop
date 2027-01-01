from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QObject, Qt

from pomodorough.core import rebuild_optimistic
from pomodorough.network import CloudService
from pomodorough.network_revision import RevisionStream
from pomodorough.storage import Store


class DesktopSyncHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_automatic_finish_uses_server_clock_offset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "pomo.sqlite")
            try:
                base_physical = 1_700_000_000_000
                skew_ms = 14_000
                server_start = base_physical + skew_ms
                durations = {"focus": 1_500_000, "short_break": 60_000, "long_break": 900_000}
                start = store.queue_command(
                    "start", None, "short_break", durations, now_ms=base_physical
                )
                self.assertIsNotNone(start)
                timer, _history = rebuild_optimistic(None, [], [start])
                # Configure a +14s server clock sample (local clock 14s behind server).
                sample = {
                    "offsetMs": skew_ms,
                    "uncertaintyMs": 20,
                    "acquiredPhysicalMs": base_physical,
                    "acquiredMonotonicMs": 1_000,
                    "acquiredTrustedMs": server_start,
                }
                with store._immediate_transaction():
                    store._set_meta("serverClockSample", sample)
                store._trusted_time_anchor = None
                # Automatic finish passes local projection_now_ms (60s after local start)
                # while keeping use_server_clock=True.
                finish_local_ms = base_physical + 60_000
                with patch("pomodorough.storage.time.monotonic_ns", return_value=61_000 * 1_000_000):
                    command = store.queue_command(
                        "finish",
                        timer,
                        "short_break",
                        durations,
                        now_ms=finish_local_ms,
                        automatic=True,
                        use_server_clock=True,
                    )
                self.assertIsNotNone(command)
                # occurredAt must reflect server clock (+14s), not raw skewed local clock.
                self.assertEqual(command["occurredAt"], "2023-11-14T22:14:34.000Z")
            finally:
                store.close()

    def test_revision_stream_parses_retry_after_header(self) -> None:
        reply = Mock()
        reply.rawHeader.return_value = b"30"
        self.assertEqual(RevisionStream._parse_retry_after_ms(reply), 30_000)
        reply.rawHeader.return_value = b""
        self.assertIsNone(RevisionStream._parse_retry_after_ms(reply))
        for header, expected_ms in (
            (b"0", 1_000),
            (b"0030", 30_000),
            (b"301", 300_000),
            (b"9" * 5_000, 300_000),
        ):
            with self.subTest(length=len(header)):
                reply.rawHeader.return_value = header
                self.assertEqual(RevisionStream._parse_retry_after_ms(reply), expected_ms)

    def test_reconnect_waits_at_least_the_server_retry_after(self) -> None:
        parent = QObject()
        stream = RevisionStream(parent, "https://example.test", lambda: None, lambda _upper: 0)
        try:
            stream.schedule_reconnect()
            self.assertEqual(stream.reconnect_timer.interval(), 1_000)
            stream.schedule_reconnect(30_000)
            self.assertEqual(stream.reconnect_timer.interval(), 30_000)
            self.assertEqual(stream.reconnect_timer.timerType(), Qt.TimerType.PreciseTimer)
            # A short hint never undercuts the client's own backoff.
            stream.schedule_reconnect(1_000)
            self.assertEqual(stream.reconnect_timer.interval(), 4_000)
        finally:
            stream.stop()

    def _signed_in_cloud(self) -> CloudService:
        cloud = CloudService("device-1", "https://example.test", token_store=Mock())
        self.addCleanup(cloud.shutdown)
        cloud._state.authenticated = True
        cloud._state.access_token = "tok"
        cloud._revisions.account_generation = cloud._state.account_generation
        return cloud

    def test_server_retry_after_outlives_syncs_and_route_changes(self) -> None:
        cloud = self._signed_in_cloud()
        timer = cloud._revisions.reconnect_timer
        with (
            patch.object(cloud._accounts, "require_authentication_ready"),
            patch.object(cloud._revisions, "start") as start,
            patch("pomodorough.network_revision.time.monotonic", return_value=100.0) as clock,
        ):
            cloud._schedule_revision_reconnect(30_000)
            cloud.start_revision_stream()
            start.assert_not_called()
            self.assertTrue(timer.isActive())
            # Leaving the cloud route stops the timer. Coming back waits for the rest.
            cloud.cancel_restore()
            self.assertFalse(timer.isActive())
            cloud._restore_enabled = True
            clock.return_value = 110.0
            cloud.start_revision_stream()
            start.assert_not_called()
            self.assertEqual(timer.interval(), 20_000)
            # The elapsed delay lets its own timer reopen the stream.
            clock.return_value = 130.0
            timer.timeout.emit()
            start.assert_called_once()

    def test_only_the_server_delay_of_this_account_blocks_a_reopen(self) -> None:
        cloud = self._signed_in_cloud()
        with (
            patch.object(cloud._accounts, "require_authentication_ready"),
            patch.object(cloud._revisions, "start") as start,
        ):
            # The client's own backoff is not a server limit, so a sync may reopen.
            cloud._schedule_revision_reconnect()
            cloud.start_revision_stream()
            start.assert_called_once()
            start.reset_mock()
            cloud._schedule_revision_reconnect(30_000)
            cloud._state.account_generation += 1
            cloud.start_revision_stream()
            start.assert_called_once()

    def _sign_in(self, cloud: CloudService, account_id: str) -> None:
        def succeed(_work, done, _failed) -> None:
            done({"id": account_id})

        with patch.object(cloud, "_start", side_effect=succeed):
            cloud.login()

    def test_sign_in_after_expiry_keeps_only_the_delay_of_the_same_account(self) -> None:
        for next_account, reopens in (("account-a", False), ("account-b", True)):
            with self.subTest(next_account=next_account):
                cloud = self._signed_in_cloud()
                with (
                    patch.object(cloud._accounts, "require_authentication_ready"),
                    patch.object(cloud._revisions, "start") as start,
                ):
                    self._sign_in(cloud, "account-a")
                    start.reset_mock()
                    cloud._schedule_revision_reconnect(300_000)
                    cloud._expire_session()
                    self._sign_in(cloud, next_account)
                    # The test login installs no token, so restore it for the reopen.
                    cloud._state.access_token = "tok"
                    cloud.start_revision_stream()
                    self.assertEqual(start.called, reopens)

    def test_a_failed_account_deletion_keeps_the_server_delay(self) -> None:
        cloud = self._signed_in_cloud()
        with (
            patch.object(cloud._accounts, "require_authentication_ready"),
            patch.object(cloud._accounts, "_retry_deletion_cleanup_locked"),
            patch.object(cloud._accounts, "_capture_deletion_identity_locked"),
            patch.object(
                cloud._accounts, "_deletion_cleanup_pending_locked", return_value=False
            ),
            patch.object(cloud._revisions, "start") as start,
        ):
            cloud.start_revision_stream()
            start.reset_mock()
            cloud._schedule_revision_reconnect(30_000)
            credentials = cloud._begin_account_deletion("DELETE")
            self.assertIsNotNone(credentials)
            cloud.stop_revision_stream()
            cloud._account_deletion_failed(RuntimeError("offline"), credentials)
            start.assert_not_called()
            self.assertTrue(cloud._revisions.reconnect_timer.isActive())

    def test_stopping_a_rate_limited_reply_keeps_its_retry_after(self) -> None:
        cloud = self._signed_in_cloud()
        reply = Mock()
        reply.rawHeader.return_value = b"30"
        cloud._revisions.state.reply = reply
        cloud.stop_revision_stream()
        reply.abort.assert_called_once()
        self.assertTrue(
            cloud._revisions.wait_out_server_delay(cloud._state.account_generation)
        )


if __name__ == "__main__":
    unittest.main()
