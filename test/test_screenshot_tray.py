"""Tests that the screenshot tray drops queued screenshots from the next message."""

import unittest
from unittest.mock import MagicMock

from PyQt6.QtWidgets import QWidget
from qt_application import application

from core.screenshot_manager import ScreenshotManager
from ui.window.screenshot_tray import ScreenshotThumbnail, ScreenshotTray


class RemoveLatestTests(unittest.TestCase):
    """Remove the newest queued screenshot with the shortcut."""

    def setUp(self) -> None:
        """Build a tray over a screenshot manager holding two queued screenshots."""
        application()
        self.window = QWidget()
        self.addCleanup(self.window.close)
        self.manager = MagicMock()
        self.manager.pending_paths = []
        self.manager.remove_pending.side_effect = lambda path: (
            ScreenshotManager.remove_pending(self.manager, path)
        )
        self.tray = ScreenshotTray(self.manager, self.window)
        for path in ("first.png", "second.png"):
            self.manager.pending_paths.append(path)
            self.tray._add_thumbnail(path)

    def thumbnails(self) -> list[str]:
        """Return the paths of the thumbnails still in the tray.

        Returns:
            list[str]: The thumbnail paths, oldest first.
        """
        items = (
            self.tray.tray_layout.itemAt(i)
            for i in range(self.tray.tray_layout.count())
        )
        return [
            w.path
            for item in items
            if item and isinstance(w := item.widget(), ScreenshotThumbnail)
        ]

    def test_removes_only_the_newest_screenshot(self) -> None:
        """Drop the newest screenshot and its thumbnail, keeping the older one queued."""
        self.tray.remove_latest()
        self.assertEqual(self.manager.pending_paths, ["first.png"])
        self.assertEqual(self.thumbnails(), ["first.png"])
        self.assertFalse(self.tray.isHidden())

    def test_does_nothing_once_the_queue_is_empty(self) -> None:
        """Hide the tray after the last removal and ignore further presses."""
        self.tray.remove_latest()
        self.tray.remove_latest()
        self.assertEqual(self.manager.pending_paths, [])
        self.assertTrue(self.tray.isHidden())
        self.tray.remove_latest()
        self.assertEqual(self.manager.pending_paths, [])


if __name__ == "__main__":
    unittest.main()
