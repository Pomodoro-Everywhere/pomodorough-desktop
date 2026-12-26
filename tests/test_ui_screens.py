from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from pomodorough.localization import Strings
from pomodorough.network_screen import NetworkScreen
from pomodorough.settings_screen import SettingsScreen
from pomodorough.today_screen import TodayScreen
from pomodorough.ui_controller import WindowApplicationController
from pomodorough.ui_views import ScreenNavigation


class ScreenSignalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.strings = Strings("en")

    def test_navigation_emits_page_without_application_side_effects(self) -> None:
        navigation = ScreenNavigation(self.strings)
        requested: list[int] = []
        navigation.screen_requested.connect(requested.append)

        navigation.buttons[1].click()

        self.assertEqual(requested, [1])
        self.assertTrue(navigation.buttons[1].isChecked())

    def test_assistive_toggle_navigates_like_a_click(self) -> None:
        # VoiceOver and UIA press a checkable button with toggle(), not click().
        navigation = ScreenNavigation(self.strings)
        requested: list[int] = []
        navigation.screen_requested.connect(requested.append)

        navigation.buttons[1].toggle()

        self.assertEqual(requested, [1])
        self.assertTrue(navigation.buttons[1].isChecked())
        self.assertFalse(navigation.buttons[0].isChecked())

        # A later click on the same tab is a fresh request, not a duplicate.
        navigation.buttons[1].click()
        self.assertEqual(requested, [1, 1])

    def test_select_marks_screen_without_requesting_navigation(self) -> None:
        navigation = ScreenNavigation(self.strings)
        requested: list[int] = []
        navigation.screen_requested.connect(requested.append)

        navigation.select(1)

        self.assertEqual(requested, [])
        self.assertTrue(navigation.buttons[1].isChecked())
        self.assertFalse(navigation.buttons[0].isChecked())

        # Re-clicking the current tab still requests it (R52-D05 routing).
        navigation.buttons[1].click()
        self.assertEqual(requested, [1])

    def test_controller_orders_navigation_render_before_optional_sync(self) -> None:
        class Controller(WindowApplicationController):
            replication_mode = "centralized"

            def __init__(self) -> None:
                self.events: list[tuple[str, int | None]] = []

            def _display_screen(self, index: int) -> None:
                self.events.append(("display", index))

            def _sync(self) -> None:
                self.events.append(("sync", None))

        controller = Controller()

        controller._show_screen(1)
        controller._show_screen(0)
        controller._show_screen(2, sync=False)

        self.assertEqual(
            controller.events,
            [
                ("display", 1),
                ("sync", None),
                ("display", 0),
                ("display", 2),
            ],
        )

    def test_today_controls_emit_typed_actions_in_click_order(self) -> None:
        screen = TodayScreen(self.strings)
        actions: list[tuple[str, object]] = []
        screen.primary_action_requested.connect(
            lambda: actions.append(("primary", None))
        )
        screen.command_requested.connect(
            lambda command: actions.append(("command", command))
        )
        screen.stop_sound_requested.connect(
            lambda: actions.append(("stop_sound", None))
        )
        screen.skip_requested.connect(lambda: actions.append(("skip", None)))

        screen.primary_button.click()
        screen.finish_button.click()
        screen.cancel_button.click()
        screen.stop_sound_button.setVisible(True)
        screen.stop_sound_button.click()
        screen.skip_button.click()

        self.assertEqual(
            actions,
            [
                ("primary", None),
                ("command", "finish"),
                ("command", "cancel"),
                ("stop_sound", None),
                ("skip", None),
            ],
        )

    def test_settings_screen_emits_duration_and_auto_break_values(self) -> None:
        screen = SettingsScreen(
            self.strings,
            {
                "durations": {"focus": 25, "short_break": 5, "long_break": 15},
                "autoStartBreaks": False,
            },
        )
        events: list[tuple[object, ...]] = []
        screen.duration_changed.connect(
            lambda phase, value: events.append(("duration", phase, value))
        )
        screen.auto_breaks_changed.connect(
            lambda enabled: events.append(("auto", enabled))
        )

        screen.duration_spins["focus"].setValue(26)
        screen.auto_breaks.setChecked(True)

        self.assertEqual(events, [("duration", "focus", 26), ("auto", True)])

    def test_network_screen_emits_route_and_room_payloads(self) -> None:
        screen = NetworkScreen(self.strings, "offline")
        events: list[tuple[str, object]] = []
        screen.replication_mode_requested.connect(
            lambda mode: events.append(("mode", mode))
        )
        screen.create_room_requested.connect(
            lambda name: events.append(("create", name))
        )
        screen.join_room_requested.connect(
            lambda invite: events.append(("join", invite))
        )

        screen.replication_mode_combo.setCurrentIndex(
            screen.replication_mode_combo.findData("iroh")
        )
        screen.room_name_input.setText("Shared room")
        screen.create_room_button.click()
        screen.invite_input.setPlainText("iroh-ticket")
        screen.join_room_button.click()

        self.assertEqual(
            events,
            [
                ("mode", "iroh"),
                ("create", "Shared room"),
                ("join", "iroh-ticket"),
            ],
        )

    def test_network_screen_tolerates_malformed_rooms(self) -> None:
        screen = NetworkScreen(self.strings, "iroh")
        base = {
            "replication_mode": "iroh",
            "iroh_status": "SYNC READY",
            "invite": "",
            "available": True,
            "unavailable_reason": "",
            "cloud_authenticated": False,
            "cloud_deleting_account": False,
        }
        cases: list[tuple[dict, dict]] = [
            ({}, {}),
            ({"roomName": "Room"}, {}),
            ({"roomId": None, "peerCount": None, "operationCount": None}, {}),
            ({"roomId": 12345, "peerCount": "nope", "operationCount": object()}, {}),
            ({"roomId": "", "peerCount": "3", "operationCount": "7"}, {}),
            ({}, {"peerCount": "bad", "operationCount": None}),
            ({"roomId": "abcdef1234567890", "roomName": 123}, {}),
        ]
        for room, details in cases:
            with self.subTest(room=room, details=details):
                screen.render(room=room, iroh_details=details, **base)
                self.assertTrue(screen.network_details.text())
        screen.render(room={}, iroh_details={}, **base)
        self.assertIn("?", screen.network_details.text())
        self.assertIn("PEERS 0", screen.network_details.text())
        self.assertIn("RECORDS 0", screen.network_details.text())
        screen.render(
            room={"roomId": "abcdef1234567890", "peerCount": 2, "operationCount": 5},
            iroh_details={},
            **base,
        )
        self.assertIn("ABCDEF1234", screen.network_details.text())


if __name__ == "__main__":
    unittest.main()
