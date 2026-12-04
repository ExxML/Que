"""Protect Qt and native transient windows before their first visible frame."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from PyQt6 import sip
from PyQt6.QtCore import (
    QEvent,
    QObject,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox, QWidget

from core.win32_hook import HOOKPROC

WDA_NONE = 0x00
WDA_EXCLUDEFROMCAPTURE = 0x11
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TRANSPARENT = 0x20
WS_EX_LAYERED = 0x80000
WS_CHILD = 0x40000000
SWP_SHOWWINDOW = 0x40
SWP_HIDEWINDOW = 0x80
SWP_NOACTIVATE = 0x10
SWP_VISIBILITY_ONLY = 0x0207 | SWP_NOACTIVATE  # Keep position, size and Z order.

native = ctypes.WinDLL("user32", use_last_error=True)
native.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
native.SetWindowDisplayAffinity.restype = wintypes.BOOL
native.GetWindowDisplayAffinity.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(wintypes.DWORD),
]
native.GetWindowDisplayAffinity.restype = wintypes.BOOL
native.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
native.GetWindowLongPtrW.restype = ctypes.c_ssize_t
native.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
native.SetWindowLongPtrW.restype = ctypes.c_ssize_t
native.SetWindowsHookExW.argtypes = [
    ctypes.c_int,
    HOOKPROC,
    wintypes.HINSTANCE,
    wintypes.DWORD,
]
native.SetWindowsHookExW.restype = wintypes.HHOOK
native.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
native.UnhookWindowsHookEx.restype = wintypes.BOOL
native.CallNextHookEx.argtypes = [
    wintypes.HHOOK,
    ctypes.c_int,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
native.CallNextHookEx.restype = wintypes.LPARAM
native.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
native.GetAncestor.restype = wintypes.HWND
native.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(wintypes.DWORD),
]
native.GetWindowThreadProcessId.restype = wintypes.DWORD
native.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
native.GetWindowRect.restype = wintypes.BOOL
native.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
native.GetWindow.restype = wintypes.HWND
native.IsWindowVisible.argtypes = [wintypes.HWND]
native.IsWindowVisible.restype = wintypes.BOOL
native.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
native.SetWindowPos.restype = wintypes.BOOL
native.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
native.ShowWindow.restype = wintypes.BOOL
native.SetLayeredWindowAttributes.argtypes = [
    wintypes.HWND,
    wintypes.DWORD,
    ctypes.c_ubyte,
    wintypes.DWORD,
]
native.SetLayeredWindowAttributes.restype = wintypes.BOOL
SUBCLASSPROC = ctypes.WINFUNCTYPE(
    wintypes.LPARAM,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
    ctypes.c_size_t,
    ctypes.c_size_t,
)
controls = ctypes.WinDLL("comctl32", use_last_error=True)
controls.SetWindowSubclass.argtypes = [
    wintypes.HWND,
    SUBCLASSPROC,
    ctypes.c_size_t,
    ctypes.c_size_t,
]
controls.SetWindowSubclass.restype = wintypes.BOOL
controls.RemoveWindowSubclass.argtypes = [wintypes.HWND, SUBCLASSPROC, ctypes.c_size_t]
controls.RemoveWindowSubclass.restype = wintypes.BOOL
controls.DefSubclassProc.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
controls.DefSubclassProc.restype = wintypes.LPARAM


class WindowPolicy(QObject):
    """Enforce capture exclusion and non-activation for all application surfaces."""

    failed = pyqtSignal(str)
    warnings_changed = pyqtSignal()
    before_restore = pyqtSignal()

    def __init__(self, application: QApplication) -> None:
        super().__init__(application)
        self.application = application
        self.errors: list[str] = []
        self.active_warnings: dict[tuple[int, str], str] = {}
        self.capture_hidden = True
        self.capture_override: QWidget | None = None
        self.tray_menu: QWidget | None = None
        self.preparing: set[int] = set()
        self.subclassed: set[int] = set()
        self.subclass_proc = SUBCLASSPROC(self._window_proc)
        self.call_hook: int | None = None
        self.cbt_hook: int | None = None
        self.call_proc = HOOKPROC(self._on_native_message)
        self.cbt_proc = HOOKPROC(self._on_activation)
        self.native_enabled = application.platformName() == "windows"
        self.pending_widgets: set[QWidget] = set()
        self.pending_handles: set[int] = set()
        self.retry_timer = QTimer(self)
        self.retry_timer.setInterval(250)
        self.retry_timer.timeout.connect(self._retry_visibility)
        for effect in (
            Qt.UIEffect.UI_AnimateCombo,
            Qt.UIEffect.UI_AnimateMenu,
            Qt.UIEffect.UI_FadeMenu,
            Qt.UIEffect.UI_AnimateTooltip,
            Qt.UIEffect.UI_FadeTooltip,
            Qt.UIEffect.UI_AnimateToolBox,
        ):
            application.setEffectEnabled(effect, False)
        if self.native_enabled:
            thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
            self.call_hook = native.SetWindowsHookExW(
                4, self.call_proc, None, thread_id
            )
            if not self.call_hook:
                raise ctypes.WinError(ctypes.get_last_error())
            self.cbt_hook = native.SetWindowsHookExW(5, self.cbt_proc, None, thread_id)
            if not self.cbt_hook:
                error = ctypes.get_last_error()
                self.close()
                raise ctypes.WinError(error)
        application.installEventFilter(self)
        application.aboutToQuit.connect(self.close)

    def close(self) -> None:
        """Remove the GUI thread hooks after the application finishes."""
        self.native_enabled = False
        self.retry_timer.stop()
        self.pending_widgets.clear()
        self.pending_handles.clear()
        self.active_warnings.clear()
        self.capture_override = self.tray_menu = None
        self.application.removeEventFilter(self)
        for hwnd in tuple(self.subclassed):
            controls.RemoveWindowSubclass(hwnd, self.subclass_proc, 1)
        self.subclassed.clear()
        for handle in (self.call_hook, self.cbt_hook):
            if handle:
                native.UnhookWindowsHookEx(handle)
        self.call_hook = self.cbt_hook = None

    def set_capture_hidden(self, hidden: bool) -> None:
        """Choose whether Que's windows are excluded from capture and apply it to visible windows.

        Args:
            hidden (bool): Whether screenshots, recordings and screen sharing omit Que.
        """
        self.capture_hidden = hidden
        if not hidden:
            self.capture_override = None
        if not self.native_enabled:
            return
        widget_handles = set()
        for widget in self.application.topLevelWidgets():
            if widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
                hwnd = int(widget.winId())
                widget_handles.add(hwnd)
                self._check_widget(widget, hwnd, showing=False)
                if not widget.isVisible():
                    # Its next show verifies again, so keep no stale banner entry.
                    self._clear_warnings(hwnd)
        for hwnd in self.subclassed - widget_handles:
            if native.IsWindowVisible(hwnd) and not self.protect(hwnd) and hidden:
                self.pending_handles.discard(hwnd)
                self._set_native_visibility(hwnd, False)
                self.pending_handles.add(hwnd)
                self._start_retry()
        self.warnings_changed.emit()

    def needs_capture_recovery(self, widget: QWidget) -> bool:
        """Report an active capture failure on a surface waiting for verification.

        Args:
            widget (QWidget): The surface the user wants to see.

        Returns:
            bool: Whether capture verification is pending for the current handle.
        """
        return widget in self.pending_widgets and self._capture_failed(
            int(widget.effectiveWinId() or 0)
        )

    def show_without_capture_protection(self, widget: QWidget) -> None:
        """Allow this show request after explicit consent and continue verifying capture.

        Args:
            widget (QWidget): The requested surface, excluding its transient windows.
        """
        if self.needs_capture_recovery(widget):
            self.capture_override = widget
            self._retry_widget(widget)
            self.warnings_changed.emit()

    def protect(self, hwnd: int) -> bool:
        """Verify the chosen capture affinity and native input styles before showing a window.

        Args:
            hwnd (int): The application's native top-level window handle.

        Returns:
            bool: Whether all requested native protections were verified.
        """
        if not self.native_enabled:
            return False
        if hwnd in self.preparing:
            return True
        self.preparing.add(hwnd)
        condition = "protection"
        label = "Window protection failed"
        try:
            if hwnd not in self.subclassed:
                if not controls.SetWindowSubclass(hwnd, self.subclass_proc, 1, 0):
                    raise OSError("Could not install the window visibility guard.")
                self.subclassed.add(hwnd)
            style = int(native.GetWindowLongPtrW(hwnd, -20))
            required = WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED
            if style & required != required:
                ctypes.set_last_error(0)
                result = native.SetWindowLongPtrW(hwnd, -20, style | required)
                if not result and ctypes.get_last_error():
                    raise ctypes.WinError(ctypes.get_last_error())
                widget = QWidget.find(sip.voidptr(hwnd))
                if (
                    not style & WS_EX_LAYERED
                    and (
                        widget is None
                        or not widget.testAttribute(
                            Qt.WidgetAttribute.WA_TranslucentBackground
                        )
                    )
                    and not native.SetLayeredWindowAttributes(hwnd, 0, 255, 2)
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
            if int(native.GetWindowLongPtrW(hwnd, -20)) & required != required:
                raise OSError("Window input protection could not be verified.")
            condition = "capture"
            label = "Windows capture protection failed"
            self._clear_warnings(hwnd, "protection")
            wanted = WDA_EXCLUDEFROMCAPTURE if self.capture_hidden else WDA_NONE
            if not native.SetWindowDisplayAffinity(hwnd, wanted):
                raise ctypes.WinError(ctypes.get_last_error())
            affinity = wintypes.DWORD()
            if not native.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity)):
                raise ctypes.WinError(ctypes.get_last_error())
            if affinity.value != wanted:
                raise OSError("Window capture affinity could not be verified.")
            if self._override_matches(hwnd):
                self.capture_override = None
            self._clear_warnings(hwnd, "capture")
            return True
        except Exception as error:  # noqa: BLE001  # Block visibility if protection cannot be established.
            if condition == "protection":
                self._clear_warnings(hwnd, "capture")
            self._report(hwnd, condition, f"{label} for {hwnd}: {error}")
            return False
        finally:
            self.preparing.discard(hwnd)

    def is_suppressed(self, widget: QWidget) -> bool:
        """Check whether a blocked widget is still hidden at the native level.

        Args:
            widget (QWidget): The surface that would render the warning.

        Returns:
            bool: Whether the policy is holding back the widget's visibility.
        """
        return widget in self.pending_widgets and not native.IsWindowVisible(
            int(widget.effectiveWinId() or 0)
        )

    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:
        """Prepare every Qt top-level widget, including internally created popups."""
        if isinstance(watched, QWidget) and watched.isWindow() and event is not None:
            if event.type() in (QEvent.Type.Polish, QEvent.Type.Show):
                if watched.windowType() == Qt.WindowType.Popup:
                    watched.setProperty("quePopup", True)
                    watched.setWindowFlags(
                        Qt.WindowType.Tool
                        | Qt.WindowType.FramelessWindowHint
                        | Qt.WindowType.WindowStaysOnTopHint
                        | Qt.WindowType.WindowDoesNotAcceptFocus
                        | Qt.WindowType.WindowTransparentForInput
                    )
                elif event.type() == QEvent.Type.Polish:
                    flags = (
                        watched.windowFlags()
                        | Qt.WindowType.WindowDoesNotAcceptFocus
                        | Qt.WindowType.WindowTransparentForInput
                    )
                    if isinstance(watched, QMessageBox) and isinstance(
                        watched.parentWidget(), QFileDialog
                    ):
                        # Qt's picker messages must stay above the picker in the hook's hit order.
                        flags |= Qt.WindowType.WindowStaysOnTopHint
                    watched.setWindowFlags(flags)
                watched.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
                watched.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)
            if self.native_enabled and event.type() in (
                QEvent.Type.Show,
                QEvent.Type.WinIdChange,
            ):
                showing = event.type() == QEvent.Type.Show
                hwnd = int(
                    watched.winId() if showing else watched.effectiveWinId() or 0
                )
                if hwnd:
                    self._check_widget(watched, hwnd, showing=showing)
            if event.type() == QEvent.Type.Close or (
                event.type() == QEvent.Type.Hide and not event.spontaneous()
            ):
                if watched is self.capture_override:
                    self.capture_override = None
                self.pending_widgets.discard(watched)
                hwnd = int(watched.effectiveWinId() or 0)
                self.pending_handles.discard(hwnd)
                self._clear_warnings(hwnd)
                if (
                    self.native_enabled
                    and event.type() == QEvent.Type.Hide
                    and hwnd
                    and native.IsWindowVisible(hwnd)
                ):
                    # Qt skips the native hide of a surface the retry restored behind its back.
                    self._set_native_visibility(hwnd, False)
        return False

    def _check_widget(self, widget: QWidget, hwnd: int, *, showing: bool) -> None:
        """Verify a widget's current handle and retain any blocked show request.

        Args:
            widget (QWidget): The widget requesting or retaining visibility.
            hwnd (int): The current native widget handle.
            showing (bool): Whether Qt is processing a show request.
        """
        self.pending_handles.discard(hwnd)
        protected = self.protect(hwnd)
        allowed = protected or self._can_show_unprotected(hwnd)
        if showing:
            widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, not allowed)
        if not protected and (showing or self.capture_hidden and widget.isVisible()):
            if not allowed:
                self._hide_unverified(widget, hwnd)
            self._queue_widget(widget)

    def _queue_widget(self, widget: QWidget) -> None:
        """Register an affected widget and notify the tray when a show is blocked.

        Args:
            widget (QWidget): The surface awaiting protection verification.
        """
        if widget not in self.pending_widgets:
            self.pending_widgets.add(widget)
            self.warnings_changed.emit()
        self._start_retry()

    def _hide_unverified(self, widget: QWidget, hwnd: int) -> None:
        """Hide a surface without canceling its pending Qt show request.

        Args:
            widget (QWidget): The surface with unverified protection.
            hwnd (int): The current native handle.
        """
        if native.IsWindowVisible(hwnd) and not self._set_native_visibility(
            hwnd, False
        ):
            widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)

    def _capture_failed(self, hwnd: int) -> bool:
        """Check whether the active failure is capture exclusion on the given handle.

        Args:
            hwnd (int): The native handle being verified.

        Returns:
            bool: Whether requested capture protection remains unverified.
        """
        return self.capture_hidden and (hwnd, "capture") in self.active_warnings

    def _override_matches(self, hwnd: int) -> bool:
        """Match the one-time permission to the current handle of the chosen widget.

        Args:
            hwnd (int): The native handle about to be shown or reverified.

        Returns:
            bool: Whether the user approved showing this widget during a capture failure.
        """
        widget = self.capture_override
        return (
            widget is not None
            and not sip.isdeleted(widget)
            and int(widget.effectiveWinId() or 0) == hwnd
        )

    def _can_show_unprotected(self, hwnd: int) -> bool:
        """Permit an explicit request only when capture is the check that failed.

        Args:
            hwnd (int): The affected native handle.

        Returns:
            bool: Whether the user accepted unverified capture protection for this window,
                or opened the tray menu while it lists the main window's recovery command.
        """
        return self._capture_failed(hwnd) and (
            self._override_matches(hwnd)
            or self.tray_menu is not None
            and not sip.isdeleted(self.tray_menu)
            and int(self.tray_menu.effectiveWinId() or 0) == hwnd
        )

    def _start_retry(self) -> None:
        """Schedule verification on the GUI thread while a show request is pending."""
        if not self.retry_timer.isActive():
            self.retry_timer.start()

    def _retry_visibility(self) -> None:
        """Restore requested Qt surfaces that pass verification and reverify native-only windows."""
        for widget in tuple(self.pending_widgets):
            self._retry_widget(widget)
        for hwnd in tuple(self.pending_handles):
            # Never re-show these: an owner's SW_HIDE on a blocked window sends no message,
            # so only the owner's next show request reveals whether it still wants it shown.
            if self.protect(hwnd):
                self.pending_handles.discard(hwnd)
        if not self.pending_widgets and not self.pending_handles:
            self.retry_timer.stop()

    def _retry_widget(self, widget: QWidget) -> None:
        """Reverify a requested widget and restore it when protection or consent permits.

        Args:
            widget (QWidget): The requested surface awaiting verification.
        """
        if sip.isdeleted(widget) or widget.isHidden():
            if widget is self.capture_override:
                self.capture_override = None
            self.pending_widgets.discard(widget)
            return
        hwnd = int(widget.effectiveWinId() or 0)
        if not hwnd:
            return
        protected = self.protect(hwnd)
        if not protected:
            if not self._can_show_unprotected(hwnd):
                self._hide_unverified(widget, hwnd)
                return
            if native.IsWindowVisible(hwnd):
                return
        self.before_restore.emit()
        widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)
        if (
            widget in self.pending_widgets
            and int(widget.effectiveWinId() or 0) == hwnd
            and self._set_native_visibility(hwnd, True)
        ):
            # Qt never exposed the blocked window, so nothing repaints it on its own.
            widget.update()
            if protected and not self._capture_failed(hwnd):
                self.pending_widgets.discard(widget)
                self.warnings_changed.emit()

    def _set_native_visibility(self, hwnd: int, visible: bool) -> bool:
        """Apply and verify native visibility without changing the Qt show request.

        Args:
            hwnd (int): The protected top-level handle.
            visible (bool): The requested native visibility.

        Returns:
            bool: Whether the native window reached that visibility.
        """
        flag = SWP_SHOWWINDOW if visible else SWP_HIDEWINDOW
        native.SetWindowPos(hwnd, None, 0, 0, 0, 0, SWP_VISIBILITY_ONLY | flag)
        if not visible and native.IsWindowVisible(hwnd):
            native.ShowWindow(hwnd, 0)  # SW_HIDE.
        if bool(native.IsWindowVisible(hwnd)) == visible:
            self._clear_warnings(hwnd, "visibility")
            return True
        self._report(
            hwnd, "visibility", f"Window visibility could not be verified for {hwnd}."
        )
        return False

    def _report(self, hwnd: int, condition: str, message: str) -> None:
        """Record an active warning and retain each distinct diagnostic.

        Args:
            hwnd (int): The affected handle.
            condition (str): The protection or visibility check that failed.
            message (str): The protection failure to report.
        """
        key = (hwnd, condition)
        if self.active_warnings.get(key) != message:
            self.active_warnings[key] = message
            self.warnings_changed.emit()
        if message not in self.errors:
            self.errors.append(message)
            self.failed.emit(message)

    def _clear_warnings(self, hwnd: int, *conditions: str) -> None:
        """Remove resolved warnings for one handle.

        Args:
            hwnd (int): The affected handle.
            *conditions (str): The resolved checks, or all checks when omitted.
        """
        removed = [
            self.active_warnings.pop((hwnd, condition), None)
            for condition in conditions or ("protection", "capture", "visibility")
        ]
        if any(removed):
            self.warnings_changed.emit()

    def _on_activation(self, code: int, wparam: int, lparam: int) -> int:
        """Veto native activation and focus transfers into the application's GUI thread."""
        try:
            if code in (5, 9):  # HCBT_ACTIVATE and HCBT_SETFOCUS.
                return 1
            return int(native.CallNextHookEx(self.cbt_hook, code, wparam, lparam))
        except BaseException:  # noqa: BLE001  # Last-resort native callback boundary.
            return 1 if code in (5, 9) else 0

    def _on_native_message(self, code: int, wparam: int, lparam: int) -> int:
        """Install a visibility guard before new native top-level windows can be shown."""
        try:
            if code >= 0:
                message = ctypes.cast(
                    lparam, ctypes.POINTER(_CallWindowMessage)
                ).contents
                if message.message == 0x82 and int(message.hwnd) not in self.subclassed:
                    self._clear_warnings(int(message.hwnd))
                if (
                    message.message in (0x1, 0x46)
                    and not native.GetWindowLongPtrW(message.hwnd, -16) & WS_CHILD
                ):
                    hwnd = int(message.hwnd)
                    if hwnd not in self.subclassed and controls.SetWindowSubclass(
                        hwnd, self.subclass_proc, 1, 0
                    ):
                        self.subclassed.add(hwnd)
                    if message.message == 0x46:
                        position = ctypes.cast(
                            message.lparam, ctypes.POINTER(_WindowPosition)
                        ).contents
                        if position.flags & SWP_SHOWWINDOW:
                            self.protect(hwnd)
            return int(native.CallNextHookEx(self.call_hook, code, wparam, lparam))
        except BaseException:  # noqa: BLE001  # Last-resort native callback boundary.
            return 0

    def _window_proc(
        self,
        hwnd: int,
        message: int,
        wparam: int,
        lparam: int,
        _subclass_id: int,
        _reference: int,
    ) -> int:
        """Enforce visibility in the actual window procedure, where position changes are writable."""
        position: _WindowPosition | None = None
        try:
            if message == 0x46:
                position = ctypes.cast(lparam, ctypes.POINTER(_WindowPosition)).contents
                position.flags |= SWP_NOACTIVATE
                if position.flags & SWP_HIDEWINDOW and hwnd in self.pending_handles:
                    self.pending_handles.discard(hwnd)
                    self._clear_warnings(hwnd)
                if position.flags & SWP_SHOWWINDOW and (
                    hwnd in self.preparing
                    or not self.protect(hwnd)
                    and not self._can_show_unprotected(hwnd)
                ):
                    position.flags = (position.flags & ~SWP_SHOWWINDOW) | SWP_HIDEWINDOW
                    widget = QWidget.find(sip.voidptr(hwnd))
                    if widget is None:
                        self.pending_handles.add(hwnd)
                        self._start_retry()
                    else:
                        self._queue_widget(widget)
            if message == 0x82:  # WM_NCDESTROY; HWND values may subsequently be reused.
                controls.RemoveWindowSubclass(hwnd, self.subclass_proc, 1)
                self.subclassed.discard(hwnd)
                self.pending_handles.discard(hwnd)
                self._clear_warnings(hwnd)
            return int(controls.DefSubclassProc(hwnd, message, wparam, lparam))
        except BaseException:  # noqa: BLE001  # Native callbacks must not unwind into Windows.
            if position is not None:
                position.flags = (position.flags & ~SWP_SHOWWINDOW) | SWP_HIDEWINDOW
            return 0


def install_window_policy(application: QApplication) -> WindowPolicy:
    """Install one retained policy before creating any application windows.

    Args:
        application (QApplication): The application whose windows need protection.

    Returns:
        WindowPolicy: The application-owned policy instance.
    """
    existing = application.findChild(WindowPolicy)
    return existing if existing is not None else WindowPolicy(application)


class _CallWindowMessage(ctypes.Structure):
    """Represent a WH_CALLWNDPROC message with pointer-sized fields."""

    _fields_ = [
        ("lparam", wintypes.LPARAM),
        ("wparam", wintypes.WPARAM),
        ("message", wintypes.UINT),
        ("hwnd", wintypes.HWND),
    ]


class _WindowPosition(ctypes.Structure):
    """Represent a native window's proposed position and visibility flags."""

    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("after", wintypes.HWND),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("cx", ctypes.c_int),
        ("cy", ctypes.c_int),
        ("flags", wintypes.UINT),
    ]
