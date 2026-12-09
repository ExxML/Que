"""Verify chat message layout and scrolling."""

import unittest
from collections.abc import Callable
from typing import cast

from PyQt6.QtCore import QAbstractAnimation, QPoint, QPointF, Qt
from PyQt6.QtGui import QTextCursor, QTextDocument, QWheelEvent
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QPushButton, QVBoxLayout, QWidget
from qt_application import application

from ui.chat.chat_area import ChatArea
from ui.chat.chat_bubble import ChatBubble

wait = cast(Callable[[int], None], QTest.qWait)


class ChatWrapTests(unittest.TestCase):
    """Check that message lines follow the chat width both wider and narrower."""

    def setUp(self) -> None:
        """Create the shared application."""
        self.app = application()

    def test_messages_rewrap_with_window_width(self) -> None:
        """Widen long messages and shorten their wrapped height as the window grows, and reverse it."""
        window = QWidget()
        layout = QVBoxLayout(window)
        layout.setContentsMargins(0, 0, 0, 0)
        chat = ChatArea(window)
        layout.addWidget(chat)
        chat.load_messages(
            [
                ("word " * 200, True, "", (), False),
                ("short", True, "", (), False),
                ("reply " * 300, False, "", (), False),
            ]
        )
        window.show()
        self.addCleanup(window.close)

        def labels(width: int) -> list[tuple[int, int]]:
            """Resize the window and report each message's width and height.

            Args:
                width (int): The window width.

            Returns:
                list[tuple[int, int]]: Each message label's width and height.
            """
            window.resize(width, 600)
            self.app.processEvents()
            return [
                (b.message_label.width(), b.message_label.height())
                for b in chat.chat_container.findChildren(ChatBubble)
            ]

        default = labels(550)
        # Replies keep their original width by default
        self.assertEqual(default[2][0], 515)
        wide = labels(900)
        narrow = labels(300)
        for index in (0, 2):
            self.assertGreater(wide[index][0], default[index][0])
            self.assertLess(wide[index][1], default[index][1])
            self.assertLess(narrow[index][0], default[index][0])
            self.assertGreater(narrow[index][1], default[index][1])
            self.assertLessEqual(narrow[index][0], chat.chat_container.width())
        self.assertEqual(wide[1], default[1])  # Short messages keep their natural size
        self.assertEqual(labels(550), default)

        # Each message is laid out at its real width only, never at a degenerate zero width
        for bubble in chat.chat_container.findChildren(ChatBubble):
            self.assertTrue(all(width > 0 for width in bubble.message_label.heights))

    def test_transcript_width_follows_the_message(self) -> None:
        """Update a message's attached transcript width when the chat is resized."""
        bubble = ChatBubble("Question", is_user=True, transcript="Transcript " * 40)
        self.addCleanup(bubble.close)
        transcript = bubble.transcript_label
        assert transcript is not None

        bubble.resize(600, 300)
        bubble.show()
        self.assertEqual(transcript.maximumWidth(), 450)

        bubble.resize(300, 300)
        self.assertEqual(transcript.maximumWidth(), 225)

    def test_expanded_transcript_shows_every_line(self) -> None:
        """Give a wrapped transcript the height of all its lines so none are clipped."""
        window = QWidget()
        layout = QVBoxLayout(window)
        layout.setContentsMargins(0, 0, 0, 0)
        chat = ChatArea(window)
        layout.addWidget(chat)
        line = "[You] Testing, testing, one, two, three."
        # A message wider than the transcript widens the column the transcript is measured in
        message = 'Tell me a long story, then say "done"'
        chat.load_messages(
            [(message, True, f"{line}\n{line}\n[You] Testing.", (), False)]
        )
        window.show()
        self.addCleanup(window.close)
        bubble = chat.chat_container.findChildren(ChatBubble)[0]
        transcript = bubble.transcript_label
        assert transcript is not None
        bubble.findChildren(QPushButton)[0].click()

        # 360 once clipped (the layout measured 3 lines but drew 5); at 260 every long line wraps
        for width in (360, 260):
            with self.subTest(width=width):
                window.resize(width, 500)
                self.app.processEvents()
                self.app.processEvents()  # The bubble refits its labels while resizing, which lays it out again
                self.assertGreaterEqual(
                    transcript.height(), transcript.heightForWidth(transcript.width())
                )

    def test_collapsing_transcript_shrinks_bubble_before_painting(self) -> None:
        """Lay out the chat as the transcript collapses so no frame paints a stretched message."""
        window = QWidget()
        layout = QVBoxLayout(window)
        layout.setContentsMargins(0, 0, 0, 0)
        chat = ChatArea(window)
        layout.addWidget(chat)
        chat.load_messages(
            [("Question", True, "[Them] Tell me more.\n" * 8, (), False)]
        )
        window.resize(500, 500)
        window.show()
        self.addCleanup(window.close)
        self.app.processEvents()
        bubble = chat.chat_container.findChildren(ChatBubble)[0]
        collapsed = (bubble.height(), bubble.message_label.height())
        toggle = bubble.findChildren(QPushButton)[0]
        toggle.click()
        self.app.processEvents()
        self.assertGreater(bubble.height(), collapsed[0])

        # Checked before any event runs: a paint may come before Qt's deferred relayout
        toggle.click()
        self.assertEqual((bubble.height(), bubble.message_label.height()), collapsed)

    def test_long_words_wrap_instead_of_widening_replies(self) -> None:
        """Break words wider than a narrow reply so no line, in a list or not, runs past the window."""
        window = QWidget()
        layout = QVBoxLayout(window)
        layout.setContentsMargins(0, 0, 0, 0)
        chat = ChatArea(window)
        layout.addWidget(chat)
        code = "`homePage.tapWorkoutsTab().tapFirstWorkout().assertTitle()`"
        chat.load_messages(
            [
                (f"Then {code} chains calls.", False, "", (), False),
                (
                    f"- **Structure:**\n  - Tests read like {code} so they stay short.",
                    False,
                    "",
                    (),
                    False,
                ),
                (
                    f"| Call | Use |\n|---|---|\n| {code} | Chains |",
                    False,
                    "",
                    (),
                    False,
                ),
                ("https://example.com/" + "segment" * 30, True, "", (), False),
            ]
        )
        window.resize(300, 600)
        window.show()
        self.addCleanup(window.close)
        self.app.processEvents()

        for bubble in chat.chat_container.findChildren(ChatBubble):
            with self.subTest(message=bubble.message):
                label = bubble.message_label
                # Replies outside the viewport have not painted at their new width yet.
                label.grab()
                document = label.findChild(QTextDocument)
                assert document is not None
                self.assertLessEqual(
                    document.size().width(), label.contentsRect().width()
                )

    def test_message_heights_are_measured_once_per_text(self) -> None:
        """Reuse a measured height until the text changes."""
        bubble = ChatBubble("")
        bubble.set_bot_message("reply " * 300)
        label = bubble.message_label
        height = label.heightForWidth(500)
        # A cached height is returned without laying the text out again
        label.heights[500] = -1
        self.assertEqual(label.heightForWidth(500), -1)
        bubble.set_bot_message("reply " * 300)
        self.assertEqual(label.heightForWidth(500), height)
        bubble.set_bot_message("reply " * 600)
        self.assertGreater(label.heightForWidth(500), height)


