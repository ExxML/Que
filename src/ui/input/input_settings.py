from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import (
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPaintEvent,
    QPen,
)
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from core.claude_bridge import describe_cache
from core.hotkeys import DEFAULT_HOTKEYS, chord_text
from core.model_catalog import ModelOption
from ui.input.selection_dropdown import SelectionDropdown
from ui.theme import (
    CONTROL_ALPHA,
    DANGER_COLOR,
    PRIMARY_COLOR,
    SUCCESS_COLOR,
    TEXT_ALPHA,
    WARNING_COLOR,
    qcolor,
    qss,
)


class InputSettings(QWidget):
    """Display matching model and effort selectors below the message input."""

    model_changed = pyqtSignal(str)
    models_changed = pyqtSignal()
    effort_changed = pyqtSignal(str)
    reload_requested = pyqtSignal()
    directory_requested = pyqtSignal()
    directory_cleared = pyqtSignal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.models: dict[str, ModelOption] = {}
        self.model_dropdown = SelectionDropdown([("Loading models...", "")], "")
        self.model_dropdown.setEnabled(False)
        self.effort_dropdown = SelectionDropdown([("Default", "default")], "default")
        self.effort_dropdown.hide()
        self.model_dropdown.setAccessibleName("Model")
        self.effort_dropdown.setAccessibleName("Reasoning effort")
        self.record_button = _RecordButton()
        self.stop_button = _StopButton()
        self.stop_button.hide()  # Shown only while a reply is generating
        self.shield_icon = _ShieldIcon()
        self.cache_icon = _CacheIcon()
        self.cache_icon.hide()  # Shown only while Claude caches the background
        self.context_label = QLabel()
        self.context_label.setAccessibleName("Context used")
        self.context_label.hide()  # Shown once a reply reports its context size
        self.directory_widget = QWidget()
        self.directory_widget.hide()
        self.directory_button = QPushButton()
        self.directory_button.setAccessibleName("Claude directory")
        self.clear_directory_button = QPushButton("×")
        self.clear_directory_button.setAccessibleName("Use no directory")
        self.clear_directory_button.setToolTip(
            "Use no directory so Claude sees no project files"
        )
        self.set_hotkeys(DEFAULT_HOTKEYS)
        self._init_UI()

    def set_models(
        self, models: tuple[ModelOption, ...], model_id: str = "", effort: str = ""
    ) -> None:
        """Populate model choices after background discovery completes.

        Args:
            models (tuple[ModelOption, ...]): Compatible model choices.
            model_id (str): The model to select when applying saved defaults.
            effort (str): The effort to select when applying saved defaults.
        """
        self.models = {model.model_id: model for model in models}
        self.model_dropdown.setToolTip("")
        self.model_dropdown.setEnabled(True)
        self.model_dropdown.set_options(
            [(model.display_name, model.model_id) for model in models]
        )
        if model_id:
            self.model_dropdown.set_value(model_id)
        else:
            self._on_model_changed(self.model_dropdown.current_value)
        if effort:
            self.effort_dropdown.set_value(effort)
        self.models_changed.emit()

    def set_directory(self, directory: str) -> None:
        """Show the three innermost directories Claude works in.

        Args:
            directory (str): The full directory path, or an empty string for no directory.
        """
        parts = Path(directory).parts
        # Eliding only the drive saves nothing, so keep paths of up to three folders whole
        label = f"…\\{Path(*parts[-3:])}" if len(parts) > 4 else directory
        # Long folder names would otherwise push the model controls out of the row
        self.directory_button.setText(
            QFontMetrics(self.directory_button.font()).elidedText(
                label, Qt.TextElideMode.ElideLeft, 280
            )
            or "No directory"
        )
        self.directory_button.setToolTip(
            f"Claude can read files in {directory}. Click to change."
            if directory
            else "Claude has no project files. Click to choose a directory."
        )
        self.clear_directory_button.setVisible(bool(directory))

    def set_hotkeys(self, hotkeys: dict[str, tuple[int, int]]) -> None:
        """Name the user's own shortcut keys in tooltips.

        Args:
            hotkeys (dict[str, tuple[int, int]]): The modifier mask and virtual key per action.
        """
        self.hotkeys = hotkeys
        self.set_recording(self.record_button.isChecked())
        self.shield_icon.setToolTip(
            "Prompt injection protection is on: a separate request reads screenshots and "
            "transcripts first, so text planted on screen can't hijack the reply. "
            f"{chord_text(hotkeys['toggle_prompt_protection'])} toggles it."
        )
        self.stop_button.setToolTip(
            f"Stop generating ({chord_text(hotkeys['stop_generation'])})"
        )

    def set_recording(self, recording: bool) -> None:
        """Show whether audio is being recorded.

        Args:
            recording (bool): Whether recording is active.
        """
        self.record_button.setChecked(recording)
        action = (
            "Stop recording audio"
            if recording
            else "Record and transcribe your microphone and computer audio"
        )
        self.record_button.setToolTip(
            f"{action} ({chord_text(self.hotkeys['toggle_recording'])})"
        )
        self.record_button.update()

    def set_cache_status(self, state: str, tokens: int) -> None:
        """Show whether the background cache is up to date, hidden while caching is off.

        Args:
            state (str): off, filling, cached, expired or failed.
            tokens (int): The cached or estimated token count.
        """
        self.cache_icon.state = state
        description = describe_cache(state, tokens)
        self.cache_icon.setToolTip(description)
        self.cache_icon.setAccessibleDescription(description)
        self.cache_icon.setVisible(bool(description))
        self.cache_icon.update()

    def set_context_usage(self, tokens: int, window: int) -> None:
        """Show how full the model's context window is, hidden while either count is unknown.

        Args:
            tokens (int): The tokens in context after the last reply.
            window (int): The model's context window in tokens.
        """
        self.context_label.setVisible(tokens > 0 and window > 0)
        if window <= 0:
            return
        self.context_label.setText(f"{tokens / window:.0%}")
        description = f"{tokens:,} of {window:,} context tokens used"
        self.context_label.setToolTip(description)
        self.context_label.setAccessibleDescription(description)

    def show_loading(self) -> None:
        """Clear stale model and effort choices during provider discovery."""
        self.close_popups()
        self.models = {}
        self.model_dropdown.blockSignals(True)
        self.model_dropdown.set_options([("Loading models…", "")])
        self.model_dropdown.blockSignals(False)
        self.model_dropdown.setEnabled(False)
        self.effort_dropdown.hide()
        self.models_changed.emit()

    def show_model_error(self, error: str) -> None:
        """Offer a retry when discovery fails without inventing fallback models.

        Args:
            error (str): The discovery error to show in the tooltip.
        """
        self.model_dropdown.blockSignals(True)
        self.model_dropdown.set_options([("Retry models", "")])
        self.model_dropdown.blockSignals(False)
        self.effort_dropdown.hide()
        self.model_dropdown.setToolTip(error)
        self.model_dropdown.setEnabled(True)

    def close_popups(self) -> None:
        """Close both settings popups before sending or hiding the overlay."""
        self.model_dropdown.close_popup()
        self.effort_dropdown.close_popup()

    def reposition_popups(self, delta: int) -> None:
        """Keep either popup aligned when the input field grows.

        Args:
            delta (int): The vertical movement in pixels.
        """
        self.model_dropdown.reposition_popup(delta)
        self.effort_dropdown.reposition_popup(delta)

    def _init_UI(self) -> None:
        """Initialize the settings row with matching translucent dropdowns."""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.model_dropdown.value_changed.connect(self._on_model_changed)
        self.effort_dropdown.value_changed.connect(self.effort_changed)
        directory_layout = QHBoxLayout(self.directory_widget)
        directory_layout.setContentsMargins(
            6, 0, 0, 0
        )  # Line up with the text edit's left padding
        directory_layout.setSpacing(4)
        self.directory_widget.setStyleSheet(f"""
            QPushButton {{ color: {qss(PRIMARY_COLOR, CONTROL_ALPHA)}; background: transparent; border: none; padding: 0; }}
            QPushButton:hover {{ color: {qss(PRIMARY_COLOR, TEXT_ALPHA)}; }}
        """)
        for button in (self.directory_button, self.clear_directory_button):
            font = button.font()
            font.setPixelSize(12)
            button.setFont(font)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            directory_layout.addWidget(button)
        font = self.context_label.font()
        font.setPixelSize(12)
        self.context_label.setFont(font)
        self.context_label.setStyleSheet(
            f"color: {qss(PRIMARY_COLOR, CONTROL_ALPHA)}; background: transparent;"
        )
        self.directory_button.clicked.connect(self.directory_requested)
        self.clear_directory_button.clicked.connect(self.directory_cleared)
        layout.addWidget(self.directory_widget)
        layout.addWidget(self.record_button)
        layout.addStretch()
        layout.addWidget(self.context_label)
        layout.addWidget(self.cache_icon)
        layout.addWidget(self.shield_icon)
        layout.addWidget(self.model_dropdown)
        layout.addWidget(self.effort_dropdown)
        layout.addWidget(self.stop_button)

    def _on_model_changed(self, model_id: str) -> None:
        """Update the model and restrict effort choices to supported levels.

        Args:
            model_id (str): The selected Gemini model identifier.
        """
        if not model_id:
            self.model_dropdown.setEnabled(False)
            self.model_dropdown.set_options([("Loading models...", "")])
            self.reload_requested.emit()
            return
        self.model_changed.emit(model_id)
        self.effort_dropdown.set_options(
            [(level.title(), level) for level in self.models[model_id].effort_levels]
        )
        self.effort_dropdown.setToolTip(
            self.models[model_id].effort_warning
            or "Reasoning effort. Higher levels can take longer."
        )
        self.effort_dropdown.setVisible(
            self.models[model_id].effort_levels != ("default",)
        )


