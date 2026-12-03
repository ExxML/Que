"""Tests for the window policy's fail-closed paths.

Every Que window must be excluded from screen capture and unable to take focus before its
first visible frame. When Windows refuses or cannot confirm any of that, the window must stay
hidden. The native surface probe proves the success path on real windows; these tests force
each failure through a fake Win32 layer and check that nothing is shown.
"""

import ctypes
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from PyQt6 import sip
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QWidget
from qt_application import application

from core import window_policy
from core.ai_sender import AISender
from core.chat_history import ChatHistory
from core.screenshot_manager import ScreenshotManager
from core.settings import SettingsStore
from core.window_policy import (
    SWP_HIDEWINDOW,
    SWP_NOACTIVATE,
    SWP_SHOWWINDOW,
    SWP_VISIBILITY_ONLY,
    WDA_EXCLUDEFROMCAPTURE,
    WDA_NONE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TRANSPARENT,
    WindowPolicy,
    _CallWindowMessage,
    _WindowPosition,
)
from ui.theme import DANGER_COLOR, qcolor
from ui.window.main_window import MainWindow
from ui.window.system_tray import CAPTURE_WARNING, SystemTray

REQUIRED = WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED
WM_WINDOWPOSCHANGING, WM_NCDESTROY = 0x46, 0x82
HCBT_ACTIVATE, HCBT_SETFOCUS, HCBT_CREATEWND = 5, 9, 3


class FakeUser32:
    """Stand in for user32, with switches to make each protection step fail."""

    def __init__(self) -> None:
        self.style = 0
        self.affinity = WDA_EXCLUDEFROMCAPTURE
        self.style_sticks = True
        self.set_style_fails = False
        self.layered_fails = False
        self.set_affinity_fails = False
        self.get_affinity_fails = False
        self.affinity_sticks = True
        self.next_hook = MagicMock(return_value=42)
        self.visible: set[int] = set()
        self.positions: list[tuple[int, int]] = []
        self.foreground = 900
        self.block_position = False
        self.block_hide = False

    def IsWindowVisible(self, hwnd: int) -> int:
        """Report the simulated native visibility."""
        return int(hwnd in self.visible)

    def SetWindowPos(self, hwnd: int, *_args: Any) -> int:
        """Apply native visibility and record any unintended activation."""
        flags = int(_args[-1])
        self.positions.append((hwnd, flags))
        if self.block_position:
            return 0
        if flags & SWP_HIDEWINDOW:
            self.visible.discard(hwnd)
        if flags & SWP_SHOWWINDOW:
            self.visible.add(hwnd)
        if not flags & SWP_NOACTIVATE:
            self.foreground = hwnd
        return 1

    def ShowWindow(self, hwnd: int, _mode: int) -> int:
        """Hide the simulated window using the fallback API."""
        if not self.block_hide:
            self.visible.discard(hwnd)
        return 1

    def GetWindowLongPtrW(self, _hwnd: int, _index: int) -> int:
        """Return the window's extended style.

        Returns:
            int: The style bits.
        """
        return self.style

    def SetWindowLongPtrW(self, _hwnd: int, _index: int, style: int) -> int:
        """Apply the extended style unless told to fail.

        Args:
            style (int): The requested style bits.

        Returns:
            int: The previous style, or zero on failure.
        """
        if self.set_style_fails:
            ctypes.set_last_error(5)
            return 0
        previous = self.style
        if self.style_sticks:
            self.style = style
        return previous or 1

    def SetLayeredWindowAttributes(self, *_args: Any) -> int:
        """Make the window opaque-layered unless told to fail.

        Returns:
            int: Whether it succeeded.
        """
        return 0 if self.layered_fails else 1

    def SetWindowDisplayAffinity(self, _hwnd: int, affinity: int) -> int:
        """Record the capture affinity unless told to fail.

        Args:
            affinity (int): The requested affinity.

        Returns:
            int: Whether it succeeded.
        """
        if self.set_affinity_fails:
            return 0
        if self.affinity_sticks:
            self.affinity = affinity
        return 1

    def GetWindowDisplayAffinity(self, _hwnd: int, affinity: Any) -> int:
        """Report the capture affinity unless told to fail.

        Args:
            affinity (Any): A byref DWORD receiving it.

        Returns:
            int: Whether it succeeded.
        """
        if self.get_affinity_fails:
            return 0
        affinity._obj.value = self.affinity
        return 1

    def CallNextHookEx(self, *args: Any) -> int:
        """Pass a hook message on.

        Returns:
            int: The next hook's result.
        """
        return int(self.next_hook(*args))