class ChatScrollTests(unittest.TestCase):
    """Check scrolling for sent messages and the start of streamed replies."""

    def setUp(self) -> None:
        """Show a chat viewport and lay out its contents."""
        application()
        self.window = QWidget()
        layout = QVBoxLayout(self.window)
        self.chat = ChatArea(self.window)
        layout.addWidget(self.chat)
        self.window.resize(440, 300)
        self.window.show()
        self.addCleanup(self.window.close)
        wait(20)

    def test_first_text_scrolls_once_and_keeps_manual_position(self) -> None:
        """Reveal the sent message, align the reply, and respect later manual scrolling."""
        self.chat.add_message("A long question " * 40, is_user=True)
        item = self.chat.chat_layout.itemAt(0)
        assert item is not None
        sent_bubble = item.widget()
        assert sent_bubble is not None
        viewport = self.chat.viewport()
        assert viewport is not None
        wait(20)
        sent_position = self.chat.scrollbar.value()
        self.assertGreater(sent_position, 0)
        self.assertEqual(
            sent_bubble.y() + sent_bubble.height() - sent_position,
            viewport.height() - self.chat.fade_effect.FADE_HEIGHT,
        )

        self.chat.set_stream_status("Reading a file")
        self.chat.append_to_stream("\n ")
        wait(100)
        self.assertEqual(self.chat.scrollbar.value(), sent_position)

        self.chat.append_to_stream("Hello")
        bubble = self.chat.streaming_bubble
        assert bubble is not None
        wait(20)
        start = self.chat.scrollbar.value()
        self.assertGreater(start, 0)
        self.assertEqual(bubble.y() - start, self.chat.fade_effect.FADE_HEIGHT)
        self.assertEqual(bubble.message, "\n Hello")

        range_changes = QSignalSpy(self.chat.scrollbar.rangeChanged)
        self.chat.append_to_stream(" more words" * 100)
        if self.chat.scrollbar.maximum() <= start:
            self.assertTrue(range_changes.wait(2000), "The streamed reply did not grow")
        self.assertGreater(self.chat.scrollbar.maximum(), start)
        self.assertEqual(self.chat.scrollbar.value(), start)
        manual_position = start // 2
        self.chat.scrollbar.setValue(manual_position)
        self.chat.append_to_stream(" End.")
        self.chat.finalize_assistant_stream()
        wait(80)
        self.assertEqual(self.chat.scrollbar.value(), manual_position)
        self.assertTrue(bubble.message.endswith(" End."))

        scrolls: list[int] = []
        self.chat.scrollbar.valueChanged.connect(scrolls.append)
        self.chat.add_message("Follow-up", is_user=True)
        self.chat.append_to_stream("Second reply")
        next_bubble = self.chat.streaming_bubble
        assert next_bubble is not None
        wait(20)
        self.assertEqual(
            next_bubble.y() - self.chat.scrollbar.value(),
            self.chat.fade_effect.FADE_HEIGHT,
        )
        self.assertEqual(len(scrolls), 1)

    def test_reply_finished_while_hidden_scrolls_when_shown(self) -> None:
        """Keep the scroll pending when a short reply finishes offscreen."""
        self.window.hide()
        self.chat.add_message("A long question " * 40, is_user=True)
        self.chat.append_to_stream("Hello")
        bubble = self.chat.streaming_bubble
        assert bubble is not None
        self.chat.finalize_assistant_stream()
        wait(20)
        self.assertEqual(self.chat.scrollbar.value(), 0)

        self.window.show()
        wait(20)
        self.assertEqual(
            bubble.y() - self.chat.scrollbar.value(), self.chat.fade_effect.FADE_HEIGHT
        )

    def test_live_reply_updates_during_wheel_and_shortcut_scroll(self) -> None:
        """Paint new text during both scroll animations without rebuilding the prefix."""
        self.chat.add_message("Question", is_user=True)
        self.chat.append_to_stream(
            "## Answer\n\n" + "Some **formatted** text.\n\n" * 40 + "Latest line"
        )
        wait(20)
        bubble = self.chat.streaming_bubble
        assert bubble is not None
        label = bubble.message_label
        document = label.findChild(QTextDocument)
        assert document is not None
        first_block = document.begin()
        start = self.chat.scrollbar.maximum() // 2
        self.chat.scrollbar.setValue(start)
        label.setSelection(0, len("Answer"))
        label.repaint()
        for name, target, chunk in (
            ("wheel", start + 80, " while wheeling"),
            ("shortcut", start, " and using shortcuts"),
        ):
            with self.subTest(scroll=name):
                self.chat.append_to_stream(chunk)
                if name == "wheel":
                    self.chat.wheelEvent(
                        QWheelEvent(
                            QPointF(),
                            QPointF(),
                            QPoint(),
                            QPoint(0, -120),
                            Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase,
                            False,
                        )
                    )
                else:
                    self.chat.shortcut_scroll(-80)
                self.chat._render_stream()
                self.assertEqual(
                    self.chat.scroll_animation.state(), QAbstractAnimation.State.Running
                )
                self.assertTrue(document.toPlainText().endswith(chunk))
                self.assertEqual(document.begin(), first_block)
                self.assertEqual(label.selectedText(), "Answer")
                wait(180)
                self.assertEqual(self.chat.scrollbar.value(), target)

    def test_streamed_document_matches_full_markdown(self) -> None:
        """Keep document contents and formatting identical as partial blocks change."""
        self.chat.start_assistant_stream()
        bubble = self.chat.streaming_bubble
        assert bubble is not None
        expected = ChatBubble("")
        self.addCleanup(expected.deleteLater)
        chunks = (
            "Opening line",
            "\n---",
            " still in the paragraph.",
            "\n\n## 🗂 Header\n\n```python\nx = 'a'",
            "\nprint(x)\n```\n\n",
            "| A | B |\n",
            "|---|---|\n| 1 | 2 |",
            "\n\n> Quoted\n\n- List\n  - Nested\n\nA long word " + "x" * 85,
        )
        for chunk in chunks:
            self.chat.append_to_stream(chunk)
            self.chat._render_stream()
            expected.status = bubble.status
            expected.set_bot_message(self.chat.streaming_text)
            expected.message_label.heightForWidth(bubble.message_label.width())
            document = bubble.message_label.findChild(QTextDocument)
            full = expected.message_label.findChild(QTextDocument)
            assert document is not None and full is not None
            self.assertEqual(document.toHtml(), full.toHtml())
            self.assertEqual(bubble.message_label.accessibleName(), full.toPlainText())
        self.chat.set_stream_status("Checking files…")
        expected.status = bubble.status
        expected.set_bot_message(self.chat.streaming_text)
        expected.message_label.heightForWidth(bubble.message_label.width())
        self.assertEqual(document.toHtml(), full.toHtml())
        self.assertEqual(bubble.message_label.accessibleName(), full.toPlainText())
        self.chat.finalize_assistant_stream()
        expected.status = ""
        expected.set_bot_message(bubble.message)
        expected.message_label.heightForWidth(bubble.message_label.width())
        bubble.message_label.heightForWidth(bubble.message_label.width())
        self.assertEqual(document.toHtml(), full.toHtml())
        self.assertEqual(bubble.message_label.accessibleName(), "")

    def test_streamed_empty_heading_matches_full_markdown(self) -> None:
        """Handle an empty heading at the end and between other blocks."""
        stream = ChatBubble("")
        full = ChatBubble("")
        self.addCleanup(stream.deleteLater)
        self.addCleanup(full.deleteLater)
        code_and_heading = "## Title\n\n```\n\n```\n\n## "
        for text in (
            "Intro\n\n## ",
            "Intro\n\n## \n\nMore text",
            "Intro\n\n## \n\nMore text, still streaming",
            "Intro\n\n## \n\nMore text, still streaming\n\nNext paragraph",
            code_and_heading,
            code_and_heading + "\n\n> Quoted",
            code_and_heading + "\n\n> Quoted\n\nNext paragraph",
        ):
            with self.subTest(text=text):
                stream.set_stream_message(text)
                full.set_bot_message(text)
                for bubble in (stream, full):
                    bubble.message_label.heightForWidth(400)
                document = stream.message_label.findChild(QTextDocument)
                expected = full.message_label.findChild(QTextDocument)
                assert document is not None and expected is not None
                self.assertEqual(document.toHtml(), expected.toHtml())

    def test_empty_streamed_heading_clears_stale_accessible_text(self) -> None:
        """Use the current Qt label text when a partial heading becomes empty."""
        self.chat.start_assistant_stream()
        self.chat.append_to_stream("##")
        bubble = self.chat.streaming_bubble
        assert bubble is not None
        label = bubble.message_label
        self.assertEqual(label.accessibleName(), "##")

        self.chat.append_to_stream(" ")
        self.chat._render_stream()

        document = QTextDocument()
        document.setHtml(label.property("text"))
        self.assertEqual(label.accessibleName() or document.toPlainText(), "")

        self.chat.append_to_stream("A heading")
        self.chat._render_stream()
        self.assertEqual(label.accessibleName(), "A heading")

    def test_selection_does_not_grow_into_streamed_text(self) -> None:
        """Keep selections in completed paragraphs and clear selections in the updated tail."""
        for start, length, expected in (
            (0, 5, "First"),
            (0, len("First paragraph."), "First paragraph."),
            (0, 28, ""),
            (20, 4, ""),
        ):
            with self.subTest(start=start, length=length):
                self.chat.start_assistant_stream()
                self.chat.append_to_stream("First paragraph.\n\nLive tail words.")
                bubble = self.chat.streaming_bubble
                assert bubble is not None
                label = bubble.message_label
                label.setSelection(start, length)

                self.chat.append_to_stream(" More words.")
                self.chat._render_stream()

                self.assertEqual(label.selectedText(), expected)
                self.chat.clear_chat_messages()

    def test_finishing_a_visible_reply_keeps_its_selection(self) -> None:
        """Restore the same selection and synchronize Qt's label when streaming ends."""
        for reply in ("🐈 A cat", "🐈 A cat\n\nA second paragraph"):
            with self.subTest(reply=reply):
                self.chat.start_assistant_stream()
                self.chat.append_to_stream(reply)
                bubble = self.chat.streaming_bubble
                assert bubble is not None
                label = bubble.message_label
                label.setSelection(0, 4)
                self.assertEqual(label.selectedText(), "🐈 A")

                self.chat.finalize_assistant_stream()
                label.heightForWidth(label.width())

                self.assertEqual(label.selectionStart(), 0)
                self.assertEqual(label.selectedText(), "🐈 A")
                self.assertEqual(label.property("text"), label.text())

    def test_finishing_an_already_displayed_reply_keeps_the_scroll_range(self) -> None:
        """Keep the bottom in view when completion leaves the reply the same size or shorter."""
        self.window.resize(483, 300)
        paragraph = "layout fairly thin cell string string thin changes medium layout changes it"
        for ending, final_chunk, status in (
            ("", "", ""),
            ("", " Done.", ""),
            ("\n\n```\nprint('Hello')\n", "```", ""),
            ("", "", "Checking files…"),
        ):
            with self.subTest(final_chunk=final_chunk, status=status):
                self.chat.add_message("Could you explain this?", is_user=True)
                self.chat.append_to_stream("## A test reply")
                wait(20)
                self.chat.append_to_stream(
                    f"\n\n{paragraph}" * 8 + "\n\nA final line." + ending
                )
                self.chat._render_stream()
                if status:
                    self.chat.set_stream_status(status)
                wait(20)
                bottom = self.chat.scrollbar.maximum()
                self.assertGreater(bottom, 0)
                self.chat.scrollbar.setValue(bottom)
                if final_chunk:
                    self.chat.append_to_stream(final_chunk)

                self.chat.finalize_assistant_stream()
                wait(20)

                self.assertLessEqual(self.chat.scrollbar.maximum(), bottom)
                self.assertEqual(
                    self.chat.scrollbar.value(), self.chat.scrollbar.maximum()
                )
                self.chat.clear_chat_messages()

    def test_finishing_with_new_lines_keeps_manual_scroll_position(self) -> None:
        """Allow the reply to grow on completion while the reader is scrolled up."""
        self.chat.add_message("Question", is_user=True)
        self.chat.append_to_stream("## Reply\n\n" + "Some text.\n" * 40)
        wait(20)
        bottom = self.chat.scrollbar.maximum()
        self.assertGreater(bottom, 0)
        position = bottom // 2
        self.chat.scrollbar.setValue(position)
        self.chat.append_to_stream("\n" + "More text.\n" * 20)

        self.chat.finalize_assistant_stream()
        wait(20)

        self.assertGreater(self.chat.scrollbar.maximum(), bottom)
        self.assertEqual(self.chat.scrollbar.value(), position)

    def test_reply_scroll_range_uses_visible_height_through_stop_and_resize(
        self,
    ) -> None:
        """Measure wrapping consistently during streaming, after Stop, and on resize."""
        self.window.resize(483, 300)
        self.chat.add_message("Could you explain this?", is_user=True)
        self.chat.append_to_stream("## A test reply")
        wait(20)
        paragraph = "layout fairly thin cell string string thin changes medium layout changes it"
        self.chat.append_to_stream(f"\n\n{paragraph}" * 8 + "\n\nA final line.")
        self.chat._render_stream()
        wait(20)
        bubble = self.chat.latest_reply()
        assert bubble is not None
        document = bubble.message_label.findChild(QTextDocument)
        assert document is not None
        original_range = self.chat.scrollbar.maximum()
        original_height = round(document.size().height())
        self.chat.scrollbar.setValue(original_range)

        self.chat.stop_assistant_stream()
        wait(20)

        stopped_range = self.chat.scrollbar.maximum()
        stopped_height = round(document.size().height())
        self.assertGreater(stopped_height, original_height)
        self.assertEqual(
            stopped_range - original_range, stopped_height - original_height
        )
        self.assertEqual(self.chat.scrollbar.value(), original_range)
        self.assertTrue(document.toPlainText().endswith("Stopped."))
        self.chat.scrollbar.setValue(stopped_range)

        for width in (482, 483):
            with self.subTest(width=width):
                self.window.resize(width, 300)
                wait(20)
                self.assertEqual(
                    self.chat.scrollbar.maximum() - stopped_range,
                    round(document.size().height()) - stopped_height,
                )

    def test_finishing_drops_a_selection_that_no_longer_matches(self) -> None:
        """Leave an altered or out-of-bounds selection unselected on finish."""
        for selection in ("Extra", "Extra text longer than the reply"):
            with self.subTest(selection=selection):
                self.chat.start_assistant_stream()
                self.chat.append_to_stream("Reply text")
                bubble = self.chat.streaming_bubble
                assert bubble is not None
                label = bubble.message_label
                document = label.findChild(QTextDocument)
                assert document is not None
                QTextCursor(document).insertText(f"{selection} ")
                label.setSelection(0, len(selection))
                self.assertEqual(label.selectedText(), selection)

                self.chat.finalize_assistant_stream()
                label.heightForWidth(label.width())

                self.assertEqual(document.toPlainText(), "Reply text")
                self.assertFalse(label.hasSelectedText())

    def test_sent_message_scrolls_when_shown_before_reply(self) -> None:
        """Reveal a new message below existing history when the chat is reopened."""
        self.chat.load_messages([("Previous reply " * 100, False, "", (), False)])
        wait(20)
        self.chat.scrollbar.setValue(0)
        self.window.hide()
        self.chat.add_message("Follow-up", is_user=True)
        wait(20)
        self.assertEqual(self.chat.scrollbar.value(), 0)

        item = self.chat.chat_layout.itemAt(1)
        assert item is not None
        sent_bubble = item.widget()
        assert sent_bubble is not None
        viewport = self.chat.viewport()
        assert viewport is not None
        self.window.show()
        wait(20)
        self.assertGreater(self.chat.scrollbar.value(), 0)
        self.assertEqual(
            sent_bubble.y() + sent_bubble.height() - self.chat.scrollbar.value(),
            viewport.height() - self.chat.fade_effect.FADE_HEIGHT,
        )

    def test_clear_cancels_queued_reply_scroll(self) -> None:
        """Drop the pending jump and its padding when the chat is cleared."""
        self.chat.add_message("First question", is_user=True)
        self.chat.append_to_stream("First reply")
        wait(20)
        self.assertGreater(self.chat.scrollbar.maximum(), 0)
        self.chat.add_message("Second question", is_user=True)
        self.chat.append_to_stream("Second reply")
        self.window.resize(500, 320)
        self.chat.clear_chat_messages()
        wait(20)
        self.assertEqual(self.chat.scrollbar.maximum(), 0)

    def test_resize_refits_scroll_space_for_rewrapped_messages(self) -> None:
        """Keep a short reply visible when earlier messages rewrap to fewer lines."""
        self.chat.add_message("A long question " * 40, is_user=True)
        self.chat.append_to_stream("Hello")
        bubble = self.chat.streaming_bubble
        assert bubble is not None
        wait(20)
        previous_top = bubble.y()
        self.window.resize(900, 300)
        wait(20)
        self.assertLess(bubble.y(), previous_top)
        self.assertEqual(
            bubble.y() - self.chat.scrollbar.value(), self.chat.fade_effect.FADE_HEIGHT
        )


if __name__ == "__main__":
    unittest.main()
