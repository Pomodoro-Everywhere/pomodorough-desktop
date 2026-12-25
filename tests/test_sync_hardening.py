from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtNetwork import QNetworkRequest

from pomodorough.core import rebuild_optimistic
from pomodorough.network_revision import RevisionStream
from pomodorough.storage import Store
from pomodorough.synchronization_controller import (
    SynchronizationContext,
    SynchronizationController,
    SynchronizationPorts,
)
from pomodorough.controller_outcomes import Synchronize


class DesktopSyncHardeningTests(unittest.TestCase):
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

    def test_in_flight_revision_echo_is_coalesced_until_sync_commits(self) -> None:
        sync_calls = 0
        state = {"revision": 16, "busy": True}

        def do_sync() -> None:
            nonlocal sync_calls
            sync_calls += 1

        store = Mock()
        store.apply_sync.return_value = []
        store.has_sendable_sync_operations.return_value = False
        cloud = Mock()
        type(cloud).busy = property(lambda _: state["busy"])
        strings = Mock()

        controller = SynchronizationController(
            SynchronizationPorts(
                context=lambda: SynchronizationContext(
                    store=store,
                    cloud=cloud,
                    iroh=None,
                    strings=strings,
                    closed=False,
                    revision=state["revision"],
                    replication_mode="centralized",
                    iroh_join_pending=False,
                    history_resolution_active=False,
                ),
                apply_outcome=lambda outcome: None,
                response_timing=lambda _: {},
                activate_persisted_resolution=lambda: False,
                continue_history_resolution=lambda: None,
                retry_sync=lambda: None,
                synchronize=do_sync,
                iroh_failure=lambda _: None,
            )
        )
        controller.sync_request = {"lastRevision": 16}

        # SSE echoes revision 17 while our own sync is still in flight.
        controller.remote_revision_available(17)
        self.assertEqual(sync_calls, 0)
        self.assertEqual(controller.hinted_revision, 17)

        # Our sync commits revision 17: no follow-up sync needed.
        state["revision"] = 17
        state["busy"] = False
        outcome = controller.apply_sync({"revision": 17})
        self.assertNotIn(Synchronize, tuple(map(type, outcome.effects)))

        # If a newer revision (19) arrived while in flight for 18, follow up once.
        state["busy"] = True
        controller.sync_request = {"lastRevision": 17}
        controller.remote_revision_available(19)
        state["revision"] = 18
        state["busy"] = False
        outcome2 = controller.apply_sync({"revision": 18})
        self.assertIn(Synchronize, tuple(map(type, outcome2.effects)))

    def test_revision_stream_parses_retry_after_header(self) -> None:
        reply = Mock()
        reply.rawHeader.return_value = b"30"
        self.assertEqual(RevisionStream._parse_retry_after_ms(reply), 30_000)
        reply.rawHeader.return_value = b""
        self.assertIsNone(RevisionStream._parse_retry_after_ms(reply))

    def test_completions_up_to_date_handles_unset_completion_error(self) -> None:
        from types import SimpleNamespace
        from pomodorough.ui_controller import ApplicationController

        class ColdWindow(ApplicationController):
            def __init__(self) -> None:
                pass

        window = ColdWindow()
        batch = SimpleNamespace(changes=[], incarnation="inc-1")
        self.assertFalse(window._completions_up_to_date(batch, revision=5))
        window._synced_completion_key = ("inc-1", 5)
        self.assertTrue(window._completions_up_to_date(batch, revision=5))
        window._completion_error = "Retry"
        self.assertFalse(window._completions_up_to_date(batch, revision=5))


if __name__ == "__main__":
    unittest.main()
