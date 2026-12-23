from PyQt6 import sip
from PyQt6.QtCore import (
    QMimeData,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    pyqtBoundSignal,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QFont,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPolygonF,
    QTextCursor,
)
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.hotkeys import DEFAULT_HOTKEYS, chord_text
from ui.input.input_settings import InputSettings
from ui.theme import (
    BG_COLOR,
    CONTROL_ALPHA,
    DISABLED_ALPHA,
    LINE_ALPHA,
    PRIMARY_COLOR,
    TEXT_ALPHA,
    WARNING_COLOR,
    qcolor,
    qss,
)

INPUT_CORNER_RADIUS = 8
INPUT_SPACING = 8


class InputField(QWidget):
    """Render the input bar and message field."""

    message_sent = pyqtSignal(str)
    answer_requested = pyqtSignal()
    model_changed = pyqtSignal(str)
    effort_changed = pyqtSignal(str)
    height_changed = pyqtSignal(int)

    def __init__(self, main_window: QWidget) -> None:
        super().__init__(main_window)
        self.hotkeys = DEFAULT_HOTKEYS
        self._init_UI()

    def set_hotkeys(self, hotkeys: dict[str, tuple[int, int]]) -> None:
        """Name the user's own shortcut keys in tooltips and descriptions.

        Args:
            hotkeys (dict[str, tuple[int, int]]): The modifier mask and virtual key per action.
        """
        self.hotkeys = hotkeys
        self.input_settings.set_hotkeys(hotkeys)
        self.set_prompt_protection(not self.input_settings.shield_icon.isHidden())
        self._update_send_button()

    def set_prompt_protection(self, enabled: bool) -> None:
        """Show the shield icon only while capture protection is on.

        Args:
            enabled (bool): Whether new turns use capture extraction.
        """
        self.input_settings.shield_icon.setVisible(enabled)
        state = "on" if enabled else "off"
        self.input_field.setAccessibleDescription(
            f"Prompt injection protection is {state}. "
            f"Press {chord_text(self.hotkeys['toggle_prompt_protection'])} to toggle it."
        )

    def set_blank_slate(self, enabled: bool) -> None:
        """Outline the input in amber while chats start without any instruction or context.

        Args:
            enabled (bool): Whether blank-slate chats are on.
        """
        color = qss(WARNING_COLOR) if enabled else qss(PRIMARY_COLOR, LINE_ALPHA)
        self.input_container.setStyleSheet(f"""
            QWidget#inputContainer {{
                background-color: transparent;
                border: 1px solid {color};
                border-radius: {INPUT_CORNER_RADIUS}px;
            }}
        """)

    def _init_UI(self) -> None:
        """Initialize the input field UI layout and resizable text field."""
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(12, 4, 12, 12)  # The chat fade adds space above
        root_layout.setSpacing(0)

        # Grey rounded container that holds both the text edit and the settings row
        self.input_container = QWidget()
        self.input_container.setObjectName("inputContainer")
        self.input_container.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.set_blank_slate(False)

        input_container_layout = QVBoxLayout(self.input_container)
        input_container_layout.setContentsMargins(
            INPUT_SPACING, INPUT_SPACING, INPUT_SPACING, INPUT_SPACING
        )
        input_container_layout.setSpacing(INPUT_SPACING)

        self.input_field = _AutoResizeTextEdit()
        self.input_field.setPlaceholderText("How can I help you?")
        self.input_field.height_changed.connect(
            lambda delta: _emit_later(self, self.height_changed, delta)
        )
        self.input_field.send_requested.connect(self._send_message)

        font = QFont("Microsoft JhengHei", 10)
        self.input_field.setFont(font)

        # Text edit is transparent; the container provides the visual frame
        self.input_field.setStyleSheet(f"""
            QTextEdit {{
                background-color: transparent;
                color: {qss(PRIMARY_COLOR, TEXT_ALPHA)};
                border: none;
                padding: 2px 6px 2px 6px;  /* top, right, bottom, left */
            }}
        """)
        scrollbar = self.input_field.verticalScrollBar()
        assert scrollbar is not None
        scrollbar.setStyleSheet("""
            QScrollBar:vertical {
                background-color: transparent;
                width: 4px;
                margin: 2px 0px 2px 0px;
                border: none;
            }
            QScrollBar::handle:vertical {
                background-color: rgba(255, 255, 255, 102);
                border-radius: 2px;
                min-height: 20px;
            }
            QScrollBar::handle:vertical:hover {
                background-color: rgba(255, 255, 255, 128);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
                border: none;
                background: transparent;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: transparent;
            }
        """)

        self.input_settings = InputSettings(self.input_container)
        self.input_settings.model_changed.connect(self.model_changed)
        self.input_settings.effort_changed.connect(self.effort_changed)
        self.height_changed.connect(self.input_settings.reposition_popups)

        self.send_button = _SendButton(self.input_container)
        self.send_button.clicked.connect(
            lambda: self._send_message(answer_if_empty=True)
        )
        self.input_field.textChanged.connect(self._update_send_button)
        self.input_settings.models_changed.connect(self._update_send_button)
        self._update_send_button()

        footer = QHBoxLayout()
        footer.setSpacing(INPUT_SPACING)
        footer.addWidget(self.input_settings, 1)
        footer.addWidget(self.send_button)
        input_container_layout.addWidget(self.input_field)
        input_container_layout.addLayout(footer)

        root_layout.addWidget(self.input_container)
        self.set_prompt_protection(True)

    def _update_send_button(self) -> None:
        """Show the action available for the current draft and model choices."""
        has_message = bool(self.input_field.toPlainText().strip())
        can_send = bool(self.input_settings.models)
        self.send_button.setAccessibleName("Send" if has_message else "Answer")
        self.send_button.setEnabled(not has_message or can_send)
        if has_message:
            tooltip = (
                "Send message (Enter)"
                if can_send
                else "Load a model to send your message"
            )
        else:
            tooltip = f"Answer from a screenshot ({chord_text(self.hotkeys['answer'])})"
        self.send_button.setToolTip(tooltip)

    def _send_message(self, *, answer_if_empty: bool = False) -> None:
        """Send the current message and clear the input field.

        Args:
            answer_if_empty (bool): Whether a blank draft runs the Answer shortcut.
        """
        message = self.input_field.toPlainText().strip()
        if message and self.input_settings.models:
            self.input_settings.close_popups()
            self.message_sent.emit(message)
            self.input_field.remember(message)
            self.input_field.clear()
            self.input_field.setFocus()
        elif not message and answer_if_empty:
            self.answer_requested.emit()

    def _set_enabled(self, enabled: bool) -> None:
        """Enable or disable the input field.

        Args:
            enabled (bool): Whether the input field should accept user input.
        """
        self.input_field.setEnabled(enabled)


