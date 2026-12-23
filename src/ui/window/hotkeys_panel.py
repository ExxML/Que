from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import (
    QFocusEvent,
    QHideEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPolygonF,
)
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from core.hook_engine import CHORD_BITS, MOD_QUE, QUE_KEY, VK_ESCAPE
from core.hotkeys import (
    DEFAULT_HOTKEYS,
    HOTKEY_LABELS,
    HOTKEY_SECTIONS,
    chord_text,
    valid_chord,
)
from core.settings import SettingsStore
from ui.theme import (
    CONTROL_ALPHA,
    DISABLED_ALPHA,
    PRIMARY_COLOR,
    TEXT_ALPHA,
    qcolor,
    set_armed,
)


class HotkeyButton(QPushButton):
    """Show a shortcut's keys and, while checked, take the next key press as its new keys.

    `InputRouter` hands over every key while the button is checked, so Tab, Esc and Space
    can be chosen instead of moving focus or clicking.
    """

    keys_pressed = pyqtSignal(int, int)  # Modifier mask, virtual key

    def __init__(self) -> None:
        super().__init__()
        self.setCheckable(True)
        self.setMinimumWidth(170)

    def press_keys(self, vk: int, held: tuple[int, ...]) -> None:
        """Offer a pressed key as the new shortcut, or cancel when it is Esc alone.

        Args:
            vk (int): The virtual key.
            held (tuple[int, ...]): The held modifier keys; Caps Lock counts as held when it isn't.
        """
        if vk == VK_ESCAPE and QUE_KEY not in held:
            self.setChecked(False)
            return
        mask = MOD_QUE
        for modifier in held:
            mask |= CHORD_BITS.get(modifier, 0)
        self.keys_pressed.emit(mask, vk)

    def focusOutEvent(self, event: QFocusEvent | None) -> None:
        """Stop waiting for keys when typing moves elsewhere.

        Args:
            event (QFocusEvent): The focus event.
        """
        self.setChecked(False)
        super().focusOutEvent(event)


