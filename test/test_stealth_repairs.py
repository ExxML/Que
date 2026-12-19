"""Check input ownership, native surfaces, and source-health repair contracts."""

import ctypes
import itertools
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from numpy.typing import NDArray
from PyQt6.QtCore import QObject, QPoint, QRect, Qt, QTimer
from PyQt6.QtWidgets import QWidget
from qt_application import application
from stealth.hooks import HookDriver

from core.hook_client import HookClient
from core.hook_engine import (
    MOD_QUE,
    QUE_KEY,
    HookEngine,
    InputMonitor,
    _MouseData,
    key_identity,
)
from core.hook_host import HookHost, _turn_off_caps_lock
from core.settings import SettingsStore
from core.transcriber import Transcriber
from core.window_policy import native
from ui.input.input_router import InputRouter, KeyTranslator
from ui.window.main_window import MainWindow


class OwnershipTests(unittest.TestCase):
    """Keep releases paired across shutdown, UI transitions, and failed actions."""

    def test_quit_waits_for_every_chord_release_order(self) -> None:
        """Require zero downstream events and one quit after the last physical release."""
        for order in itertools.permutations((QUE_KEY, 0xA4, 0xA0, ord("Q"))):
            with self.subTest(order=order):
                driver = HookDriver()
                driver.manager.always_active_hotkeys[(MOD_QUE | 6, ord("Q"))] = (
                    driver.manager.request_quit,
                    False,
                )
                for vk in (QUE_KEY, 0xA4, 0xA0, ord("Q")):
                    driver.event(vk)
                self.assertEqual(self._quits(driver), 0)
                for index, vk in enumerate(order):
                    driver.event(vk, False)
                    if ord("Q") in driver.manager.suppressed_vk_codes:
                        driver.event(ord("Q"))
                    self.assertEqual(self._quits(driver), int(index == len(order) - 1))
                self.assertEqual(driver.delivered, [])
                self.assertTrue(driver.clear())

    def test_owned_input_drains_after_disarm(self) -> None:
        """Consume repeats and releases even when input is disarmed while a key is held."""
        driver = HookDriver()
        driver.manager.input_armed = True
        driver.event(ord("A"))
        driver.manager.input_armed = False
        driver.event(ord("A"))
        driver.event(ord("A"), False)
        self.assertFalse(driver.delivered)
        self.assertEqual(
            len([event for event in driver.events if event["type"] == "key"]), 3
        )
        self.assertTrue(driver.clear())
        driver.event(ord("B"))
        driver.event(ord("B"), False)
        self.assertEqual(
            [(vk, down) for vk, down, _ in driver.delivered],
            [(ord("B"), True), (ord("B"), False)],
        )

    def test_already_delivered_key_cannot_be_claimed_mid_press(self) -> None:
        """Preserve the recipient's release if a shortcut or arming begins during a hold."""
        driver = HookDriver()
        driver.event(ord("E"))
        driver.event(QUE_KEY)
        driver.manager.input_armed = True
        driver.event(ord("E"))
        driver.event(ord("E"), False)
        driver.event(QUE_KEY, False)
        self.assertFalse(driver.actions)
        self.assertIn((ord("E"), False, False), driver.delivered)
        self.assertTrue(driver.clear())

    def test_callback_baseexception_is_reported_and_release_is_owned(self) -> None:
        """Contain even SystemExit from callbacks and retain subsequent hook operation."""
        driver = HookDriver()
        driver.manager.always_active_hotkeys[(MOD_QUE, ord("E"))] = (
            MagicMock(side_effect=SystemExit("fixture")),
            False,
        )
        driver.event(QUE_KEY)
        driver.event(ord("E"))
        driver.event(QUE_KEY, False)
        driver.event(ord("E"), False)
        self.assertEqual(
            len([event for event in driver.events if event["type"] == "error"]), 1
        )
        self.assertFalse(driver.delivered)
        self.assertTrue(driver.clear())

    def test_windows_modifier_does_not_trigger_a_shorter_que_chord(self) -> None:
        """Run no action for Win+Caps Lock+E, and keep Caps Lock and E from the app."""
        driver = HookDriver()
        for vk in (0x5B, QUE_KEY, ord("E")):
            driver.event(vk)
        for vk in (ord("E"), QUE_KEY, 0x5B):
            driver.event(vk, False)
        self.assertFalse(driver.actions)
        self.assertTrue(driver.clear())
        self.assertEqual(
            [(vk, down) for vk, down, _ in driver.delivered],
            [(0x5B, True), (0x5B, False)],
        )

    def test_failed_install_reports_and_never_enters_message_loop(self) -> None:
        """Verify the reported error and early return before the helper's message loop."""
        commands, events = MagicMock(), MagicMock()
        commands.recv_bytes.side_effect = EOFError
        host = HookHost(commands, events, library=None)  # The Python fallback path
        with (
            patch("core.hook_host.user32") as api,
            patch("core.hook_host.kernel32") as kernel,
            patch("core.hook_host.system"),
            patch("core.hook_host.native") as native_api,
            patch.object(HookHost, "_create_monitor_window", return_value=True),
        ):
            api.SetWindowsHookExW.return_value = None
            kernel.GetLastError.return_value = 5
            self.assertEqual(host.run(), 1)
        self.assertFalse(native_api.GetMessageW.called)
        sent = [json.loads(call.args[0]) for call in events.send_bytes.call_args_list]
        self.assertIn("error 5", sent[0]["text"])

    def test_failed_native_install_reports_and_never_enters_message_loop(self) -> None:
        """Report the compiled engine's install error and stop before the message loop."""
        commands, events = MagicMock(), MagicMock()
        commands.recv_bytes.side_effect = EOFError
        host = HookHost(commands, events)
        assert host.native is not None
        stats = {
            "status": 0,
            "keyboard_error": 5,
            "mouse_error": 0,
            "late_events": 0,
            "max_late_ms": 0,
            "dropped_events": 0,
        }
        with (
            patch.object(host.native, "start", return_value=0),
            patch.object(host.native, "stats", return_value=stats),
            patch("core.hook_host.system"),
            patch("core.hook_host.native") as native_api,
            patch.object(HookHost, "_create_monitor_window", return_value=True),
        ):
            self.assertEqual(host.run(), 1)
        self.assertFalse(native_api.GetMessageW.called)
        sent = [json.loads(call.args[0]) for call in events.send_bytes.call_args_list]
        self.assertIn("Keyboard hook unavailable (Windows error 5)", sent[0]["text"])

    def test_missing_native_library_falls_back_with_a_warning(self) -> None:
        """Keep the Python hooks working and warn when the compiled engine cannot load."""
        host = HookHost(MagicMock(), MagicMock(), library=Path("missing-que-hook.dll"))
        self.assertIsNone(host.native)
        self.assertIs(host.engine, host.fallback)
        warning = host.outbox.get_nowait()
        assert warning is not None
        self.assertIn("fast input hook could not load", warning["text"])

    def test_mouse_press_is_owned_across_exit_and_routing_toggle(self) -> None:
        """Suppress releases outside Que while motion continues downstream."""
        pointer = HookEngine(MagicMock())
        pointer.regions = ((42, 10, 10, 100, 100),)
        with patch("core.hook_engine.user32") as api:
            api.CallNextHookEx.return_value = 0
            data = _MouseData()
            data.pt.x = data.pt.y = 20
            self.assertEqual(pointer._mouse_proc(0, 0x201, ctypes.addressof(data)), 1)
            pointer.routing_enabled = False
            data.pt.x = data.pt.y = 200
            self.assertEqual(pointer._mouse_proc(0, 0x200, ctypes.addressof(data)), 0)
            self.assertEqual(pointer._mouse_proc(0, 0x202, ctypes.addressof(data)), 1)
            self.assertFalse(pointer.consumed_buttons)
            self.assertEqual(pointer._mouse_proc(0, 0x201, ctypes.addressof(data)), 0)
            pointer.routing_enabled = True
            data.pt.x = data.pt.y = 20
            self.assertEqual(pointer._mouse_proc(0, 0x202, ctypes.addressof(data)), 0)

    def test_stale_arming_cannot_override_a_newer_press(self) -> None:
        """Ignore Que's answer to an older press once the helper has seen a newer one."""
        engine = HookEngine(MagicMock())
        engine.press_seq = 5
        engine.apply({"type": "armed", "value": True, "seq": 4})
        self.assertFalse(engine.input_armed)
        engine.apply({"type": "armed", "value": True, "seq": 5})
        self.assertTrue(engine.input_armed)

    def test_failed_topmost_observation_is_unknown_and_can_recover(self) -> None:
        """Keep a failed geometry observation distinct from confirmed visibility."""
        window = MagicMock()
        window.frameGeometry.side_effect = RuntimeError("fixture")
        self.assertIsNone(MainWindow._is_topmost_window(window))
        window.status_banner.show_warning.assert_called_once()

    @staticmethod
    def _quits(driver: HookDriver) -> int:
        """Count the quit confirmations the engine sent to Que."""
        return len([event for event in driver.events if event["type"] == "quit_ready"])