class _RecordButton(QPushButton):
    """Draw a microphone glyph that turns red while recording."""

    def __init__(self) -> None:
        super().__init__()
        self.setCheckable(True)
        self.setFixedSize(24, 24)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName("Record audio")
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def paintEvent(self, _event: QPaintEvent | None) -> None:
        """Paint the microphone in the idle, hover, or recording color."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.isChecked():
            color = qcolor(DANGER_COLOR)
        else:
            color = qcolor(
                PRIMARY_COLOR, TEXT_ALPHA if self.underMouse() else CONTROL_ALPHA
            )
        center = self.width() / 2
        pen = QPen(color, 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        if self.isChecked():
            painter.setBrush(color)
        painter.drawRoundedRect(QRectF(center - 3, 4, 6, 10), 3, 3)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        # Cradle arc under the capsule, then the stand
        painter.drawArc(QRectF(center - 5.5, 6.5, 11, 11), 200 * 16, 140 * 16)
        painter.drawLine(QPointF(center, 17.5), QPointF(center, 20))
        painter.drawLine(QPointF(center - 3, 20), QPointF(center + 3, 20))


class _ShieldIcon(QWidget):
    """Draw a shield shown while prompt injection protection is on."""

    def __init__(self) -> None:
        super().__init__()
        # As wide as the glyph, so the row's spacing alone separates it from its neighbours
        self.setFixedSize(14, 24)
        self.setAccessibleName("Prompt injection protection")

    def paintEvent(self, _event: QPaintEvent | None) -> None:
        """Paint the shield outline in the idle icon color."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(qcolor(PRIMARY_COLOR, CONTROL_ALPHA), 1.4)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        shield = QPainterPath(QPointF(7, 4.5))
        shield.lineTo(12.5, 6.5)
        shield.lineTo(12.5, 11)
        shield.cubicTo(12.5, 15.5, 10, 18, 7, 19.5)
        shield.cubicTo(4, 18, 1.5, 15.5, 1.5, 11)
        shield.lineTo(1.5, 6.5)
        shield.closeSubpath()
        painter.drawPath(shield)


