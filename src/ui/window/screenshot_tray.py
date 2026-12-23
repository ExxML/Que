from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtWidgets import QHBoxLayout, QPushButton, QScrollArea, QWidget

from core.screenshot_manager import ScreenshotManager
from ui.chat.chat_bubble import PREVIEW_HEIGHT, PREVIEW_WIDTH, ScreenshotPreview
from ui.theme import PRIMARY_COLOR, qss

BTN_SIZE = 16
BTN_MARGIN = 2
TOP_MARGIN = 8
SCROLLBAR_SPACE = 8  # Kept free below the thumbnails so the scrollbar never covers them


class ScreenshotThumbnail(ScreenshotPreview):
    """Preview a pending screenshot with a button that removes it."""

    removed = pyqtSignal(str)

    def __init__(self, path: str, screenshot_tray: QWidget) -> None:
        super().__init__(path, 0, screenshot_tray)
        self.path = path
        self.setAccessibleName("View queued screenshot")
        self.setToolTip("View screenshot")

        self.remove_btn = QPushButton("×", self)
        self.remove_btn.setFixedSize(BTN_SIZE, BTN_SIZE)
        self.remove_btn.move(PREVIEW_WIDTH - BTN_SIZE - BTN_MARGIN, BTN_MARGIN)
        self.remove_btn.clicked.connect(lambda: self.removed.emit(self.path))
        self.remove_btn.setStyleSheet("""
            QPushButton {
                background-color: rgba(20, 20, 20, 153);
                color: rgba(255, 255, 255, 230);
                border: none;
                border-radius: 8px;
                font-size: 14px;
                font-weight: bold;
                padding-bottom: 3px;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 153);
                color: rgba(20, 20, 20, 230);
            }
        """)


class ScreenshotTray(QScrollArea):
    """Show pending screenshots in one scrolling row docked above the input field."""

    visibility_changed = pyqtSignal()
    screenshot_opened = pyqtSignal(list, int)  # Queued paths and the clicked position

    def __init__(
        self, screenshot_manager: ScreenshotManager, main_window: QWidget
    ) -> None:
        super().__init__(main_window)
        self.screenshot_manager = screenshot_manager
        self.scroll_range = 0

        content = QWidget()
        self.tray_layout = QHBoxLayout(content)
        self.tray_layout.setContentsMargins(0, 0, 0, 0)
        self.tray_layout.setSpacing(6)
        self.tray_layout.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        self.setWidget(content)
        self.setWidgetResizable(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Transparent: a translucent fill would stack on the window's tint. The side margins
        # line up with the input field; Qt ignores setContentsMargins on a styled scroll area.
        self.setStyleSheet(f"""
            QScrollArea {{ margin: {TOP_MARGIN}px 12px 0 12px; }}
            QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; }}
            QScrollBar:horizontal {{ background: transparent; height: 4px; border: none; }}
            QScrollBar::handle:horizontal {{ background: {qss(PRIMARY_COLOR, 102)}; border-radius: 2px; min-width: 20px; }}
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0px; }}
            QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}
        """)
        self.setFixedHeight(TOP_MARGIN + PREVIEW_HEIGHT + SCROLLBAR_SPACE)
        self.setVisible(False)

        scrollbar = self.horizontalScrollBar()
        assert scrollbar is not None
        self.scrollbar = scrollbar
        scrollbar.rangeChanged.connect(self._follow_newest)
        screenshot_manager.screenshot_added.connect(self._add_thumbnail)

    def wanted(self) -> bool:
        """Report whether there is anything to show.

        Returns:
            bool: True while any screenshot is queued.
        """
        return self.tray_layout.count() > 0

    def clear(self) -> None:
        """Remove all thumbnails and hide the tray."""
        while self.tray_layout.count():
            item = self.tray_layout.takeAt(0)
            widget = item.widget() if item else None
            if widget:
                widget.deleteLater()
        self.setVisible(False)
        self.visibility_changed.emit()

    def remove_latest(self) -> None:
        """Remove the most recently added pending screenshot, if there is one."""
        if self.screenshot_manager.pending_paths:
            self._on_thumbnail_removed(self.screenshot_manager.pending_paths[-1])

    def wheelEvent(self, event: QWheelEvent | None) -> None:
        """Scroll the row sideways with an ordinary vertical mouse wheel.

        Args:
            event (QWheelEvent): The wheel event.
        """
        assert event is not None
        delta = event.angleDelta()
        self.scrollbar.setValue(self.scrollbar.value() - (delta.y() or delta.x()))
        event.accept()

    def _add_thumbnail(self, path: str) -> None:
        """Add a thumbnail for a newly captured screenshot.

        Args:
            path (str): The file path of the screenshot to display.
        """
        thumb = ScreenshotThumbnail(path, self)
        thumb.removed.connect(self._on_thumbnail_removed)
        thumb.clicked.connect(lambda: self._open_screenshot(path))
        self.tray_layout.addWidget(thumb)
        self.setVisible(True)
        self.visibility_changed.emit()

    def _follow_newest(self, _minimum: int, maximum: int) -> None:
        """Scroll to the newest thumbnail when the row grows, but stay put when it shrinks.

        Args:
            maximum (int): The new end of the scroll range.
        """
        if maximum > self.scroll_range:
            self.scrollbar.setValue(maximum)
        self.scroll_range = maximum

    def _open_screenshot(self, path: str) -> None:
        """Ask for the queued screenshots to be shown enlarged.

        Args:
            path (str): The clicked screenshot.
        """
        paths = self.screenshot_manager.pending_paths.copy()
        self.screenshot_opened.emit(paths, paths.index(path))

    def _on_thumbnail_removed(self, path: str) -> None:
        """Handle removal of a single thumbnail and detach its path from pending screenshots.

        Args:
            path (str): The file path of the screenshot being removed.
        """
        self.screenshot_manager.remove_pending(path)

        for i in range(self.tray_layout.count()):
            item = self.tray_layout.itemAt(i)
            widget = item.widget() if item else None
            if isinstance(widget, ScreenshotThumbnail) and widget.path == path:
                self.tray_layout.removeWidget(widget)
                widget.deleteLater()
                break

        if self.tray_layout.count() == 0:
            self.setVisible(False)
            self.visibility_changed.emit()