class QueKeyTests(unittest.TestCase):
    """Only Caps Lock starts Que's shortcuts; every other modifier stays natural for the page."""

    def test_ordinary_modifiers_reach_the_app_on_press_with_their_repeats(self) -> None:
        """Deliver Shift and Left Ctrl at once, repeats included, instead of holding them back."""
        driver = HookDriver()
        for vk in (0xA0, 0xA2):
            self.assertEqual(
                driver.event(vk), 0
            )  # Delivered before any other key arrives
            self.assertEqual(driver.event(vk), 0)  # Auto-repeat delivered too
        self.assertEqual(
            driver.delivered,
            [
                (0xA0, True, False),
                (0xA0, True, False),
                (0xA2, True, False),
                (0xA2, True, False),
            ],
        )

    def test_ctrl_shortcut_is_left_to_the_app(self) -> None:
        """Leave Left and Right Ctrl+E to the active app; only Caps Lock+E is Que's."""
        for ctrl in (0xA2, 0xA3):
            with self.subTest(ctrl=ctrl):
                driver = HookDriver()
                for vk, down in (
                    (ctrl, True),
                    (ord("E"), True),
                    (ord("E"), False),
                    (ctrl, False),
                ):
                    driver.event(vk, down)
                self.assertFalse(driver.actions)
                self.assertEqual(len(driver.delivered), 4)

    def test_caps_lock_and_keys_pressed_with_it_never_reach_the_app(self) -> None:
        """Hide a lone Caps Lock tap with its auto-repeat, and swallow Caps Lock+Shift+J entirely."""
        driver = HookDriver()
        driver.event(QUE_KEY)
        driver.event(QUE_KEY)  # Auto-repeat
        driver.event(QUE_KEY, False)
        for vk, down in (
            (QUE_KEY, True),
            (0xA0, True),
            (ord("J"), True),
            (ord("J"), True),
            (ord("J"), False),
            (0xA0, False),
            (QUE_KEY, False),
        ):
            driver.event(vk, down)
        self.assertEqual(driver.delivered, [])
        self.assertFalse(driver.actions)
        self.assertTrue(driver.clear())

    def test_key_pressed_before_caps_lock_keeps_its_natural_repeat_and_release(
        self,
    ) -> None:
        """Pass a delivered key's repeat and release through while Caps Lock is held."""
        driver = HookDriver()
        for vk, down in (
            (ord("A"), True),
            (QUE_KEY, True),
            (ord("A"), True),
            (ord("A"), False),
            (QUE_KEY, False),
        ):
            driver.event(vk, down)
        self.assertEqual(
            [(vk, down) for vk, down, _ in driver.delivered],
            [(ord("A"), True), (ord("A"), True), (ord("A"), False)],
        )
        self.assertTrue(driver.clear())

    def test_caps_lock_found_on_is_turned_off_once(self) -> None:
        """Tap Caps Lock off at startup only when it is on."""
        for state, taps in ((1, [0, 2]), (0, [])):
            with self.subTest(state=state), patch("core.hook_host.user32") as api:
                api.GetKeyState.return_value = state
                _turn_off_caps_lock()
                self.assertEqual(
                    [call.args[2] for call in api.keybd_event.call_args_list], taps
                )
                self.assertTrue(
                    all(
                        call.args[0] == QUE_KEY
                        for call in api.keybd_event.call_args_list
                    )
                )