class _CacheIcon(QWidget):
    """Draw a stack of disks coloured by whether the background cache is up to date."""

    def __init__(self) -> None:
        super().__init__()
        # As wide as the glyph, so the row's spacing alone separates it from its neighbours
        self.setFixedSize(12, 24)
        self.setAccessibleName("Background cache")
        self.state = "off"

    def paintEvent(self, _event: QPaintEvent | None) -> None:
        """Paint the disks green when cached, amber while filling or expired, and red on failure."""
        color = {"cached": SUCCESS_COLOR, "failed": DANGER_COLOR}.get(
            self.state, WARNING_COLOR
        )
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        disks = QPainterPath()
        disks.addEllipse(QRectF(1, 5, 10, 4))
        disks.moveTo(1, 7)
        disks.lineTo(1, 17)
        disks.arcTo(QRectF(1, 15, 10, 4), 180, 180)
        disks.lineTo(11, 7)
        disks.moveTo(1, 12)
        disks.arcTo(QRectF(1, 10, 10, 4), 180, 180)
        # Antialiasing adds up overlapping outlines within a pixel, brightening and widening the
        # joints, so fill the strokes merged into one outline; flat caps stop the lines where they end
        stroker = QPainterPathStroker()
        stroker.setWidth(1.4)
        stroker.setCapStyle(Qt.PenCapStyle.FlatCap)
        painter.fillPath(
            stroker.createStroke(disks).simplified(), qcolor(color, CONTROL_ALPHA)
        )


class _StopButton(QPushButton):
    """Draw a rounded square that stops the reply being generated."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(24, 24)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName("Stop generating")
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def paintEvent(self, _event: QPaintEvent | None) -> None:
        """Paint the stop square in the idle or hover color."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = qcolor(
            PRIMARY_COLOR, TEXT_ALPHA if self.underMouse() else CONTROL_ALPHA
        )
        painter.setPen(QPen(color, 1.4))
        painter.drawRoundedRect(QRectF(5, 5, 14, 14), 4, 4)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(QRectF(9, 9, 6, 6), 1.5, 1.5)
