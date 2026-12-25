from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from PySide6.QtWidgets import QApplication

from pomodorough import dial_spec
from pomodorough.core import (
    CANONICAL_DURATION_MAX_MS,
    elapsed_ms,
    flow_lap_progress,
    format_flow_overtime,
    in_flow_overtime,
)
from pomodorough.history_timetable import Session
from pomodorough.iroh_protocol import (
    ALPN,
    INVITE_PREFIX,
    PROTOCOL_VERSION,
    IrohProtocolError,
    UnsupportedInviteVersionError,
    b64url_encode,
    create_invite,
    parse_invite,
    room_id_for_secret,
    validate_record,
)
from pomodorough.localization import Strings
from pomodorough.storage import Store, utc_timestamp
from pomodorough.terminal import LocalTimer
from pomodorough.timer_screen import TimerScreen
from pomodorough.tui import build_lines
from pomodorough.ui_views import TimerRenderState
from test_real_breaks import _window


def ensure_application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _v1_invite(secret: bytes) -> str:
    payload = json.dumps(
        {
            "v": 1,
            "roomId": room_id_for_secret(secret),
            "endpointTicket": "endpoint-ticket",
            "roomSecret": b64url_encode(secret),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return INVITE_PREFIX + b64url_encode(payload)


class FlowModeAndBreakLengthTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = Store(self.root / "store.db")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_open_ended_flag_only_written_true_on_focus_start(self) -> None:
        durations = self.store.load()["settings"]["durationsMs"]
        start = self.store.queue_command(
            "start", None, "focus", durations, now_ms=1_786_000_000_000, open_ended=True
        )
        assert start is not None
        self.assertTrue(start["openEnded"])
        normal_store = Store(self.root / "normal.db")
        try:
            normal = normal_store.queue_command(
                "start", None, "focus", durations, now_ms=1_786_000_000_000, open_ended=False
            )
            assert normal is not None
            self.assertNotIn("openEnded", normal)
            brk = normal_store.queue_command(
                "start", None, "short_break", durations, now_ms=1_786_000_001_000, open_ended=True
            )
            assert brk is not None
            self.assertNotIn("openEnded", brk)
        finally:
            normal_store.close()

    def test_open_ended_focus_never_auto_finishes_at_zero_and_caps_at_4h(self) -> None:
        t0 = 1_786_000_000_000
        local = LocalTimer(self.store)
        local.issue("start", phase="focus", now_ms=t0, open_ended=True)
        # 32 min 20 s elapsed on a 25 min plan -> still running in Flow (+07:20)
        past_plan = t0 + 1_940_000
        state = local.state(now_ms=past_plan, auto_finish=True)
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["elapsedMs"], 1_940_000)
        self.assertEqual(state["remainingMs"], 0)
        self.assertEqual(state["display"]["remaining"], "+07:20")
        self.assertEqual(state["display"]["phaseLabel"], "Flow")
        self.assertAlmostEqual(state["display"]["progress"], flow_lap_progress(1_940_000, 1_500_000))
        # TUI renders FLOW and +07:20
        tui_text = "\n".join(build_lines(state, [], 80))
        self.assertIn("FLOW", tui_text)
        self.assertIn("+07:20", tui_text)
        # At 4 hours (14,400,000 ms), Core completes automatically.
        at_cap = t0 + CANONICAL_DURATION_MAX_MS
        capped = local.state(now_ms=at_cap, auto_finish=False)
        self.assertEqual(capped["status"], "completed")
        self.assertEqual(capped["elapsedMs"], CANONICAL_DURATION_MAX_MS)

    def test_break_after_open_ended_focus_scales_via_core(self) -> None:
        t0 = 1_786_000_000_000
        durations = self.store.load()["settings"]["durationsMs"]
        self.store.queue_command(
            "start", None, "focus", durations, now_ms=t0, open_ended=True
        )
        # Finish after 50 minutes on a 25 minute plan -> short break scales 5 -> 10 min
        state = self.store.load(projection=True)
        running = self.store.projected_state(now_ms=t0 + 3_000_000, state=state).canonical_timer
        self.store.queue_command(
            "finish", running, "focus", durations, now_ms=t0 + 3_000_000
        )
        self.store.set_selected_phase("short_break")
        brk_start = self.store.queue_command(
            "start", None, "short_break", durations, now_ms=t0 + 3_001_000
        )
        assert brk_start is not None
        self.assertEqual(brk_start["plannedDurationMs"], 600_000)

    def test_start_estimated_row_omits_fabricated_start_time(self) -> None:
        strings = Strings()
        row = {
            "id": "hist-1",
            "timerId": "timer-1",
            "phase": "focus",
            "status": "completed",
            "plannedDurationMs": 1_500_000,
            "elapsedMs": 1_500_000,
            "startedAt": "2026-12-23T09:00:00Z",
            "endedAt": "2026-12-23T09:25:00Z",
            "startEstimated": True,
        }
        session = Session.retained([row])[0]
        description = session.description(strings, {})
        self.assertIn("Ended", description)
        self.assertNotIn("–", description)

    def test_flow_helpers_and_presentation_use_dusk_and_finish_primary(self) -> None:
        ensure_application()
        strings = Strings()
        t0 = 1_786_000_000_000
        timer = {
            "id": "timer-flow-1",
            "phase": "focus",
            "status": "running",
            "plannedDurationMs": 1_500_000,
            "elapsedAtAnchorMs": 0,
            "anchorAt": utc_timestamp(t0),
            "openEnded": True,
        }
        elapsed = elapsed_ms(timer, t0 + 1_940_000)
        self.assertEqual(elapsed, 1_940_000)
        self.assertTrue(in_flow_overtime(timer, elapsed))
        self.assertEqual(format_flow_overtime(elapsed - 1_500_000), "+07:20")
        state = TimerScreen.presentation(
            timer,
            selected_phase="focus",
            settings={"durationsMs": {"focus": 1_500_000, "short_break": 300_000, "long_break": 900_000}},
            now_ms=t0 + 1_940_000,
        )
        self.assertIsInstance(state, TimerRenderState)
        self.assertTrue(state.in_flow)
        self.assertEqual(state.display_phase_id, "dusk")
        self.assertEqual(state.display_time_text, "+07:20")
        screen = TimerScreen(strings, {"durationsMs": {"focus": 1_500_000, "short_break": 300_000, "long_break": 900_000}})
        screen.render_clock(state, [], focus_count=0)
        screen.render_controls(state, selected_phase="focus", mutations_enabled=True, sound_active=False)
        self.assertEqual(screen.clock.phase_id, "dusk")
        self.assertEqual(screen.clock.time_text, "+07:20")
        self.assertEqual(screen.clock.phase_text, "FLOW")
        self.assertEqual(screen.primary_button.text(), strings.text("status.finish"))
        self.assertEqual(screen.finish_button.text(), strings.text("status.primary.pause"))
        self.assertEqual(dial_spec.DUSK.ring, "#f5d05b")


class IrohProtocolV2Tests(unittest.TestCase):
    def test_v2_constants_and_invite_round_trip(self) -> None:
        self.assertEqual(PROTOCOL_VERSION, 2)
        self.assertEqual(ALPN, b"me.egigoka.pomodorough/sync/2")
        secret = bytes(range(32))
        encoded = create_invite(
            secret, "endpoint-ticket", "Studio", ticket_parser=lambda _t: "ep-1"
        )
        self.assertTrue(encoded.startswith(INVITE_PREFIX))
        parsed = parse_invite(encoded, ticket_parser=lambda _t: "ep-1")
        self.assertEqual(parsed.room_id, room_id_for_secret(secret))
        self.assertEqual(parsed.room_name, "Studio")

    def test_v1_invite_says_other_device_needs_update(self) -> None:
        secret = bytes(range(32))
        with self.assertRaises(UnsupportedInviteVersionError) as ctx:
            parse_invite(_v1_invite(secret), ticket_parser=lambda _t: "ep-1")
        self.assertIn("Update", str(ctx.exception))

    def test_v2_timer_and_genesis_accept_open_ended_and_started_at(self) -> None:
        ts = "2026-12-23T09:00:00Z"
        timer_op = {
            "domain": "timer",
            "deviceId": "device-v2-0001",
            "operation": {
                "id": "timer-op-v2-0001",
                "deviceSequence": 1,
                "timerId": "timer-id-v2-0001",
                "type": "start",
                "phase": "focus",
                "plannedDurationMs": 1_500_000,
                "occurredAt": ts,
                "hlcWallMs": 1_798_016_400_000,
                "hlcCounter": 0,
                "observedElapsedMs": 0,
                "openEnded": True,
            },
        }
        validate_record(timer_op)
        bad_break = json.loads(json.dumps(timer_op))
        bad_break["operation"]["phase"] = "short_break"
        with self.assertRaises(IrohProtocolError):
            validate_record(bad_break)
        bad_false = json.loads(json.dumps(timer_op))
        bad_false["operation"]["openEnded"] = False
        with self.assertRaises(IrohProtocolError):
            validate_record(bad_false)
        genesis = {
            "domain": "genesis",
            "deviceId": "device-v2-0001",
            "operation": {
                "canonicalTimer": {
                    "id": "timer-id-v2-0001",
                    "phase": "focus",
                    "status": "running",
                    "plannedDurationMs": 1_500_000,
                    "elapsedAtAnchorMs": 2_000_000,
                    "anchorAt": ts,
                    "startedAt": ts,
                    "openEnded": True,
                },
                "history": [
                    {
                        "id": "hist-id-v2-0001",
                        "timerId": "timer-id-v2-0000",
                        "phase": "focus",
                        "status": "completed",
                        "plannedDurationMs": 1_500_000,
                        "elapsedMs": 2_400_000,
                        "startedAt": ts,
                        "endedAt": "2026-12-23T09:40:00Z",
                        "openEnded": True,
                    }
                ],
                "tasks": [],
                "durationsMs": {
                    "focus": 1_500_000,
                    "short_break": 300_000,
                    "long_break": 900_000,
                },
                "autoStartBreaks": False,
                "selectedTaskId": None,
                "hlcWallMs": 1_798_016_400_000,
                "hlcCounter": 0,
            },
        }
        validate_record(genesis)


class FlowWindowSettingsTests(unittest.TestCase):
    def test_keep_counting_after_zero_defaults_off_and_persists_locally(self) -> None:
        ensure_application()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                self.assertFalse(window.desktop_settings.keep_counting_after_zero)
                window.desktop_settings.flow_after_zero.setChecked(True)
                window.desktop_settings._save()
                self.assertTrue(window.desktop_settings.keep_counting_after_zero)
                # Device-only setting: creates no sync operations.
                self.assertFalse(window.store.has_sendable_sync_operations())
                # Start focus -> carries openEnded: true
                window._primary_action()
                pending = window.store.load()["pending"]
                self.assertTrue(pending[-1]["openEnded"])

    def test_flow_soft_alert_plays_once_at_zero_and_does_not_auto_finish(self) -> None:
        ensure_application()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                played: list[bool] = []
                window.completion_sound.play = lambda: played.append(True) or True
                t0 = 1_786_000_000_000
                durations = window.store.load()["settings"]["durationsMs"]
                window.store.queue_command(
                    "start", None, "focus", durations, now_ms=t0, open_ended=True
                )
                window.store.effective_timer_now_ms = lambda *_a, **_kw: t0 + 1_600_000
                window._load_state()
                window._tick()
                window._render()
                window._render()
                self.assertEqual(len(played), 1)
                self.assertFalse(window._sound_active)
                self.assertEqual(window._current_timer()["status"], "running")
                self.assertEqual(window.clock.phase_id, "dusk")
                self.assertEqual(window.clock.time_text, "+01:40")
                self.assertEqual(
                    window.primary_button.text(), window.strings.text("status.finish")
                )


if __name__ == "__main__":
    unittest.main()