class TypingModeTests(unittest.TestCase):
    """While typing in Que, swallow what the user expects swallowed and pass what they expect to work."""

    def armed(self) -> HookDriver:
        """Create a driver whose input is in typing mode."""
        driver = HookDriver()
        driver.manager.input_armed = True
        return driver

    def press(self, driver: HookDriver, *keys: int) -> None:
        """Press keys in order and release them in reverse order."""
        for key in keys:
            driver.event(key)
        for key in reversed(keys):
            driver.event(key, False)

    def test_ordinary_typing_and_editing_keys_are_swallowed(self) -> None:
        """Keep characters, editing keys and ordinary chords inside Que."""
        for keys in (
            (ord("A"),),
            (0x0D,),
            (0x09,),
            (0x1B,),
            (0x08,),
            (0x25,),
            (0x24,),
            (0x21,),
            (0xA2, ord("W")),
            (0xA2, ord("V")),
            (0xA0, ord("A")),
            (0xA4, ord("D")),
        ):
            with self.subTest(keys=keys):
                driver = self.armed()
                self.press(driver, *keys)
                self.assertFalse(driver.delivered)
                self.assertTrue(driver.manager.input_armed)
                self.assertTrue(driver.clear())

    def test_navigation_chords_reach_windows_and_leave_typing_mode(self) -> None:
        """Deliver Alt+Tab, Alt+Esc, Ctrl+Esc, Ctrl+Shift+Esc and Alt+F4 intact, then stop typing."""
        for keys in (
            (0xA4, 0x09),
            (0xA4, 0xA0, 0x09),
            (0xA4, 0x1B),
            (0xA2, 0x1B),
            (0xA2, 0xA0, 0x1B),
            (0xA4, 0x73),
        ):
            with self.subTest(keys=keys):
                driver = self.armed()
                self.press(driver, *keys)
                delivered = [(vk, down) for vk, down, _ in driver.delivered]
                self.assertEqual(
                    sorted(delivered),
                    sorted([(vk, True) for vk in keys] + [(vk, False) for vk in keys]),
                )
                self.assertFalse(driver.manager.input_armed)
                self.assertIn(
                    {"type": "armed", "value": False, "seq": 0}, driver.events
                )
                self.assertTrue(driver.clear())

    def test_alt_tab_cycles_while_alt_stays_held(self) -> None:
        """Pass every Tab press of one held-Alt switch and the final Alt release."""
        driver = self.armed()
        driver.event(0xA4)
        for _ in range(3):
            driver.event(0x09)
            driver.event(0x09, False)
        driver.event(0xA4, False)
        self.assertEqual(
            [(vk, down) for vk, down, _ in driver.delivered],
            [(0xA4, True)] + [(0x09, True), (0x09, False)] * 3 + [(0xA4, False)],
        )
        self.assertTrue(driver.clear())

    def test_windows_key_combinations_reach_windows(self) -> None:
        """Pass the Windows key alone and with other keys, then stop typing."""
        for keys in (
            (0x5B,),
            (0x5B, ord("D")),
            (0x5C, ord("E")),
            (0x5B, 0xA0, ord("S")),
        ):
            with self.subTest(keys=keys):
                driver = self.armed()
                self.press(driver, *keys)
                self.assertEqual(len(driver.delivered), 2 * len(keys))
                self.assertFalse(driver.manager.input_armed)
                self.assertTrue(driver.clear())

    def test_function_device_and_lock_keys_keep_working_while_typing(self) -> None:
        """Pass F1-F12, Print Screen, media, volume and lock keys without leaving typing mode."""
        for keys in (
            (0x74,),
            (0x7A,),
            (0xA2, 0x74),
            (0x2C,),
            (0xAF,),
            (0xAD,),
            (0xB3,),
            (0x90,),
        ):
            with self.subTest(keys=keys):
                driver = self.armed()
                self.press(driver, *keys)
                self.assertEqual(len(driver.delivered), 2 * len(keys))
                self.assertTrue(driver.manager.input_armed)
                self.assertTrue(driver.clear())

    def test_caps_lock_never_reaches_windows_in_or_out_of_typing_mode(self) -> None:
        """Keep Caps Lock and keys typed with it from Windows and from Que's input."""
        for armed in (True, False):
            with self.subTest(armed=armed):
                driver = HookDriver()
                driver.manager.input_armed = armed
                self.press(driver, QUE_KEY)
                self.press(driver, QUE_KEY, ord("J"))
                self.assertFalse(driver.delivered)
                self.assertFalse(driver.events)
                self.assertEqual(driver.manager.input_armed, armed)
                self.assertTrue(driver.clear())

    def test_que_shortcuts_still_win_while_typing(self) -> None:
        """Run Que's own chords instead of typing them."""
        driver = self.armed()
        self.press(driver, QUE_KEY, ord("E"))
        self.assertEqual(driver.actions, ["toggle_window_visibility"])
        self.assertFalse(driver.delivered)