class _SendButton(QPushButton):
    """Draw an upward arrow inside a rounded square."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("sendButton")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setFixedSize(24, 24)

    def paintEvent(self, _event: QPaintEvent | None) -> None:
        """Paint the outline and arrow in the current interaction colors."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        enabled = self.isEnabled()
        pressed = self.isDown()
        highlighted = enabled and self.underMouse() and not pressed
        painter.setPen(
            QPen(qcolor(PRIMARY_COLOR, LINE_ALPHA if enabled else DISABLED_ALPHA), 1)
        )
        painter.setBrush(
            qcolor(PRIMARY_COLOR if highlighted else BG_COLOR)
            if highlighted or pressed
            else Qt.BrushStyle.NoBrush
        )
        outline = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = (
            INPUT_CORNER_RADIUS - 0.5
        )  # Account for the outward half of the stroke.
        painter.drawRoundedRect(outline, radius, radius)

        glyph_color = (
            qcolor(BG_COLOR)
            if highlighted
            else qcolor(PRIMARY_COLOR, CONTROL_ALPHA if enabled else DISABLED_ALPHA)
        )
        pen = QPen(glyph_color, 1)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.translate(self.width() / 2, self.height() / 2)
        painter.drawLine(QPointF(0, 6), QPointF(0, -6))
        painter.drawPolyline(
            QPolygonF([QPointF(-4.5, -1.5), QPointF(0, -6), QPointF(4.5, -1.5)])
        )

    def mouseDoubleClickEvent(self, event: QMouseEvent | None) -> None:
        """Consume the second press so a double-click sends a single request.

        Args:
            event (QMouseEvent): The second press of a double-click.
        """
        if event is not None:
            event.accept()