class HotkeysPanel(QWidget):
    """List every shortcut by area and let the user press new keys for it."""

    changed = pyqtSignal(object)  # Every action's saved keys
    recording_changed = pyqtSignal(bool)
    status_changed = pyqtSignal(str)

    def __init__(self, settings_store: SettingsStore) -> None:
        super().__init__()
        self.settings_store = settings_store
        self.buttons: dict[str, HotkeyButton] = {}
        self.resets: dict[str, QPushButton] = {}
        self.reset_all_armed = False
        # Shorter rows than the page's forms, so more shortcuts fit on screen
        self.setStyleSheet("QPushButton { padding: 3px 10px; }")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        header = QHBoxLayout()
        header.setSpacing(12)
        description = QLabel(
            "Click a shortcut, then press its new keys. Every shortcut starts with Caps Lock, "
            "which Que hides from other apps."
        )
        description.setWordWrap(True)
        self.reset_all_button = QPushButton()
        self.reset_all_button.clicked.connect(self._reset_all)
        header.addWidget(description, 1)
        header.addWidget(self.reset_all_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)
        for section, actions in HOTKEY_SECTIONS.items():
            heading = QLabel(section)
            font = heading.font()
            font.setBold(True)
            heading.setFont(font)
            layout.addSpacing(8)
            layout.addWidget(heading)
            for name, label in actions.items():
                layout.addLayout(self._row(name, label))
        self._set_reset_all_armed(False)
        self.show_hotkeys()

    def show_hotkeys(self) -> None:
        """Show the saved keys, offering a reset only where they differ from the default."""
        hotkeys = self.settings_store.hotkeys()
        for name, chord in hotkeys.items():
            button = self.buttons[name]
            if not button.isChecked():
                button.setText(chord_text(chord))
            button.setAccessibleDescription(chord_text(chord))
            self.resets[name].setEnabled(chord != DEFAULT_HOTKEYS[name])
        self.reset_all_button.setEnabled(hotkeys != DEFAULT_HOTKEYS)

    def hideEvent(self, event: QHideEvent | None) -> None:
        """Cancel a pending shortcut or reset when leaving the tab or hiding Que.

        Args:
            event (QHideEvent): The hide event.
        """
        self._set_reset_all_armed(False)
        for button in self.buttons.values():
            button.setChecked(False)
        super().hideEvent(event)

    def _row(self, name: str, label: str) -> QHBoxLayout:
        """Build one shortcut's label, keys and reset button.

        Args:
            name (str): The shortcut action name.
            label (str): What the shortcut does.

        Returns:
            QHBoxLayout: The row.
        """
        button = HotkeyButton()
        button.setAccessibleName(f"{label} shortcut")
        button.toggled.connect(
            lambda recording, name=name: self._on_recording(name, recording)
        )
        button.keys_pressed.connect(
            lambda mask, vk, name=name: self._on_keys_pressed(name, (mask, vk))
        )
        reset = _ResetButton()
        reset.setAccessibleName(f"Reset {label} shortcut")
        reset.setToolTip(f"Reset to {chord_text(DEFAULT_HOTKEYS[name])}")
        reset.clicked.connect(lambda _checked, name=name: self._reset(name))
        self.buttons[name] = button
        self.resets[name] = reset
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(QLabel(label), 1)
        row.addWidget(button)
        row.addWidget(reset)
        return row

    def _on_recording(self, name: str, recording: bool) -> None:
        """Prompt for new keys, or go back to showing the saved ones.

        Args:
            name (str): The shortcut action name.
            recording (bool): Whether the shortcut is waiting for keys.
        """
        self._set_reset_all_armed(False)
        button = self.buttons[name]
        set_armed(button, False)
        if recording:
            button.setText("Press keys…")
            self.status_changed.emit(
                f"Press the new keys for {HOTKEY_LABELS[name]}, or Esc to cancel."
            )
        else:
            self.show_hotkeys()
            self.status_changed.emit("Shortcut not changed.")
        self.recording_changed.emit(recording)

    def _on_keys_pressed(self, name: str, chord: tuple[int, int]) -> None:
        """Save pressed keys, or say why they can't be used and wait for others.

        Args:
            name (str): The shortcut action name.
            chord (tuple[int, int]): The pressed modifier mask and virtual key.
        """
        hotkeys = self.settings_store.hotkeys()
        button = self.buttons[name]
        if chord == hotkeys[name]:
            button.setChecked(False)
            return
        owner = self._owner(chord)
        if owner or not valid_chord(chord):
            reason = (
                f"{chord_text(chord)} is already used by {owner}."
                if owner
                else "Windows reserves those keys."
            )
            set_armed(button, True)
            self.status_changed.emit(
                f"{reason} Press different keys, or Esc to cancel."
            )
            return
        button.setChecked(False)
        self._save(
            {**hotkeys, name: chord},
            f"{HOTKEY_LABELS[name]} is now {chord_text(chord)}.",
        )

    def _reset(self, name: str) -> None:
        """Restore a shortcut's default keys unless another shortcut uses them now.

        Args:
            name (str): The shortcut action name.
        """
        self._set_reset_all_armed(False)
        chord = DEFAULT_HOTKEYS[name]
        if owner := self._owner(chord):
            self.status_changed.emit(
                f"{chord_text(chord)} is now used by {owner}. Change or reset that shortcut first."
            )
            return
        self._save(
            {**self.settings_store.hotkeys(), name: chord},
            f"{HOTKEY_LABELS[name]} is back to {chord_text(chord)}.",
        )

    def _reset_all(self) -> None:
        """Ask for confirmation on the first click and restore every default on the second."""
        if not self.reset_all_armed:
            self._set_reset_all_armed(True)
            return
        self._set_reset_all_armed(False)
        self._save(DEFAULT_HOTKEYS, "All shortcuts are back to their defaults.")

    def _save(self, hotkeys: dict[str, tuple[int, int]], message: str) -> None:
        """Save shortcuts and apply them at once.

        Args:
            hotkeys (dict[str, tuple[int, int]]): The modifier mask and virtual key per action.
            message (str): What to tell the user once saved.
        """
        try:
            self.settings_store.save_hotkeys(hotkeys)
        except OSError:
            self.status_changed.emit(
                "The shortcuts could not be saved. Check that Que's data folder is writable."
            )
            return
        self.show_hotkeys()
        self.changed.emit(self.settings_store.hotkeys())
        self.status_changed.emit(message)

    def _owner(self, chord: tuple[int, int]) -> str:
        """Name the shortcut that uses a key combination.

        Args:
            chord (tuple[int, int]): The modifier mask and virtual key.

        Returns:
            str: The shortcut's label, or an empty string when the keys are free.
        """
        return next(
            (
                HOTKEY_LABELS[name]
                for name, used in self.settings_store.hotkeys().items()
                if used == chord
            ),
            "",
        )

    def _set_reset_all_armed(self, armed: bool) -> None:
        """Show the Reset all button in its confirming or normal state.

        Args:
            armed (bool): Whether the next click resets every shortcut.
        """
        self.reset_all_armed = armed
        self.reset_all_button.setText("Click again to reset" if armed else "Reset all")
        set_armed(self.reset_all_button, armed)


class _ResetButton(QPushButton):
    """Draw a circular arrow pointing counterclockwise."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(24, 24)

    def paintEvent(self, _event: QPaintEvent | None) -> None:
        """Paint the arrow, dimmed while there is nothing to reset."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        highlighted = self.underMouse() or self.hasFocus()
        alpha = TEXT_ALPHA if highlighted else CONTROL_ALPHA
        color = qcolor(PRIMARY_COLOR, alpha if self.isEnabled() else DISABLED_ALPHA)
        pen = QPen(color, 1.4)
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        painter.setPen(pen)
        # Counterclockwise from the lower left, around the right side, to the arrowhead at the upper left
        painter.drawArc(QRectF(6, 6, 12, 12), 215 * 16, 280 * 16)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawPolygon(QPolygonF([QPointF(6, 5), QPointF(6, 11), QPointF(12, 11)]))