class InputMonitorTests(unittest.TestCase):
    """Detect physical input that Raw Input saw but the hooks did not."""

    def test_events_seen_by_both_in_either_order_are_not_missed(self) -> None:
        """Match hook-first and Raw-Input-first arrivals."""
        monitor = InputMonitor()
        monitor.record_hook(key_identity(0x41, 0x1E, False, True), 100)
        monitor.record_raw(key_identity(0x41, 0x1E, False, True), 101, "A press")
        monitor.record_raw(key_identity(0x41, 0x1E, False, False), 102, "A release")
        monitor.record_hook(key_identity(0x41, 0x1E, False, False), 103)
        self.assertEqual(monitor.expire(10_000), [])

    def test_raw_only_event_is_reported_after_the_grace_period(self) -> None:
        """Report a key the hook never saw, but only once the hook had time to see it."""
        monitor = InputMonitor(grace_ms=300)
        monitor.record_raw(key_identity(0x45, 0x12, False, True), 1000, "E press")
        self.assertEqual(monitor.expire(1200), [])
        self.assertEqual(monitor.expire(1400), ["E press"])
        self.assertEqual(monitor.expire(1500), [])

    def test_side_specific_and_scanless_keys_match(self) -> None:
        """Match Left Ctrl to Raw Input's generic Ctrl, and a media key without a scan code."""
        monitor = InputMonitor()
        monitor.record_hook(key_identity(0xA2, 0x1D, False, True), 0)
        monitor.record_raw(key_identity(0x11, 0x1D, False, True), 1, "Ctrl press")
        monitor.record_hook(key_identity(0xAF, 0x30, True, True), 2)
        monitor.record_raw(key_identity(0xAF, 0, False, True), 3, "Volume up press")
        self.assertEqual(monitor.expire(10_000), [])

    def test_tick_count_wraparound(self) -> None:
        """Measure ages across the 49.7-day tick-count wrap."""
        monitor = InputMonitor(grace_ms=300)
        monitor.record_raw(
            frozenset({("button", 1, True)}), 0xFFFFFFF0, "left mouse button press"
        )
        self.assertEqual(monitor.expire(0x100), [])
        self.assertEqual(monitor.expire(0x200), ["left mouse button press"])


class HelperWatchdogTests(unittest.TestCase):
    """Restart a silent helper without false alarms when Que itself was paused."""

    def setUp(self) -> None:
        """Create a client that believes it is connected, without starting a process."""
        self.app = application()
        self.client = HookClient()
        self.client.connected = True
        self.alerts: list[str] = []
        self.client.alert.connect(self.alerts.append)

    def test_silent_helper_is_restarted_with_a_warning(self) -> None:
        """Warn and restart when the pipe thread has heard nothing for longer than the limit."""
        now = time.monotonic()
        self.client.last_check = now - 1
        self.client.last_received = now - 10
        with patch.object(self.client, "_spawn") as spawn:
            self.client._check_helper()
        spawn.assert_called_once()
        self.assertEqual(len(self.alerts), 1)

    def test_paused_que_does_not_raise_a_false_alarm(self) -> None:
        """Skip the check after Que was suspended or blocked, then detect real silence later."""
        now = time.monotonic()
        self.client.last_check = now - 30
        self.client.last_received = now - 30
        with patch.object(self.client, "_spawn") as spawn:
            self.client._check_helper()
        spawn.assert_not_called()
        self.assertEqual(self.alerts, [])

    def test_declined_elevation_starts_an_unelevated_helper(self) -> None:
        """Start the normal helper at once when the UAC prompt is declined."""
        listener = MagicMock()
        with (
            patch("core.hook_client.ElevatedProcess", side_effect=OSError("declined")),
            patch.object(self.client, "_spawn") as spawn,
        ):
            self.client._launch_elevated(
                listener, "pipe", b"key", self.client.generation
            )
        listener.close.assert_called_once()
        spawn.assert_called_once()

    def test_only_the_first_helper_asks_for_elevation(self) -> None:
        """Never show UAC on a restart, and explain the admin-window limit once."""
        failures: list[str] = []
        self.client.failed.connect(failures.append)
        self.client.connected = False
        self.client.elevate = True
        self.client.admin_notice = True
        with (
            patch("core.hook_client.Listener"),
            patch("core.hook_client.subprocess.Popen") as popen,
            patch("core.hook_client.threading.Thread") as thread,
        ):
            self.client._spawn()
            self.assertEqual(
                thread.call_args.kwargs["target"], self.client._launch_elevated
            )
            popen.assert_not_called()
            self.assertEqual(failures, [])
            self.client._spawn()
            self.client._spawn()
        self.assertEqual(popen.call_count, 2)
        self.assertEqual(len(failures), 1)
        self.assertIn("administrator", failures[0])