class _AutoResizeTextEdit(QTextEdit):
    """Resize a text edit automatically to fit its content and recall sent prompts.

    Up on the first line and Down on the last line step through the prompts sent
    this session, like a shell. The unsent draft is kept and comes back after the
    newest prompt.
    """

    height_changed = pyqtSignal(int)
    send_requested = pyqtSignal()

    MAX_LINES = 10

    def __init__(self) -> None:
        super().__init__()
        self._prev_height: int = 0
        # Sent prompts, oldest first; kept in memory only so nothing is written to disk.
        self.history: list[str] = []
        self.history_index = 0  # len(history) means the draft is showing
        self.draft = ""
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        doc = self.document()
        assert doc is not None
        doc.contentsChanged.connect(self._adjust_height)
        QTimer.singleShot(0, self._adjust_height)

    def remember(self, prompt: str) -> None:
        """Add a sent prompt to the history and stop browsing it.

        Args:
            prompt (str): The prompt that was sent.
        """
        if not self.history or self.history[-1] != prompt:
            self.history.append(prompt)
        self.history_index = len(self.history)
        self.draft = ""

    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        """Send on Enter, insert a newline on Shift+Enter and browse history on Up and Down.

        Args:
            event (QKeyEvent): The key event being handled.
        """
        if event is None:
            return
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            self.send_requested.emit()
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self._browse_history(
            event
        ):
            event.accept()
            return
        super().keyPressEvent(event)

    def insertFromMimeData(self, source: QMimeData | None) -> None:
        """Override method to insert plain text only, stripping any rich text formatting from pasted content.

        Args:
            source (QMimeData): The mime data being pasted.
        """
        if source is not None and source.hasText():
            self.insertPlainText(source.text())

    def _browse_history(self, event: QKeyEvent) -> bool:
        """Load an older or newer prompt when Up or Down is pressed on the edge line.

        Args:
            event (QKeyEvent): The Up or Down key event.

        Returns:
            bool: Whether the key loaded a prompt instead of moving the cursor.
        """
        if event.modifiers() & (
            Qt.KeyboardModifier.ShiftModifier
            | Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
        ):
            return False
        up = event.key() == Qt.Key.Key_Up
        step = -1 if up else 1
        target = self.history_index + step
        if not 0 <= target <= len(self.history):
            return False
        cursor = self.textCursor()
        if cursor.movePosition(  # Moved means the cursor is not on the first or last visual line
            QTextCursor.MoveOperation.Up if up else QTextCursor.MoveOperation.Down
        ):
            return False
        if self.history_index == len(self.history):
            self.draft = self.toPlainText()
        self.history_index = target
        self.setPlainText(
            self.draft if target == len(self.history) else self.history[target]
        )
        self.moveCursor(QTextCursor.MoveOperation.End)
        return True

    def _adjust_height(self) -> None:
        """Adjust height based on document content, capped at MAX_LINES."""
        font_metrics = self.fontMetrics()
        line_height = font_metrics.lineSpacing()
        max_height = line_height * self.MAX_LINES

        doc = self.document()
        assert doc is not None
        doc_height = doc.size().height()
        margins = self.contentsMargins().top() + self.contentsMargins().bottom()
        desired_height = int(doc_height + margins)
        new_height = (
            max_height + margins if desired_height > max_height else desired_height
        )

        self.setFixedHeight(new_height)
        if self._prev_height != 0:
            delta = new_height - self._prev_height
            if delta != 0:
                _emit_later(self, self.height_changed, delta)
        self._prev_height = new_height


def _emit_later(widget: QWidget, signal: pyqtBoundSignal, value: int) -> None:
    """Emit a signal on the next event-loop pass unless its widget is deleted first.

    A queued lambda outlives the widget it captures, and emitting a deleted widget's
    signal crashes the process.

    Args:
        widget (QWidget): The widget that owns the signal.
        signal (pyqtBoundSignal): The signal to emit.
        value (int): The value to emit.
    """

    def emit() -> None:
        """Emit the signal if the widget still exists."""
        if not sip.isdeleted(widget):
            signal.emit(value)

    QTimer.singleShot(0, emit)
