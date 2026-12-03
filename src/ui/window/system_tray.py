from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QAction, QIcon
from PyQt6.QtWidgets import QMenu, QSystemTrayIcon

from core.shortcut_manager import ShortcutManager
from ui.window.main_window import MainWindow

CAPTURE_WARNING = "Windows failed to verify capture protection; click to show anyway"


class SystemTray(QSystemTrayIcon):
    """Manage the system tray icon for the main window."""

    def __init__(
        self, main_window: MainWindow, shortcut_manager: ShortcutManager
    ) -> None:
        # Set icon
        icon_path = Path(__file__).resolve().parents[2] / "assets" / "blank.ico"
        icon = QIcon(str(icon_path))

        super().__init__(icon)
        self.setToolTip("")
        self.main_window = main_window
        self.shortcut_manager = shortcut_manager
        self.preferred_visible = main_window.ai_sender.settings_store.system_tray()

        # Recovery action, listed only while the main window's capture protection fails
        self.show_action = QAction(CAPTURE_WARNING, self)
        self.show_action.triggered.connect(self._show_anyway)

        # Quit action
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._quit_app)

        # Add actions to menu
        self.menu = QMenu()
        self.menu.addAction(self.show_action)
        self.menu.addAction(quit_action)

        # Set the context menu
        self.setContextMenu(self.menu)

        # Connect the activated signal (click) to toggle the window
        self.activated.connect(self._on_tray_activated)
        main_window.settings_page.system_tray_saved.connect(self._set_preferred_visible)
        main_window.window_policy.warnings_changed.connect(  # type: ignore[call-arg]  # PyQt's stub omits the connection type.
            self._sync, Qt.ConnectionType.QueuedConnection
        )
        self._sync()

    def _set_preferred_visible(self, visible: bool) -> None:
        """Apply the saved tray visibility without removing an active recovery action.

        Args:
            visible (bool): Whether the tray icon should be visible.
        """
        self.preferred_visible = visible
        self._sync()

    def _sync(self) -> None:
        """List the recovery action, and keep the tray reachable, only during a capture failure."""
        policy = self.main_window.window_policy
        active = policy.needs_capture_recovery(self.main_window)
        if policy.tray_menu is self.menu and not active:
            self.menu.close()  # It may have opened without capture protection.
        # The menu may open unprotected only while it lists the recovery action
        policy.tray_menu = self.menu if active else None
        self.show_action.setVisible(active)
        self.setVisible(self.preferred_visible or active)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        """Handle system tray icon activation events.

        Args:
            reason (QSystemTrayIcon.ActivationReason): The reason the tray icon was activated.
        """
        # Show/Hide on left click
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.main_window.toggle_window_visibility()

    def _show_anyway(self) -> None:
        """Allow the current show request while Windows keeps retrying capture protection."""
        self.main_window.window_policy.show_without_capture_protection(self.main_window)

    def _quit_app(self) -> None:
        """Quit the application via the main window."""
        self.main_window.quit_app()