class ElevationSettingTests(unittest.TestCase):
    """Ask for administrator permission unless the user opted out."""

    def test_elevation_is_on_until_saved_off(self) -> None:
        """Default to the UAC prompt and remember the user's choice across launches."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            self.assertTrue(SettingsStore(path).elevate_helper())
            SettingsStore(path).save_elevate_helper(False)
            self.assertFalse(SettingsStore(path).elevate_helper())
            SettingsStore(path).save_elevate_helper(True)
            self.assertTrue(SettingsStore(path).elevate_helper())


class DragCoalescingTests(unittest.TestCase):
    """Keep a window edge on the pointer however fast the input helper reports moves."""

    def test_fast_moves_apply_only_the_newest_position(self) -> None:
        """Apply one resize per event-loop pass and the pending one at release."""
        app = application()
        router = InputRouter.__new__(InputRouter)
        QObject.__init__(router)
        router.windows = {}
        router.last_position = QPoint()
        router.tooltip_timer = QTimer()
        router.buttons = Qt.MouseButton.LeftButton
        router.pressed = {}
        router.frame_action = None
        router.drag = (QWidget(), QPoint(), QRect(), "r")
        router.drag_position = None
        applied: list[QPoint] = []
        with patch.object(router, "_drag_to", side_effect=applied.append):
            for _ in range(5):
                router.on_pointer(0x200, 0, 0, 0, 0)
            self.assertEqual(applied, [])
            app.processEvents()
            self.assertEqual(len(applied), 1)
            router.on_pointer(0x200, 0, 0, 0, 0)
            router.on_pointer(0x202, 0, 0, 0, 0)
            self.assertEqual(len(applied), 2)
            app.processEvents()
        self.assertEqual(len(applied), 2)
        self.assertIsNone(router.drag)


class HelperProcessTests(unittest.TestCase):
    """Start the real helper process, which briefly installs real low-level hooks."""

    def test_helper_connects_answers_quit_and_exits(self) -> None:
        """Connect over the authenticated pipe, confirm a quit, and exit once disconnected."""
        app = application()
        client = HookClient()
        failures: list[str] = []
        quits: list[bool] = []
        client.quit_ready.connect(lambda: quits.append(True))
        client.failed.connect(failures.append)
        client.alert.connect(failures.append)
        client.set_visible(False)
        client.start()
        deadline = time.monotonic() + 30
        while not client.connected and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        self.assertTrue(client.connected, failures)
        self.assertTrue(client.request_quit())
        deadline = time.monotonic() + 5
        while not quits and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        self.assertEqual(quits, [True])
        process = client.process
        client.stop()
        assert process is not None
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertEqual(failures, [])


class AudioHealthTests(unittest.TestCase):
    """Distinguish a silent or dead source without pretending to know its physical cause."""

    def setUp(self) -> None:
        """Create a signal-capable application and an isolated settings store."""
        self.app = application()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.transcriber = Transcriber(
            SettingsStore(Path(self.directory.name) / "settings.json")
        )

    def test_portaudio_host_and_streams_share_one_owner_thread(self) -> None:
        """Initialize, open and close both sources on the same thread with one host."""
        stop = threading.Event()
        threads = []
        audio = MagicMock()
        audio.get_default_wasapi_loopback.return_value = {
            "name": "Speakers [Loopback]",
            "maxInputChannels": 1,
            "defaultSampleRate": 16000,
            "index": 1,
        }
        audio.get_device_info_by_index.return_value = {
            "maxInputChannels": 1,
            "defaultSampleRate": 16000,
            "index": 2,
        }

        def open_stream(**_kwargs: object) -> MagicMock:
            """Record the owner thread and stop after opening the second stream."""
            threads.append(threading.get_ident())
            if len(threads) == 2:
                stop.set()
            return MagicMock()

        audio.open.side_effect = open_stream
        with patch(
            "core.transcriber.pyaudiowpatch.PyAudio", return_value=audio
        ) as create:
            items: queue.Queue[tuple[str, NDArray[np.float32]] | None] = queue.Queue()
            self.transcriber._capture_sources(("you", "them"), stop, items)
        create.assert_called_once()
        self.assertEqual(threads, [threading.get_ident()] * 2)
        audio.terminate.assert_called_once()
        self.assertEqual([items.get_nowait(), items.get_nowait()], [None, None])

    def test_only_a_microphone_without_data_is_reported(self) -> None:
        """Warn when the microphone stops delivering audio, never for silence or a quiet loopback."""
        for source, silence in itertools.product(
            ("you", "them"), (None, np.zeros(1600, np.float32).tobytes())
        ):
            with self.subTest(source=source, callbacks=silence is not None):
                transcriber = self.transcriber
                stop = threading.Event()
                statuses: list[tuple[str, str, object]] = []
                transcriber.source_status.connect(
                    lambda *args, statuses=statuses: statuses.append(args)
                )
                utterances: queue.Queue[object] = queue.Queue()
                stream = MagicMock()
                stream.is_active.return_value = True
                audio = MagicMock()
                audio.open.return_value = stream
                device = {
                    "name": "Speakers",
                    "maxInputChannels": 1,
                    "defaultSampleRate": 16000,
                    "index": 1,
                }
                audio.get_default_wasapi_loopback.return_value = device
                audio.get_host_api_info_by_type.return_value = {"defaultInputDevice": 1}
                audio.get_device_info_by_index.return_value = device
                count = 0

                def receive(
                    *_args: object,
                    stop: threading.Event = stop,
                    silence: bytes | None = silence,
                    **_kwargs: object,
                ) -> tuple[float, bytes]:
                    """Return synthetic source data and end after observing recovery."""
                    nonlocal count
                    count += 1
                    if count >= 3:
                        stop.set()
                        return 0.0, np.full(1600, 0.1, np.float32).tobytes()
                    if silence is None:
                        raise queue.Empty
                    return 0.0, silence

                with (
                    patch("core.transcriber.pyaudiowpatch.PyAudio", return_value=audio),
                    # The energy gate, whatever this machine's model cache holds
                    patch.object(transcriber, "_vad", return_value=None),
                    patch("core.transcriber.time.monotonic", side_effect=(0, 6, 7, 8)),
                    patch("core.transcriber.queue.Queue") as queue_type,
                ):
                    queue_type.return_value.get.side_effect = receive
                    transcriber._capture(source, stop, utterances)  # type: ignore[arg-type]
                messages = [row[1] for row in statuses]
                if source == "you" and silence is None:
                    self.assertIn("no audio data", messages[0])
                    self.assertEqual(messages[-1], "")
                else:
                    self.assertEqual(messages, [])
                items = []
                while not utterances.empty():
                    items.append(utterances.get_nowait())
                self.assertIsNone(items[-1])
                self.assertEqual(sum(item is None for item in items), 1)

    def test_silent_source_never_paces_the_other_source(self) -> None:
        """Drain a backlog of microphone audio promptly while the loopback delivers nothing."""
        from core.transcriber import _CaptureState

        captures = {}
        for source in ("you", "them"):
            capture = _CaptureState(source, 1, 16000)
            capture.stream = MagicMock()
            capture.stream.is_active.return_value = True
            captures[source] = capture
        for _ in range(30):
            captures["you"].chunks.put(
                (time.monotonic(), np.zeros(1600, np.float32).tobytes())
            )
        stop = threading.Event()
        utterances: queue.Queue[tuple[str, object] | None] = queue.Queue()
        original_poll = self.transcriber._poll_source

        def poll(
            capture: object, stop_event: threading.Event, timeout: float
        ) -> object:
            """Stop once the microphone backlog is gone."""
            result = original_poll(capture, stop_event, timeout)  # type: ignore[arg-type]
            if captures["you"].chunks.empty():
                stop.set()
            return result

        started = time.monotonic()
        with (
            patch("core.transcriber.pyaudiowpatch.PyAudio"),
            patch.object(
                self.transcriber,
                "_open_source",
                side_effect=lambda _audio, source, _name: captures[source],
            ),
            patch.object(self.transcriber, "_poll_source", side_effect=poll),
        ):
            self.transcriber._capture_sources(("you", "them"), stop, utterances)  # type: ignore[arg-type]
        # Pacing by the silent source would take 30 x 0.1 s; draining must take far less
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(captures["you"].chunks.empty())

    def test_echo_cancellation_adds_few_threads_and_leaves_no_trace(self) -> None:
        """Cap livekit's runtime to a fixed handful of idle threads and clear the variable that caps it."""
        repository = Path(__file__).resolve().parents[1]
        probe = """
import ctypes, json, os
from ctypes import wintypes

class Entry(ctypes.Structure):
    _fields_ = [(name, kind) for name, kind in (
        ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("thread", wintypes.DWORD),
        ("owner", wintypes.DWORD), ("base", wintypes.LONG), ("delta", wintypes.LONG),
        ("flags", wintypes.DWORD))]

def threads():
    kernel = ctypes.windll.kernel32
    snapshot = kernel.CreateToolhelp32Snapshot(4, 0)
    entry = Entry(size=ctypes.sizeof(Entry))
    count, found = 0, kernel.Thread32First(snapshot, ctypes.byref(entry))
    while found:
        count += entry.owner == os.getpid()
        found = kernel.Thread32Next(snapshot, ctypes.byref(entry))
    kernel.CloseHandle(snapshot)
    return count

from core.transcriber import _echo_processor
before = threads()
_echo_processor()
print(json.dumps({"added": threads() - before, "variable": "TOKIO_WORKER_THREADS" in os.environ}))
"""
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=repository / "src",
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        # Uncapped, the runtime adds one worker per CPU core (25 on a 20-core machine)
        self.assertLessEqual(report["added"], 6)
        self.assertFalse(report["variable"])

    def test_dead_stream_and_stale_session(self) -> None:
        """Report dead streams and keep old-session health out of a new recording."""
        transcriber = self.transcriber
        transcriber.recording = True
        transcriber._on_source_status("them", "old error", threading.Event())
        self.assertFalse(transcriber.source_health)
        transcriber._on_source_status("them", "No data", transcriber.stop_event)
        self.assertEqual(transcriber.source_health["them"], "No data")
        transcriber._on_source_status("them", "", transcriber.stop_event)
        self.assertEqual(transcriber.source_health["them"], "")

    def test_inactive_stream_reports_and_finishes(self) -> None:
        """Surface an audio device that stopped after opening instead of feeding silence forever."""
        audio = MagicMock()
        audio.get_default_wasapi_loopback.return_value = {
            "name": "Speakers [Loopback]",
            "maxInputChannels": 1,
            "defaultSampleRate": 16000,
            "index": 1,
        }
        audio.open.return_value.is_active.return_value = False
        failed = MagicMock()
        self.transcriber.failed.connect(failed)
        utterances: queue.Queue[tuple[str, NDArray[np.float32]] | None] = queue.Queue()
        with patch("core.transcriber.pyaudiowpatch.PyAudio", return_value=audio):
            self.transcriber._capture("them", threading.Event(), utterances)
        self.assertIn("stopped delivering", failed.call_args.args[0])
        self.assertIsNone(utterances.get_nowait())
        audio.terminate.assert_called_once()

    def test_unrecognized_sound_is_not_reported_as_a_failure(self) -> None:
        """Skip non-speech sound quietly and keep transcribing the speech that follows."""
        model = MagicMock()
        model.recognize.side_effect = ["", "fixture"]
        queue_items: queue.Queue[tuple[str, NDArray[np.float32]] | None] = queue.Queue()
        for _ in range(2):
            queue_items.put(("them", np.ones(16000, np.float32)))
        queue_items.put(None)
        queue_items.put(None)
        health: list[tuple[object, ...]] = []
        lines: list[tuple[str, str]] = []
        self.transcriber.source_status.connect(lambda *args: health.append(args))
        self.transcriber.transcribed.connect(
            lambda source, text, _session: lines.append((source, text))
        )
        with patch.object(self.transcriber, "_load_model", return_value=model):
            self.transcriber._transcribe_loop(
                queue_items, "tiny.en", self.transcriber.stop_event
            )
        self.assertEqual(health, [])
        self.assertEqual(lines, [("them", "fixture")])

    def test_stop_during_inference_discards_remaining_audio(self) -> None:
        """Stop immediately while decoding and skip further segments and utterances."""
        transcriber = self.transcriber
        transcriber.recording = True
        session = transcriber.stop_event
        utterances: queue.Queue[tuple[str, NDArray[np.float32]] | None] = queue.Queue()
        for source in ("you", "them"):
            utterances.put((source, np.ones(16000, np.float32)))
            utterances.put(None)
        decoding = threading.Event()
        release = threading.Event()

        def recognize(*_args: object, **_kwargs: object) -> str:
            """Hold the first result until recording has stopped."""
            decoding.set()
            release.wait(5)
            return "Finished after stop"

        model = MagicMock()
        model.recognize.side_effect = recognize
        transcribed = MagicMock()
        transcriber.transcribed.connect(transcribed)
        with patch.object(transcriber, "_load_model", return_value=model):
            worker = threading.Thread(
                target=transcriber._transcribe_loop,
                args=(utterances, "tiny.en", session),
                daemon=True,
            )
            worker.start()
            try:
                self.assertTrue(decoding.wait(5))
                transcriber.stop()
                self.assertTrue(worker.is_alive())
                self.assertFalse(transcriber.recording)
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.app.processEvents()
        transcribed.assert_not_called()
        model.recognize.assert_called_once()

    def test_stop_before_loading_or_while_dequeuing_skips_inference(self) -> None:
        """Skip model loading for an already stopped worker and ignore audio arriving at stop."""
        transcriber = self.transcriber
        session = transcriber.stop_event
        utterances: queue.Queue[tuple[str, NDArray[np.float32]] | None] = queue.Queue()
        model = MagicMock()

        def receive() -> tuple[str, NDArray[np.float32]]:
            """Return the last queued audio just as the session stops."""
            session.set()
            return "you", np.ones(16000, np.float32)

        with (
            patch.object(transcriber, "_load_model", return_value=model) as load,
            patch.object(utterances, "get", side_effect=receive),
        ):
            transcriber._transcribe_loop(utterances, "tiny.en", session)
            transcriber._transcribe_loop(utterances, "tiny.en", session)
        load.assert_called_once_with("tiny.en")
        model.recognize.assert_not_called()

    def test_stop_during_model_operation_discards_late_failure(self) -> None:
        """Ignore errors from model loading or inference that finish after stop."""
        transcriber = self.transcriber
        failed = MagicMock()
        transcriber.session_failed.connect(failed)
        for loading in (True, False):
            with self.subTest(loading=loading):
                session = threading.Event()
                utterances: queue.Queue[tuple[str, NDArray[np.float32]] | None] = (
                    queue.Queue()
                )
                utterances.put(("you", np.ones(16000, np.float32)))
                utterances.put(None)
                utterances.put(None)

                def fail(
                    *_args: object,
                    session: threading.Event = session,
                    **_kwargs: object,
                ) -> None:
                    """Signal cancellation while the model operation is in progress."""
                    session.set()
                    raise RuntimeError("Model failed after stop")

                model = MagicMock()
                model.recognize.side_effect = fail
                with patch.object(
                    transcriber,
                    "_load_model",
                    return_value=model,
                    side_effect=fail if loading else None,
                ):
                    transcriber._transcribe_loop(utterances, "tiny.en", session)
                self.assertTrue(session.is_set())
        failed.assert_not_called()

    def test_queued_result_cannot_change_a_stopped_or_restarted_transcript(
        self,
    ) -> None:
        """Reject delayed Qt deliveries while preserving earlier lines and new results."""
        transcriber = self.transcriber
        with (
            patch.object(transcriber, "active_model", return_value="tiny.en"),
            patch.object(transcriber, "_capture_sources"),
            patch.object(transcriber, "_transcribe_loop"),
        ):
            transcriber.start()
            session = transcriber.stop_event
            transcriber.transcribed.emit("you", "Already visible", session)
            pending = transcriber.pending()
            changed = MagicMock()
            transcriber.changed.connect(changed)
            worker = threading.Thread(
                target=transcriber.transcribed.emit,
                args=("them", "Already visible", session),
                daemon=True,
            )
            worker.start()
            worker.join(5)
            self.assertFalse(worker.is_alive())
            transcriber.stop()
            self.app.processEvents()
            self.assertEqual(transcriber.pending(), pending)
            changed.assert_not_called()

            transcriber.start()
            transcriber.transcribed.emit("them", "Delayed old result", session)
            self.assertEqual(transcriber.pending(), pending)
            changed.assert_not_called()
            transcriber.transcribed.emit(
                "them", "New recording", transcriber.stop_event
            )
            self.assertEqual(
                transcriber.pending(),
                ("[You] Already visible\n[Them] New recording", 2),
            )
            changed.assert_called_once()
            transcriber.stop()