class FakeComctl32:
    """Stand in for comctl32's window subclassing."""

    def __init__(self) -> None:
        self.subclass_fails = False
        self.removed: list[int] = []

    def SetWindowSubclass(self, *_args: Any) -> int:
        """Install the visibility guard unless told to fail.

        Returns:
            int: Whether it succeeded.
        """
        return 0 if self.subclass_fails else 1

    def RemoveWindowSubclass(self, hwnd: int, *_args: Any) -> int:
        """Record a removed guard.

        Args:
            hwnd (int): The window.

        Returns:
            int: Success.
        """
        self.removed.append(hwnd)
        return 1

    def DefSubclassProc(self, *_args: Any) -> int:
        """Run the default procedure.

        Returns:
            int: A marker value.
        """
        return 9


class PolicyTestCase(unittest.TestCase):
    """Build a policy with native enforcement switched on over the fakes."""

    def setUp(self) -> None:
        """Create the policy and patch its Win32 handles."""
        self.app = application()
        self.user32, self.comctl32 = FakeUser32(), FakeComctl32()
        for name, value in (("native", self.user32), ("controls", self.comctl32)):
            patcher = patch.object(window_policy, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.policy = WindowPolicy(self.app)  # Offscreen: installs no real hooks
        self.addCleanup(
            self.policy.setParent, None
        )  # So install_window_policy never reuses it
        self.addCleanup(self.policy.close)
        self.policy.native_enabled = True
        self.failures: list[str] = []
        self.policy.failed.connect(self.failures.append)


class ProtectTests(PolicyTestCase):
    """Refuse to show a window unless every protection is applied and verified."""

    def test_success_applies_styles_and_capture_exclusion(self) -> None:
        """Apply the input styles and capture exclusion, then confirm both."""
        self.assertTrue(self.policy.protect(100))
        self.assertEqual(self.user32.style & REQUIRED, REQUIRED)
        self.assertEqual(self.user32.affinity, WDA_EXCLUDEFROMCAPTURE)
        self.assertIn(100, self.policy.subclassed)
        self.assertEqual(self.failures, [])

    def test_visible_to_capture_when_the_user_chooses_it(self) -> None:
        """Clear capture exclusion only when the setting asks for it."""
        self.policy.capture_hidden = False
        self.assertTrue(self.policy.protect(100))
        self.assertEqual(self.user32.affinity, WDA_NONE)

    def test_every_failed_step_blocks_the_window(self) -> None:
        """Fail closed when any step fails or cannot be verified."""
        for switch, value in (
            ("subclass_fails", True),
            ("set_style_fails", True),
            ("layered_fails", True),
            ("style_sticks", False),
            ("set_affinity_fails", True),
            ("get_affinity_fails", True),
            ("affinity_sticks", False),
        ):
            with self.subTest(switch=switch):
                self.user32, self.comctl32 = FakeUser32(), FakeComctl32()
                self.user32.affinity = WDA_NONE
                target = self.comctl32 if switch == "subclass_fails" else self.user32
                setattr(target, switch, value)
                with (
                    patch.object(window_policy, "native", self.user32),
                    patch.object(window_policy, "controls", self.comctl32),
                ):
                    self.policy.subclassed.clear()
                    self.assertFalse(self.policy.protect(200 + len(self.failures)))
        self.assertEqual(len(self.failures), 7)
        self.assertFalse(self.policy.preparing)

    def test_reentrant_protection_does_not_recurse(self) -> None:
        """Let a nested position change through while the same window is being prepared."""
        self.policy.preparing.add(100)
        self.assertTrue(self.policy.protect(100))
        self.assertEqual(self.user32.style, 0)  # Nothing re-applied

    def test_disabled_policy_protects_nothing(self) -> None:
        """Report no protection once the policy is closed."""
        self.policy.native_enabled = False
        self.assertFalse(self.policy.protect(100))
        self.policy.set_capture_hidden(False)
        self.assertFalse(self.policy.capture_hidden)

    def test_errors_are_reported_once(self) -> None:
        """Emit each distinct protection error a single time."""
        self.policy._report(100, "protection", "same")
        self.policy._report(100, "protection", "same")
        self.assertEqual(self.failures, ["same"])

    def test_errors_resolve_independently_and_can_recur(self) -> None:
        """Clear only the protection check that recovered and keep a diagnostic history."""
        self.user32.get_affinity_fails = True
        for hwnd in (100, 200):
            self.assertFalse(self.policy.protect(hwnd))
        self.policy._report(
            100, "visibility", "Window visibility could not be verified."
        )
        self.user32.get_affinity_fails = False
        self.assertTrue(self.policy.protect(100))
        self.assertEqual(
            set(self.policy.active_warnings), {(100, "visibility"), (200, "capture")}
        )
        self.user32.get_affinity_fails = True
        self.assertFalse(self.policy.protect(100))
        self.assertIn((100, "capture"), self.policy.active_warnings)
        self.assertEqual(len(self.policy.errors), 3)

    def test_capture_setting_reapplies_to_existing_windows(self) -> None:
        """Apply a capture-setting change to every already-created window."""
        widget = QWidget()
        widget.winId()
        self.addCleanup(widget.close)
        with patch.object(self.policy, "protect") as protect:
            self.policy.set_capture_hidden(False)
        protect.assert_any_call(int(widget.winId()))


class NativeCallbackTests(PolicyTestCase):
    """Keep focus out of Que and windows hidden, even when a callback fails."""

    def position(self, flags: int) -> _WindowPosition:
        """Build a proposed window position.

        Args:
            flags (int): SWP_* flags.

        Returns:
            _WindowPosition: The structure.
        """
        return _WindowPosition(0, 0, 0, 0, 0, 0, flags)

    def test_activation_and_focus_are_vetoed(self) -> None:
        """Refuse native activation and focus, and pass every other CBT event on."""
        self.assertEqual(self.policy._on_activation(HCBT_ACTIVATE, 0, 0), 1)
        self.assertEqual(self.policy._on_activation(HCBT_SETFOCUS, 0, 0), 1)
        self.assertEqual(self.policy._on_activation(HCBT_CREATEWND, 0, 0), 42)

    def test_activation_veto_survives_errors(self) -> None:
        """Still refuse activation if passing the event on raises."""
        self.user32.next_hook.side_effect = RuntimeError
        self.assertEqual(self.policy._on_activation(HCBT_CREATEWND, 0, 0), 0)
        with patch.object(window_policy, "native", None):
            self.assertEqual(self.policy._on_activation(HCBT_ACTIVATE, 0, 0), 1)

    def test_show_is_blocked_when_protection_fails(self) -> None:
        """Turn a show into a hide in the window procedure if protection fails."""
        position = self.position(SWP_SHOWWINDOW)
        with patch.object(self.policy, "protect", return_value=False):
            self.assertEqual(
                self.policy._window_proc(
                    1, WM_WINDOWPOSCHANGING, 0, ctypes.addressof(position), 1, 0
                ),
                9,
            )
        self.assertFalse(position.flags & SWP_SHOWWINDOW)
        self.assertTrue(position.flags & SWP_HIDEWINDOW)
        self.assertIn(1, self.policy.pending_handles)
        self.policy._retry_visibility()
        # The owner's later SW_HIDE would send no message, so only its next show may reveal it.
        self.assertNotIn(1, self.policy.pending_handles)
        self.assertNotIn(1, self.user32.visible)
        self.assertEqual(self.user32.positions, [])
        self.assertEqual(self.user32.foreground, 900)

    def test_native_hide_and_destroy_cancel_blocked_show(self) -> None:
        """Forget native handles which the caller hides or destroys before recovery."""
        self.policy.pending_handles.update((1, 2))
        self.policy._report(1, "protection", "first")
        self.policy._report(2, "protection", "second")
        position = self.position(SWP_HIDEWINDOW)
        self.policy._window_proc(
            1, WM_WINDOWPOSCHANGING, 0, ctypes.addressof(position), 1, 0
        )
        self.policy._window_proc(2, WM_NCDESTROY, 0, 0, 1, 0)
        self.policy._retry_visibility()
        self.assertEqual(self.user32.positions, [])
        self.assertEqual(self.policy.active_warnings, {})

    def test_destroyed_window_without_a_guard_clears_its_warning(self) -> None:
        """Forget a protection failure even if installing the subclass failed."""
        self.comctl32.subclass_fails = True
        self.assertFalse(self.policy.protect(300))
        message = _CallWindowMessage(0, 0, WM_NCDESTROY, 300)
        self.policy._on_native_message(0, 0, ctypes.addressof(message))
        self.assertEqual(self.policy.active_warnings, {})

    def test_show_is_blocked_when_the_procedure_raises(self) -> None:
        """Hide the window if the guard itself fails."""
        position = self.position(SWP_SHOWWINDOW)
        with patch.object(self.policy, "protect", side_effect=RuntimeError):
            self.assertEqual(
                self.policy._window_proc(
                    1, WM_WINDOWPOSCHANGING, 0, ctypes.addressof(position), 1, 0
                ),
                0,
            )
        self.assertTrue(position.flags & SWP_HIDEWINDOW)

    def test_native_widget_guard_queues_the_widget_identity(self) -> None:
        """Retry by widget identity when a guarded HWND belongs to Qt."""
        widget = QWidget()
        widget.show()
        self.addCleanup(widget.close)
        position = self.position(SWP_SHOWWINDOW)
        with (
            patch.object(self.policy, "protect", return_value=False),
            patch.object(QWidget, "find", return_value=widget),
        ):
            self.policy._window_proc(
                int(widget.winId()),
                WM_WINDOWPOSCHANGING,
                0,
                ctypes.addressof(position),
                1,
                0,
            )
        self.assertEqual(self.policy.pending_widgets, {widget})
        self.assertFalse(self.policy.pending_handles)

    def test_protected_show_goes_ahead(self) -> None:
        """Let a protected window show, and drop the guard when the window is destroyed."""
        position = self.position(SWP_SHOWWINDOW)
        self.policy.subclassed.add(1)
        self.policy._window_proc(
            1, WM_WINDOWPOSCHANGING, 0, ctypes.addressof(position), 1, 0
        )
        self.assertTrue(position.flags & SWP_SHOWWINDOW)
        self.policy._window_proc(1, WM_NCDESTROY, 0, 0, 1, 0)
        self.assertNotIn(1, self.policy.subclassed)
        self.assertEqual(self.comctl32.removed, [1])

    def test_new_native_windows_are_guarded_before_showing(self) -> None:
        """Guard and protect a native top-level window as Windows proposes showing it."""
        position = self.position(SWP_SHOWWINDOW)
        message = _CallWindowMessage(
            ctypes.addressof(position), 0, WM_WINDOWPOSCHANGING, 300
        )
        with patch.object(self.policy, "protect") as protect:
            self.assertEqual(
                self.policy._on_native_message(0, 0, ctypes.addressof(message)), 42
            )
        self.assertIn(300, self.policy.subclassed)
        protect.assert_called_once_with(300)
        self.assertEqual(
            self.policy._on_native_message(-1, 0, 0), 42
        )  # Negative codes pass straight on
        self.user32.next_hook.side_effect = RuntimeError
        self.assertEqual(self.policy._on_native_message(-1, 0, 0), 0)

    def test_window_id_change_before_creation_protects_nothing(self) -> None:
        """Skip a handle change on a widget that has no native window yet."""
        widget = QWidget()
        self.addCleanup(widget.deleteLater)
        with patch.object(self.policy, "protect") as protect:
            self.policy.eventFilter(widget, QEvent(QEvent.Type.WinIdChange))
        protect.assert_not_called()

    def test_popup_is_converted_before_native_show(self) -> None:
        """Polish a Qt popup into a protected non-activating tool window."""
        widget = QWidget(None, Qt.WindowType.Popup)
        self.addCleanup(widget.close)
        self.policy.eventFilter(widget, QEvent(QEvent.Type.Polish))
        self.assertEqual(widget.windowType(), Qt.WindowType.Tool)
        self.assertTrue(
            widget.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        )


class VisibilityRecoveryTests(PolicyTestCase):
    """Preserve explicit visibility requests across capture verification failures."""

    def widget(self) -> QWidget:
        """Create a widget that is closed after the regression runs."""
        widget = QWidget()
        self.addCleanup(widget.close)
        return widget

    def test_first_show_waits_for_verification(self) -> None:
        """Retry a failed initial show on the GUI timer without taking foreground."""
        widget = self.widget()
        self.user32.get_affinity_fails = True
        widget.show()
        hwnd = int(widget.winId())
        self.assertTrue(self.policy.retry_timer.isActive())
        self.policy._retry_visibility()
        self.assertNotIn(hwnd, self.user32.visible)
        before_restore = MagicMock()
        self.policy.before_restore.connect(
            lambda: before_restore(
                dict(self.policy.active_warnings), set(self.user32.visible)
            )
        )
        self.user32.get_affinity_fails = False
        self.policy.retry_timer.timeout.emit()
        before_restore.assert_called_once_with({}, set())
        self.assertEqual(self.user32.visible, {hwnd})
        self.assertEqual(self.user32.foreground, 900)
        self.assertFalse(self.policy.retry_timer.isActive())

    def test_restore_repaints_the_surface(self) -> None:
        """Repaint a restored surface, which Qt never exposed and so would leave blank."""
        widget = self.widget()
        self.user32.get_affinity_fails = True
        widget.show()
        self.user32.get_affinity_fails = False
        with patch.object(widget, "update") as update:
            self.policy._retry_visibility()
        update.assert_called_once_with()

    def test_hide_after_restore_hides_the_native_surface(self) -> None:
        """Hide a surface the retry restored, which Qt still records as never shown."""
        widget = self.widget()
        self.user32.get_affinity_fails = True
        widget.show()
        hwnd = int(widget.winId())
        self.user32.get_affinity_fails = False
        self.policy._retry_visibility()
        self.assertEqual(self.user32.visible, {hwnd})
        widget.hide()
        self.assertEqual(self.user32.visible, set())
        self.assertEqual(self.user32.foreground, 900)
        self.policy._retry_visibility()
        self.assertEqual(self.user32.visible, set())

    def test_capture_reenabled_hides_visible_surface_on_failure(self) -> None:
        """Hide a capturable surface immediately and restore only that surface."""
        widget, hidden = self.widget(), self.widget()
        hidden.winId()
        self.policy.set_capture_hidden(False)
        widget.show()
        hwnd = int(widget.winId())
        self.user32.visible.add(hwnd)
        self.assertEqual(self.user32.affinity, WDA_NONE)
        self.user32.affinity_sticks = False
        self.policy.set_capture_hidden(True)
        self.assertEqual(self.user32.visible, set())
        self.assertEqual(self.policy.pending_widgets, {widget})
        self.user32.affinity_sticks = True
        self.policy._retry_visibility()
        self.assertEqual(self.user32.visible, {hwnd})
        self.assertEqual(self.user32.affinity, WDA_EXCLUDEFROMCAPTURE)
        self.assertEqual(self.user32.foreground, 900)

    def test_handle_change_verifies_the_replacement_handle(self) -> None:
        """Keep the replacement handle hidden until its capture affinity verifies."""
        widget = self.widget()
        widget.show()
        hwnd = int(widget.winId())
        replacement = hwnd + 10000
        self.user32.visible.add(replacement)
        self.user32.set_affinity_fails = True
        with patch.object(widget, "effectiveWinId", return_value=replacement):
            self.policy.eventFilter(widget, QEvent(QEvent.Type.WinIdChange))
            self.assertEqual(self.user32.visible, set())
            self.user32.set_affinity_fails = False
            self.policy._retry_visibility()
        self.assertEqual(self.user32.visible, {replacement})
        self.assertEqual(self.user32.foreground, 900)

    def test_hide_close_and_quit_cancel_recovery(self) -> None:
        """Keep abandoned show requests hidden after protection becomes available."""
        widgets = [self.widget() for _ in range(3)]
        self.user32.set_affinity_fails = True
        for widget in widgets:
            widget.show()
        widgets[0].hide()
        widgets[1].close()
        self.assertEqual(self.policy.pending_widgets, {widgets[2]})
        self.assertEqual(
            set(self.policy.active_warnings), {(int(widgets[2].winId()), "capture")}
        )
        self.policy.close()
        self.assertEqual(self.policy.active_warnings, {})
        self.user32.set_affinity_fails = False
        self.policy._retry_visibility()
        self.assertEqual(self.user32.positions, [])

    def test_pending_window_can_be_shown_with_protection_disabled(self) -> None:
        """Respect an explicit switch to capture-enabled mode during a pending show."""
        widget = self.widget()
        self.user32.affinity = WDA_NONE
        self.user32.affinity_sticks = False
        widget.show()
        self.policy.set_capture_hidden(False)
        self.policy._retry_visibility()
        self.assertEqual(self.user32.visible, {int(widget.winId())})
        self.assertEqual(self.user32.affinity, WDA_NONE)

    def test_capture_reenabled_hides_existing_native_surface(self) -> None:
        """Hide a native-only window during a settings change and never re-show it ourselves."""
        self.policy.subclassed.add(400)
        self.user32.visible.add(400)
        self.user32.set_affinity_fails = True
        self.user32.block_position = True
        self.policy.set_capture_hidden(True)
        self.assertEqual(self.user32.visible, set())
        self.assertEqual(self.policy.pending_handles, {400})
        self.policy._retry_visibility()
        self.assertEqual(self.policy.pending_handles, {400})
        self.assertIn((400, "capture"), self.policy.active_warnings)
        self.user32.set_affinity_fails = False
        self.user32.block_position = False
        self.policy._retry_visibility()
        self.assertEqual(self.policy.pending_handles, set())
        self.assertEqual(self.user32.visible, set())
        self.assertEqual(self.policy.active_warnings, {})

    def test_native_hide_failure_keeps_qt_show_blocked(self) -> None:
        """Suppress Qt display when both native hide operations fail."""
        widget = self.widget()
        widget.show()
        self.user32.visible.add(int(widget.winId()))
        self.user32.block_position = self.user32.block_hide = True
        self.user32.get_affinity_fails = True
        self.policy.set_capture_hidden(True)
        self.assertTrue(widget.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen))

    def test_hidden_widget_failure_leaves_no_active_warning(self) -> None:
        """Keep a hidden surface's failure out of the banner, since its next show reverifies."""
        hidden = self.widget()
        hidden.winId()
        self.user32.get_affinity_fails = True
        self.policy.set_capture_hidden(True)
        self.assertEqual(self.policy.active_warnings, {})
        self.assertEqual(self.policy.pending_widgets, set())

    def test_destroyed_widget_is_removed_from_a_pending_retry(self) -> None:
        """Discard a deleted widget even if a close or hide event was missed."""
        widget = QWidget()
        self.policy.pending_widgets.add(widget)
        self.policy.capture_override = widget
        sip.delete(widget)
        self.policy._retry_visibility()
        self.assertFalse(self.policy.pending_widgets)
        self.assertIsNone(self.policy.capture_override)

    def test_retry_waits_for_a_recreated_handle(self) -> None:
        """Keep a show pending while Qt recreates the native surface."""
        widget = self.widget()
        widget.show()
        self.policy.pending_widgets.add(widget)
        with patch.object(widget, "effectiveWinId", return_value=None):
            self.policy._retry_visibility()
        self.assertIn(widget, self.policy.pending_widgets)


