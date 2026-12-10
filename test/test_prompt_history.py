"""Check that Up and Down in the message field browse sent prompts like a shell."""

import unittest
from collections.abc import Callable
from typing import cast

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QTextCursor
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QWidget
from qt_application import application

from ui.input.input_field import InputField

# PyQt6's stubs type QTest's C++ namespace functions as instance methods.
key_click = cast(Callable[[QWidget, Qt.Key], None], QTest.keyClick)
modified_click = cast(
    Callable[[QWidget, Qt.Key, Qt.KeyboardModifier], None], QTest.keyClick
)


class PromptHistoryTests(unittest.TestCase):
    """Recall sent prompts on the edge lines and keep the unsent draft."""

    def setUp(self) -> None:
        """Build an input field with two sent prompts."""
        application()
        self.parent = QWidget()
        self.field = InputField(self.parent)
        self.edit = self.field.input_field
        self.edit.remember("first")
        self.edit.remember("second\nline")
        self.edit.remember("second\nline")  # Consecutive duplicates are skipped

    def tearDown(self) -> None:
        """Delete the widgets."""
        self.parent.deleteLater()

    def test_up_and_down_browse_history_and_restore_draft(self) -> None:
        """Walk back to the oldest prompt, then forward to the saved draft."""
        self.edit.setPlainText("draft")
        key_click(self.edit, Qt.Key.Key_Up)
        self.assertEqual(self.edit.toPlainText(), "second\nline")
        key_click(self.edit, Qt.Key.Key_Up)  # Off the first line: cursor moves
        self.assertEqual(self.edit.toPlainText(), "second\nline")
        key_click(self.edit, Qt.Key.Key_Up)
        self.assertEqual(self.edit.toPlainText(), "first")
        key_click(self.edit, Qt.Key.Key_Up)  # Nothing older
        self.assertEqual(self.edit.toPlainText(), "first")
        key_click(self.edit, Qt.Key.Key_Down)
        self.assertEqual(self.edit.toPlainText(), "second\nline")
        key_click(self.edit, Qt.Key.Key_Down)
        self.assertEqual(self.edit.toPlainText(), "draft")

    def test_up_off_the_first_line_moves_the_cursor(self) -> None:
        """Leave a multi-line draft alone while the cursor can still move up."""
        self.edit.setPlainText("a\nb")
        self.edit.moveCursor(QTextCursor.MoveOperation.End)
        key_click(self.edit, Qt.Key.Key_Up)
        self.assertEqual(self.edit.toPlainText(), "a\nb")
        self.assertEqual(self.edit.textCursor().blockNumber(), 0)

    def test_modified_arrows_and_missing_events_leave_the_draft(self) -> None:
        """Let Shift, Ctrl and Alt arrows edit as usual and ignore a missing event."""
        self.edit.setPlainText("draft")
        self.edit.keyPressEvent(None)
        for modifier in (
            Qt.KeyboardModifier.ShiftModifier,
            Qt.KeyboardModifier.ControlModifier,
            Qt.KeyboardModifier.AltModifier,
        ):
            modified_click(self.edit, Qt.Key.Key_Up, modifier)
            self.assertEqual(self.edit.toPlainText(), "draft")
        self.assertEqual(self.edit.history_index, 2)

    def test_recalled_prompts_are_copies(self) -> None:
        """Edit a recalled prompt without changing history; sending it adds a new entry."""
        key_click(self.edit, Qt.Key.Key_Up)
        key_click(self.edit, Qt.Key.Key_Up)
        key_click(self.edit, Qt.Key.Key_Up)
        self.edit.insertPlainText(" edited")
        self.assertEqual(self.edit.history, ["first", "second\nline"])
        self.edit.remember(self.edit.toPlainText())
        self.assertEqual(self.edit.history, ["first", "second\nline", "first edited"])
        self.assertEqual(self.edit.history_index, 3)


if __name__ == "__main__":
    unittest.main()