class NativeSurfaceTests(unittest.TestCase):
    """Run a real Windows surface probe separately from offscreen regression widgets."""

    def test_every_visible_native_surface_is_excluded(self) -> None:
        """Include transient opening samples, popup grabs, handle replacement, and failure recovery."""
        repository = Path(__file__).resolve().parents[1]
        environment = dict(os.environ, QT_QPA_PLATFORM="windows")
        result = subprocess.run(
            [
                sys.executable,
                str(
                    repository / "test/stealth/traced.py"
                ),  # Counts the probe's native paths as executed.
                str(repository / "test/stealth/surface_probe.py"),
            ],
            cwd=repository,
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertGreater(report["samples"], 0)
        self.assertFalse(report["failures"])
        self.assertGreaterEqual(len(report["completed"]), 22)

    def test_layout_dead_keys_space_and_altgr(self) -> None:
        """Translate real Windows layouts without changing the foreground keyboard layout."""
        native.GetKeyboardLayoutList.argtypes = [
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        native.GetKeyboardLayoutList.restype = ctypes.c_int
        native.LoadKeyboardLayoutW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint]
        native.LoadKeyboardLayoutW.restype = ctypes.c_void_p
        native.UnloadKeyboardLayout.argtypes = [ctypes.c_void_p]
        count = native.GetKeyboardLayoutList(0, None)
        layouts = (ctypes.c_void_p * count)()
        native.GetKeyboardLayoutList(count, layouts)
        existing = set(layouts)
        loaded = []
        try:
            international = native.LoadKeyboardLayoutW("00020409", 0)
            german = native.LoadKeyboardLayoutW("00000407", 0)
            self.assertTrue(
                international and german,
                "The native layout test cannot pass without both test layouts.",
            )
            loaded.extend([international, german])
            with patch.object(native, "GetKeyState", return_value=0):
                translator = KeyTranslator()
            with patch.object(native, "GetKeyboardLayout", return_value=international):
                self.assertIsNone(translator.translate(0xDE, 0x28, 0, True, False, ()))
                event = translator.translate(ord("E"), 0x12, 0, True, False, ())
                assert event is not None
                self.assertEqual(event.text(), "é")
                self.assertIsNone(translator.translate(0xDE, 0x28, 0, True, False, ()))
                event = translator.translate(0x20, 0x39, 0, True, False, ())
                assert event is not None
                self.assertEqual(event.text(), "'")
                self.assertIsNone(translator.translate(0xDE, 0x28, 0, True, False, ()))
                self.assertIsNone(translator.translate(0x08, 0x0E, 0, True, False, ()))
                event = translator.translate(ord("E"), 0x12, 0, True, False, ())
                assert event is not None
                self.assertEqual(event.text(), "e")
            with patch.object(native, "GetKeyboardLayout", return_value=german):
                event = translator.translate(
                    ord("Q"), 0x10, 0, True, False, (0xA2, 0xA5)
                )
                assert event is not None
                self.assertEqual(event.text(), "@")
                self.assertFalse(
                    event.modifiers()
                    & (
                        Qt.KeyboardModifier.ControlModifier
                        | Qt.KeyboardModifier.AltModifier
                    )
                )
            translator.reset()
        finally:
            for layout in loaded:
                if layout not in existing:
                    native.UnloadKeyboardLayout(layout)


if __name__ == "__main__":
    unittest.main()