class TrayRecoveryTests(PolicyTestCase):
    """Exercise tray commands, window recovery and the capture warning together."""

    def setUp(self) -> None:
        """Build the production tray and overlay over isolated settings and mocked Win32."""
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.store = SettingsStore(root / "config.json")
        self.store.save_system_tray(False)
        with (
            patch("core.provider_catalog.ProviderCatalog.refresh", return_value=1),
            patch(
                "ui.window.main_window.ChatHistory",
                return_value=ChatHistory(root / "history.json"),
            ),
            patch(  # Earlier tests leave their own policy on the shared app
                "ui.window.main_window.install_window_policy",
                return_value=self.policy,
            ),
        ):
            self.window = MainWindow(AISender(self.store), ScreenshotManager())
        self.addCleanup(self.window.close)
        self.window.visibility_timer.stop()
        self.tray = SystemTray(self.window, MagicMock())
        self.addCleanup(self.tray.hide)
        self.addCleanup(self.tray.menu.close)

    def fail_capture(self) -> int:
        """Request the main window with its capture verification failing.

        Returns:
            int: The blocked main window handle.
        """
        self.window.hide()
        self.user32.get_affinity_fails = True
        self.window.show()
        self.app.processEvents()
        return int(self.window.winId())

    def test_recovery_action_restores_with_warning_and_keeps_retrying(self) -> None:
        """Show on the explicit action, keep the tray's look, and reset the tray on recovery."""
        icon = self.tray.icon().cacheKey()
        self.assertFalse(self.tray.isVisible())
        self.assertFalse(self.tray.show_action.isVisible())
        hwnd = self.fail_capture()
        self.assertNotIn(hwnd, self.user32.visible)
        self.assertTrue(self.tray.isVisible())
        self.assertTrue(self.tray.show_action.isVisible())
        self.assertFalse(self.window.status_banner.wanted())
        self.assertEqual(self.tray.toolTip(), "")
        self.assertEqual(self.tray.icon().cacheKey(), icon)

        self.tray.show_action.trigger()
        self.assertIn(hwnd, self.user32.visible)
        self.assertTrue(self.window.status_banner.wanted())
        self.assertTrue(self.policy.retry_timer.isActive())
        self.assertTrue(self.store.capture_hidden())
        self.assertEqual(self.user32.foreground, 900)
        painter = MagicMock()
        self.window._paint_frame(painter)
        self.assertEqual(painter.setPen.call_args.args[0].color(), qcolor(DANGER_COLOR))

        with patch.object(
            self.user32,
            "GetWindowDisplayAffinity",
            wraps=self.user32.GetWindowDisplayAffinity,
        ) as verify:
            self.policy.retry_timer.timeout.emit()
            verify.assert_called_once()
        self.assertIn(hwnd, self.user32.visible)
        self.user32.get_affinity_fails = False
        self.policy.retry_timer.timeout.emit()
        self.app.processEvents()
        self.assertIsNone(self.policy.capture_override)
        self.assertFalse(self.policy.retry_timer.isActive())
        self.assertFalse(self.window.status_banner.wanted())
        self.assertFalse(self.tray.isVisible())
        self.assertFalse(self.tray.show_action.isVisible())
        self.assertIs(self.tray.contextMenu(), self.tray.menu)
        self.assertIn(hwnd, self.user32.visible)
        self.window._paint_frame(painter)
        self.assertNotEqual(
            painter.setPen.call_args.args[0].color(), qcolor(DANGER_COLOR)
        )

    def test_border_turns_red_when_native_hide_fails(self) -> None:
        """Flag a window that stays on screen and capturable because hiding it failed."""
        self.window.show()
        hwnd = int(self.window.winId())
        self.user32.visible.add(hwnd)
        self.user32.block_position = self.user32.block_hide = True
        self.user32.get_affinity_fails = True
        self.window.set_capture_hidden(True)
        self.assertIn(hwnd, self.user32.visible)
        painter = MagicMock()
        self.window._paint_frame(painter)
        self.assertEqual(painter.setPen.call_args.args[0].color(), qcolor(DANGER_COLOR))

    def test_recovery_menu_is_available_during_failure_and_preserves_tray_setting(
        self,
    ) -> None:
        """Keep the recovery action above Quit, then restore the saved tray preference."""
        hwnd = self.fail_capture()
        self.window.settings_page.tray_checkbox.setChecked(True)
        self.assertTrue(self.store.system_tray())
        menu = self.tray.contextMenu()
        self.assertIs(menu, self.tray.menu)
        assert menu is not None
        self.assertEqual(
            [action.text() for action in menu.actions()], [CAPTURE_WARNING, "Quit"]
        )
        menu.actions()[0].trigger()
        self.assertIn(hwnd, self.user32.visible)
        self.user32.get_affinity_fails = False
        self.policy.retry_timer.timeout.emit()
        self.app.processEvents()
        self.assertIsNone(self.policy.capture_override)
        self.assertTrue(self.tray.isVisible())
        self.assertFalse(self.tray.show_action.isVisible())

        hwnd = self.fail_capture()
        self.tray.show_action.trigger()
        self.assertIn(hwnd, self.user32.visible)

        self.window.hide()
        self.app.processEvents()
        self.assertNotIn(hwnd, self.user32.visible)
        self.assertIn(
            (hwnd, SWP_VISIBILITY_ONLY | SWP_HIDEWINDOW), self.user32.positions
        )
        self.assertIsNone(self.policy.capture_override)
        self.assertTrue(self.tray.isVisible())
        self.assertFalse(self.tray.show_action.isVisible())
        self.assertEqual(self.tray.toolTip(), "")

        with patch.object(self.window, "toggle_window_visibility") as toggle:
            self.tray.activated.emit(QSystemTrayIcon.ActivationReason.Context)
            toggle.assert_not_called()
            self.tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
            toggle.assert_called_once_with()
        with patch.object(self.window, "quit_app") as quit_app:
            self.tray.menu.actions()[-1].trigger()
            quit_app.assert_called_once_with()

    def test_override_applies_only_to_the_main_window_and_requires_input_protection(
        self,
    ) -> None:
        """Keep other windows hidden and revoke visibility if input verification then fails."""
        hwnd = self.fail_capture()
        other = QWidget()
        self.addCleanup(other.close)
        other.show()
        self.tray.show_action.trigger()
        self.assertEqual(self.user32.visible, {hwnd})
        position = _WindowPosition(hwnd, 0, 0, 0, 0, 0, SWP_SHOWWINDOW)
        self.policy._window_proc(
            hwnd, WM_WINDOWPOSCHANGING, 0, ctypes.addressof(position), 1, 0
        )
        self.assertTrue(position.flags & SWP_SHOWWINDOW)
        self.assertTrue(position.flags & SWP_NOACTIVATE)

        self.user32.style = 0
        self.user32.set_style_fails = True
        self.policy.retry_timer.timeout.emit()
        self.app.processEvents()
        self.assertNotIn(hwnd, self.user32.visible)
        self.assertFalse(self.tray.isVisible())
        self.policy.show_without_capture_protection(self.window)
        self.assertNotIn(hwnd, self.user32.visible)

    def test_tray_menu_opens_with_full_protection_when_only_capture_fails(
        self,
    ) -> None:
        """Open the tray menu as a protected popup, and block it if input protection fails."""
        self.fail_capture()
        menu = self.tray.menu
        menu.show()
        hwnd = int(menu.winId())
        self.assertFalse(menu.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen))
        self.assertTrue(menu.windowFlags() & Qt.WindowType.WindowTransparentForInput)
        self.assertTrue(menu.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        self.assertEqual(self.user32.style & REQUIRED, REQUIRED)
        self.assertIn((hwnd, "capture"), self.policy.active_warnings)
        position = _WindowPosition(hwnd, 0, 0, 0, 0, 0, SWP_SHOWWINDOW)
        self.policy._window_proc(
            hwnd, WM_WINDOWPOSCHANGING, 0, ctypes.addressof(position), 1, 0
        )
        self.assertTrue(position.flags & SWP_SHOWWINDOW)
        menu.hide()

        self.user32.style = 0
        self.user32.set_style_fails = True
        menu.show()
        self.assertTrue(menu.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen))
        menu.hide()
        self.user32.set_style_fails = False
        self.user32.get_affinity_fails = False
        menu.show()
        self.assertFalse(menu.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen))
        self.assertNotIn((hwnd, "capture"), self.policy.active_warnings)

    def test_tray_menu_stays_hidden_unprotected_unless_recovery_is_listed(
        self,
    ) -> None:
        """Block a capturable tray menu outside recovery, and close it when recovery ends."""
        menu = self.tray.menu
        self.user32.get_affinity_fails = True
        menu.show()
        self.assertIsNone(self.policy.tray_menu)
        self.assertTrue(menu.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen))
        self.assertNotIn(int(menu.winId()), self.user32.visible)
        menu.hide()

        self.fail_capture()
        self.assertIs(self.policy.tray_menu, menu)
        menu.show()
        self.assertFalse(menu.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen))

        self.window.hide()
        self.app.processEvents()
        self.assertIsNone(self.policy.tray_menu)
        self.assertFalse(menu.isVisible())


class HookInstallTests(unittest.TestCase):
    """Refuse to run without the focus and visibility hooks on Windows."""

    def test_missing_hooks_raise(self) -> None:
        """Raise if either GUI-thread hook cannot be installed, removing the first."""
        app = application()
        before = set(app.findChildren(WindowPolicy))

        def detach() -> None:
            """Detach the half-built policies so install_window_policy never reuses them."""
            for policy in set(app.findChildren(WindowPolicy)) - before:
                policy.setParent(None)

        self.addCleanup(detach)
        user32 = MagicMock()
        for results in ([0], [7, 0]):
            with (
                self.subTest(results=results),
                patch.object(window_policy, "native", user32),
                patch.object(QApplication, "platformName", return_value="windows"),
            ):
                user32.SetWindowsHookExW.side_effect = results
                with self.assertRaises(OSError):
                    WindowPolicy(app)
        user32.UnhookWindowsHookEx.assert_called_once_with(7)


if __name__ == "__main__":
    unittest.main()
