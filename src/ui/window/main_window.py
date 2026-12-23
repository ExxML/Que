import ctypes
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QResizeEvent,
)
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.ai_receiver import AIReceiver
from core.ai_sender import AISender, InteractionRequest
from core.chat_history import ChatHistory, Conversation
from core.hotkeys import chord_text
from core.prompts import fill
from core.provider_catalog import ProviderCatalog, ProviderResult
from core.screenshot_manager import ScreenshotManager
from core.speaker import Speaker
from core.transcriber import MISSING_MODEL_MS, Transcriber
from core.window_policy import install_window_policy
from ui.chat.chat_area import ChatArea
from ui.chat.chat_bubble import ChatBubble
from ui.chat.speech_text import source_offset
from ui.directory_picker import choose_directory
from ui.input.input_field import InputField
from ui.theme import (
    BG_COLOR,
    CONTROL_ALPHA,
    DANGER_COLOR,
    LINE_ALPHA,
    PRIMARY_COLOR,
    WINDOW_ALPHA,
    qcolor,
    qss,
)
from ui.window.header_icon_button import HeaderIconButton
from ui.window.history_sidebar import HistorySidebar
from ui.window.screenshot_tray import ScreenshotTray
from ui.window.screenshot_viewer import ScreenshotViewer
from ui.window.settings_page import SettingsPage
from ui.window.status_banner import StatusBanner
from ui.window.transcript_panel import TranscriptPanel

SCREEN_EDGE_GAP = 2  # Pixels kept free at the screen edge to prevent setGeometry errors


class MainWindow(QWidget):
    """Render the main application window and its chat controls."""

    BG_COLOR = qcolor(BG_COLOR, WINDOW_ALPHA)
    quit_requested = pyqtSignal()
    mouse_routing_changed = pyqtSignal(bool)
    cache_status_changed = pyqtSignal(str, int)  # Background cache state, token count

    def __init__(
        self,
        ai_sender: AISender,
        screenshot_manager: ScreenshotManager,
        transcriber: Transcriber | None = None,
        speaker: Speaker | None = None,
    ) -> None:
        super().__init__()
        application = QApplication.instance()
        assert isinstance(application, QApplication)
        self.window_policy = install_window_policy(application)
        self.ai_sender = ai_sender
        self.screenshot_manager = screenshot_manager
        self.transcriber = transcriber or Transcriber(ai_sender.settings_store)
        self.speaker = speaker or Speaker(ai_sender.settings_store)
        self.chat_history = ChatHistory()
        # The open chat keeps one saved conversation per provider, mirroring AISender.contexts
        self.conversations: dict[str, Conversation | None] = {
            "gemini": None,
            "claude": None,
        }
        self.capture_hidden = False
        # Dashes the window border while clicks pass through
        self.click_through = ai_sender.settings_store.click_through()
        self.topmost_error = ""  # Last reported visibility-check failure
        # Last preset shortcut problem shown, cleared on the next press
        self.preset_hint = ""
        self._init_UI()
        self.worker = AIReceiver(ai_sender, self.chat_area)
        self.window_policy_warnings: set[str] = set()
        self.window_policy.warnings_changed.connect(  # type: ignore[call-arg]  # PyQt's stub omits the connection type.
            self._sync_window_policy_warnings, Qt.ConnectionType.QueuedConnection
        )
        # The Qt retry can update the banner before restoring native visibility.
        self.window_policy.before_restore.connect(self._sync_window_policy_warnings)
        self._sync_window_policy_warnings()
        self.worker.turn_started.connect(self._on_turn_started)
        self.worker.context_used.connect(self._on_context_used)
        self.worker.turn_committed.connect(self._on_turn_committed)
        self.worker.reply_interrupted.connect(self._on_reply_interrupted)
        stop_button = self.input_field.input_settings.stop_button
        stop_button.clicked.connect(self.worker.cancel)
        self.worker.generating_changed.connect(stop_button.setVisible)
        self.input_field.model_changed.connect(self.ai_sender.set_model)
        self.input_field.effort_changed.connect(self.ai_sender.set_effort_level)
        self.model_catalog = ProviderCatalog(self.ai_sender.claude_bridge)
        self.catalog_revision = 0
        self.model_catalog.completed.connect(self._on_models_loaded)
        self.model_catalog.failed.connect(self._on_models_failed)
        self.input_field.input_settings.reload_requested.connect(self._refresh_models)
        self.settings_page.saved.connect(self._on_settings_saved)
        self.settings_page.extraction_saved.connect(self.ai_sender.prewarm)
        self.settings_page.cache_background_saved.connect(
            lambda _enabled: self.ai_sender.prewarm()
        )
        self.settings_page.prompt_protection_saved.connect(self.set_prompt_protection)
        self.settings_page.blank_slate_saved.connect(self.set_blank_slate)
        # The bridge reports from its worker threads, so the signal queues to the Qt thread
        self.cache_status_changed.connect(
            self.input_field.input_settings.set_cache_status
        )
        self.cache_status_changed.connect(self.settings_page.set_cache_status)
        self.ai_sender.claude_bridge.on_cache = self.cache_status_changed.emit
        self.cache_status_changed.emit(*self.ai_sender.claude_bridge.cache_reported)
        self.settings_page.config_ai_saved.connect(self._on_config_ai_saved)
        self.settings_page.directory_saved.connect(self._set_claude_directory)
        self.settings_page.capture_hidden_saved.connect(self.set_capture_hidden)
        self.settings_page.click_through_saved.connect(self.set_click_through)
        self.settings_page.speech_autoscroll_saved.connect(
            self.chat_area.set_speech_autoscroll
        )
        self.settings_page.speech_highlight_saved.connect(
            self.chat_area.set_speech_highlight
        )
        settings_store = ai_sender.settings_store
        self.settings_page.hotkeys_saved.connect(self._show_hotkeys)
        self._show_hotkeys(settings_store.hotkeys())
        self.input_field.set_prompt_protection(settings_store.prompt_protection())
        self.input_field.set_blank_slate(settings_store.blank_slate())
        self.chat_area.set_speech_autoscroll(settings_store.speech_autoscroll())
        self.chat_area.set_speech_highlight(settings_store.speech_highlight())
        self.input_field.input_settings.directory_requested.connect(
            self._choose_claude_directory
        )
        self.input_field.input_settings.directory_cleared.connect(
            lambda: self._set_claude_directory("")
        )
        self.input_field.input_settings.record_button.clicked.connect(
            self.transcriber.toggle
        )
        self.transcriber.recording_changed.connect(
            self.input_field.input_settings.set_recording
        )
        self.chat_area.reply_changed.connect(self.speaker.update)
        self.chat_area.messages_cleared.connect(self.speaker.stop)
        self.speaker.reading_changed.connect(self.chat_area.set_reading_state)
        self.speaker.spoken.connect(self.transcriber.note_spoken)
        # A held speech output would freeze PortAudio's device list for recording and Settings
        self.transcriber.release_idle_output = self.speaker.release_idle_output
        self.voice_notice = ""
        self.voice_notice_timer = QTimer(self)
        self.voice_notice_timer.setSingleShot(True)
        self.voice_notice_timer.timeout.connect(self._clear_voice_notice)
        self.speaker.model_needed.connect(self._show_voice_notice)
        self.speaker.download_finished.connect(self._on_voice_download_finished)
        self.speaker.failed.connect(self._on_speech_failed)
        self._show_claude_directory()
        self._refresh_history()  # Builds the rows now so the first open only refills them
        self._refresh_models()
        if self.ai_sender.provider == "gemini" and not self.ai_sender.api_key:
            self.settings_page.open_settings()
            self.pages.setCurrentIndex(1)
            self.input_field.hide()
            self.settings_button.setText("Back to chat")

    def toggle_window_visibility(self) -> None:
        """Toggle the main window between visible and hidden states."""
        if self.isVisible():
            self.hide()
        else:
            self.show()
            self.raise_()  # Bring to front

    def hide(self) -> None:
        """Close settings popups and flush the backing store before hiding."""
        if hasattr(self, "input_field"):
            self.input_field.input_settings.close_popups()
            self.settings_page.model_combo.hidePopup()
            self.settings_page.effort_combo.hidePopup()
            for combos in self.settings_page.preset_rows:
                for combo in combos:
                    combo.hidePopup()
            self.settings_page.key_input.setEchoMode(
                self.settings_page.key_input.EchoMode.Password
            )
            self.settings_page.show_key.setChecked(False)
            if hasattr(self, "screenshot_viewer"):
                self.screenshot_viewer.close_viewer()
            self.repaint()
            QApplication.processEvents()
        super().hide()

    def set_capture_hidden(self, hidden: bool) -> None:
        """Exclude Que's windows from or include them in screen capture (Windows 10+).

        Args:
            hidden (bool): Whether screenshots, recordings, and screen sharing should omit Que.
        """
        self.window_policy.set_capture_hidden(hidden)
        # The policy keeps unverified windows hidden until the requested protection applies.
        self.capture_hidden = hidden
        self.update()

    def set_click_through(self, enabled: bool) -> None:
        """Let mouse input pass through the window to the windows behind it.

        Args:
            enabled (bool): Whether the window ignores mouse input.
        """
        self.click_through = enabled
        self.mouse_routing_changed.emit(not enabled)
        self.update()

    def set_prompt_protection(self, enabled: bool) -> None:
        """Show the saved protection state and prepare the next turn.

        Args:
            enabled (bool): Whether to protect the next captured message.
        """
        self.input_field.set_prompt_protection(enabled)
        self.ai_sender.prewarm()

    def set_blank_slate(self, enabled: bool) -> None:
        """Show the saved blank-slate state and prepare the next turn.

        Args:
            enabled (bool): Whether chats start without any instruction or context.
        """
        self.input_field.set_blank_slate(enabled)
        self.ai_sender.prewarm()

    def speak_latest(self) -> None:
        """Read the newest reply aloud from its start, waiting for its first words if needed."""
        reply = self.chat_area.latest_reply()
        if reply is not None:
            self.speaker.speak(reply, *self.chat_area.reply_text(reply))

    def speak_from(self, chat_bubble: ChatBubble, global_position: QPoint) -> None:
        """Read a reply aloud from the start of the shown line under a point.

        Args:
            chat_bubble (ChatBubble): The clicked reply.
            global_position (QPoint): The click in global coordinates.
        """
        line = chat_bubble.line_at(global_position)
        if line is None:
            return
        text, complete = self.chat_area.reply_text(chat_bubble)
        self.speaker.speak(chat_bubble, text, complete, source_offset(text, *line))

    def send_message(self, message: str, display: str = "") -> None:
        """Send a user message with any pending screenshot attachments.

        Args:
            message (str): The user's message text.
            display (str): Text shown and saved in the chat instead of the message, if any.
        """
        if not self.ai_sender.model:
            self.chat_area.show_stream_error(
                "Open Settings to connect your AI provider, or retry loading models."
            )
            return
        # Sent screenshots move into history storage so the chat can show them later
        pending = self.screenshot_manager.get_and_clear_pending()
        attachments = self.chat_history.keep_screenshots(pending)
        self.screenshot_tray.clear()
        if set(pending) & set(self.screenshot_viewer.paths):
            self.screenshot_viewer.close_viewer()  # The files it was showing have moved
        # The transcript stays pending until the turn commits, so failed turns resend it
        transcript, transcript_seq, utterances = self.transcriber.pending_capture()
        self.worker.handle_message(
            message,
            attachments or None,
            transcript,
            transcript_seq,
            display,
            utterances=utterances,
        )

    def send_prompt(self, label: str, prompt: str) -> None:
        """Send a shortcut prompt with any typed note, showing only its label in the chat.

        Args:
            label (str): The short label shown in the chat.
            prompt (str): The full prompt sent to the model.
        """
        note = self.input_field.input_field.toPlainText().strip()
        if note:
            prompt = fill(
                self.ai_sender.settings_store.prompts()["shortcut_note"],
                prompt=prompt,
                note=note,
            )
            label = f"{label}: {note}"
            # Without a model nothing is sent, so the typed note stays in the input
            if self.ai_sender.model:
                self.input_field.input_field.clear()
        self.send_message(prompt, label)

    def apply_preset(self, slot: int) -> None:
        """Switch this chat to a saved model preset, or explain why it cannot.

        Args:
            slot (int): The preset number, from 1 to 10.
        """
        self.status_banner.clear_warning(self.preset_hint)
        self.preset_hint = ""
        input_settings = self.input_field.input_settings
        provider = self.ai_sender.provider
        model, effort = self.ai_sender.settings_store.presets(provider)[slot - 1]
        shortcut = chord_text(self.ai_sender.settings_store.hotkeys()[f"preset_{slot}"])
        if not model:
            self.preset_hint = f"{shortcut} has no {provider.title()} preset. Set one in Settings → AI."
        elif not input_settings.models:
            self.preset_hint = (
                f"{shortcut} can't switch models until {provider.title()} models load."
            )
        elif (
            model not in input_settings.models
            or effort not in input_settings.models[model].effort_levels
        ):
            self.preset_hint = f"{shortcut}'s {provider.title()} preset is no longer available. Choose another in Settings → AI."
        else:
            # The selectors below the input update the sender, exactly as choosing there would
            input_settings.model_dropdown.set_value(model)
            input_settings.effort_dropdown.set_value(effort)
            return
        self.status_banner.show_warning(self.preset_hint, lasting=False)

    def toggle_history(self) -> None:
        """Open or close the conversation history sidebar."""
        if not self.history_sidebar.opened:
            self.input_field.input_settings.close_popups()
            self.screenshot_viewer.close_viewer()
            self._refresh_history()
            self._position_history_sidebar()
        self.history_sidebar.toggle()

    def show_settings(self) -> None:
        """Open provider settings in the same capture-excluded overlay."""
        self.history_sidebar.close_sidebar()
        self.screenshot_viewer.close_viewer()
        if self.pages.currentIndex() == 1:
            self._close_settings()
            return
        self.input_field.input_settings.close_popups()
        self.settings_page.open_settings()
        self.pages.setCurrentIndex(1)
        self.input_field.hide()
        self.screenshot_tray.hide()
        self.transcript_panel.hide()
        self.settings_button.setText("Back to chat")

    def show_chat(self) -> None:
        """Return to the chat and its input from settings, history or the screenshot viewer."""
        self.history_sidebar.close_sidebar()
        self.screenshot_viewer.close_viewer()
        if self.pages.currentIndex() == 1:
            self._close_settings()

    def shortcut_scroll(self, amount: int) -> None:
        """Scroll whichever page is open, the chat or the settings.

        Args:
            amount (int): The pixel amount to scroll (positive for down, negative for up).
        """
        if self.pages.currentIndex() == 1:
            self.settings_page.shortcut_scroll(amount)
        else:
            self.chat_area.shortcut_scroll(amount)

    def quit_app(self) -> None:
        """Request shutdown after the input hooks finish consumed physical presses."""
        self.quit_requested.emit()

    def finish_quit(self) -> None:
        """Quit the application, stopping any active worker and clearing chat."""
        # Stop any active worker
        if self.worker is not None:
            self.worker.stop()
        self.transcriber.stop()
        self.speaker.stop()

        self.chat_area.clear_chat_messages()
        self.ai_sender.reset_chat()
        self.screenshot_manager.clear_screenshots()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def resizeEvent(self, event: QResizeEvent | None) -> None:
        """Reposition the floating input overlays when the window is resized.

        Args:
            event (QResizeEvent): The resize event passed to the base widget.
        """
        super().resizeEvent(event)
        self._sync_status_banner()  # Wrapped warnings change height with the width
        self._position_history_sidebar()
        self._position_screenshot_viewer()

    # Override mousePressEvent to automatically set focus to input field
    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        """Set focus to the input field when the window is clicked.

        Args:
            event (QMouseEvent): The mouse press event.
        """
        if self.pages.currentIndex() == 0:
            self.input_field.input_field.setFocus()
        super().mousePressEvent(event)

    # Override paintEvent to draw app window
    def paintEvent(self, _event: QPaintEvent | None) -> None:
        """Paint the main window with rounded corners and a border."""
        painter = QPainter(self)
        self._paint_frame(painter)

    def _init_UI(self) -> None:
        """Initialize the main window UI layout and components."""
        # Config variables
        self.window_width = 550
        self.window_height = 600

        # Set window flags for main window behavior
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)

        # Translucent bg for rounded corners
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        # Prevent cursor from changing when hovering over the window
        self.setAttribute(Qt.WidgetAttribute.WA_SetCursor, False)
        self.unsetCursor()

        # Window setup (position main window at center-top on screen)
        self.primary_screen = QApplication.primaryScreen()
        assert self.primary_screen is not None
        screen_rect = self.primary_screen.availableGeometry()
        self.setGeometry(
            (screen_rect.width() - self.window_width) // 2,
            2,
            self.window_width,
            self.window_height,
        )

        # Create main layout
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Create chat area
        self.chat_area = ChatArea(self)

        # Create input field
        self.input_field = InputField(self)

        self.pages = QStackedWidget(self)
        # Keep page scrollbars inside the 1px window border instead of flush with the window edge
        self.pages.setContentsMargins(0, 0, 4, 0)
        self.pages.addWidget(self.chat_area)
        self.settings_page = SettingsPage(
            self.ai_sender.settings_store,
            self.ai_sender.claude_bridge,
            self.transcriber,
            self.chat_history,
            self,
            speaker=self.speaker,
        )
        self.pages.addWidget(self.settings_page)

        # Queued screenshots are docked above the input; the window grows by their height
        self.screenshot_tray = ScreenshotTray(self.screenshot_manager, self)
        # Height withheld to stay on screen, given back when a panel closes
        self.clipped_height = 0
        # Height last set by _grow_height; differs from height() once the user resizes
        self.fitted_height = self.height()
        self.screenshot_tray_height = 0  # Height currently added to the window

        # Transcript panel is docked above the input; the window grows by its height
        self.transcript_panel = TranscriptPanel(self.transcriber, self)
        self.transcript_panel_height = 0  # Height currently added to the window

        # Protection warnings are docked below the title bar; the window grows by their height
        self.status_banner = StatusBanner(self)
        self.status_banner_height = 0  # Height currently added to the window

        # Create and add title bar buttons
        header_button_style = f"""
            QPushButton {{
                border: none;
            }}
            QPushButton:hover {{
                background-color: {qss(PRIMARY_COLOR, 128)};
                border-radius: 0px;
                margin-top: 1px;
            }}
        """
        self.history_button = HeaderIconButton("menu", self)
        self.history_button.setFixedSize(36, 32)
        self.history_button.setAccessibleName("Conversation history")
        self.history_button.clicked.connect(self.toggle_history)
        self.history_button.setStyleSheet(
            header_button_style
            + "QPushButton:hover { border-top-left-radius: 7px; margin-left: 1px; }"
        )
        self.new_chat_button = HeaderIconButton("plus", self)
        self.new_chat_button.setFixedSize(36, 32)
        self.new_chat_button.setAccessibleName("New chat")
        self.new_chat_button.clicked.connect(self._new_chat)
        self.new_chat_button.setStyleSheet(header_button_style)
        header_layout = QHBoxLayout()
        header_layout.addWidget(self.history_button)
        header_layout.addWidget(self.new_chat_button)
        header_layout.addStretch(1)
        header_layout.addWidget(self.status_banner.badge)
        self.settings_button = QPushButton("Settings", self)
        self.settings_button.setAccessibleName("AI settings")
        self.settings_button.setStyleSheet(
            f"QPushButton {{ color: {qss(PRIMARY_COLOR, CONTROL_ALPHA)}; background: transparent; border: none; padding: 6px; }}"
        )
        self.settings_button.clicked.connect(self.show_settings)
        header_layout.addWidget(self.settings_button)
        self.min_btn = QPushButton("–", self)
        self.min_btn.setFixedSize(36, 32)
        self.min_btn.clicked.connect(self.hide)
        self.min_btn.setStyleSheet(f"""
            QPushButton {{
                color: {qss(PRIMARY_COLOR, CONTROL_ALPHA)};
                border: none;
                font-size: 24px;
                font-weight: bold;
                padding-bottom: 3px;
                text-align: center;
            }}
            QPushButton:hover {{
                background-color: {qss(PRIMARY_COLOR, 128)};
                color: rgba(0, 0, 0, 153);
                border-radius: 0px;
                margin-top: 1px;
            }}
        """)
        self.close_btn = QPushButton("×", self)
        self.close_btn.setFixedSize(36, 32)
        self.close_btn.clicked.connect(self.quit_app)
        self.close_btn.setStyleSheet(f"""
            QPushButton {{
            color: {qss(PRIMARY_COLOR, CONTROL_ALPHA)};
                border: none;
                font-size: 24px;
                font-weight: bold;
                padding-bottom: 3px;
                text-align: center;
            }}
            QPushButton:hover {{
                background-color: rgba(255, 77, 69, 128);
                color: rgba(0, 0, 0, 153);
                border-radius: 0px;
                border-top-right-radius: 7px;
                margin-top: 1px;
                margin-right: 1px;
            }}
        """)
        header_layout.addWidget(self.min_btn)
        header_layout.addWidget(self.close_btn)
        main_layout.addLayout(header_layout)
        main_layout.addWidget(self.status_banner)
        self.status_banner.size_changed.connect(self._sync_status_banner)

        # Add chat area
        main_layout.addWidget(self.pages, stretch=1)
        main_layout.addWidget(self.screenshot_tray)
        main_layout.addWidget(self.transcript_panel)

        # Add input field
        self.input_field.message_sent.connect(self.send_message)
        self.input_field.height_changed.connect(self._on_input_height_changed)
        main_layout.addWidget(self.input_field)

        self.screenshot_tray.visibility_changed.connect(self._sync_screenshot_tray)
        self.screenshot_tray.screenshot_opened.connect(self._open_screenshots)
        self.transcript_panel.size_changed.connect(self._sync_transcript_panel)

        # Create the history sidebar as a floating overlay over everything below the header
        self.history_sidebar = HistorySidebar(self, self._paint_frame)
        self.history_sidebar.conversation_selected.connect(self._open_conversation)
        self.history_sidebar.conversation_deleted.connect(self._delete_conversation)
        self.history_sidebar.closed.connect(self._on_history_closed)

        # Sent and queued screenshots open enlarged over everything below the header
        self.screenshot_viewer = ScreenshotViewer(self, self._paint_frame)
        self.chat_area.screenshot_opened.connect(self._open_screenshots)

        # Unset cursor for all child widgets to preserve system cursor
        self._unset_cursor_recursive(self)

        self.set_capture_hidden(self.ai_sender.settings_store.capture_hidden())
        self.show()

        # Setup timer to raise main window so it is always visible (certain Windows operations override the stay on top hint)
        self.visibility_timer = QTimer(self)
        self.visibility_timer.setInterval(1000)
        self.visibility_timer.timeout.connect(self._ensure_window_visible)
        self.visibility_timer.start()

    def _show_hotkeys(self, hotkeys: dict[str, tuple[int, int]]) -> None:
        """Name the user's own shortcut keys in the window's tooltips.

        Args:
            hotkeys (dict[str, tuple[int, int]]): The modifier mask and virtual key per action.
        """
        self.history_button.setToolTip(
            f"History ({chord_text(hotkeys['toggle_history'])})"
        )
        self.new_chat_button.setToolTip(f"New chat ({chord_text(hotkeys['new_chat'])})")
        self.input_field.set_hotkeys(hotkeys)

    def _show_voice_notice(self, message: str) -> None:
        """Briefly explain why a read request needs the voice model.

        Args:
            message (str): The voice model notice.
        """
        if message != self.voice_notice:
            self._clear_voice_notice()
        self.voice_notice = message
        self.status_banner.show_warning(message, lasting=False)
        self.voice_notice_timer.start(MISSING_MODEL_MS)

    def _clear_voice_notice(self) -> None:
        """Remove the current voice model notice and stop its timer."""
        self.voice_notice_timer.stop()
        self.status_banner.clear_warning(self.voice_notice)
        self.voice_notice = ""

    def _on_voice_download_finished(self, error: str) -> None:
        """Clear the speech notice once the voice is available.

        Args:
            error (str): The download error, or an empty string on success.
        """
        if not error:
            self._clear_voice_notice()

    def _on_speech_failed(self, message: str) -> None:
        """Show why speech stopped.

        Args:
            message (str): The failure.
        """
        self.status_banner.show_warning(message, lasting=False)

    def _on_models_loaded(self, revision: int, result: ProviderResult) -> None:
        """Install discovered models on the Qt thread.

        Args:
            revision (int): The catalog request identifier.
            result (ProviderResult): The provider's discovered models.
        """
        if (
            revision != self.catalog_revision
            or result.provider != self.ai_sender.provider
        ):
            return
        self._apply_models(
            result,
            use_defaults=not bool(self.ai_sender.model),
            conversation=self.conversations[result.provider],
        )

    def _on_models_failed(self, revision: int, error: str) -> None:
        """Display only the latest provider discovery error.

        Args:
            revision (int): The catalog request identifier.
            error (str): The discovery error.
        """
        if revision == self.catalog_revision:
            self.input_field.input_settings.show_model_error(error)

    def _refresh_models(self) -> None:
        """Reload only the active provider's available models."""
        self.input_field.input_settings.show_loading()
        self.catalog_revision = self.model_catalog.refresh(
            self.ai_sender.provider, self.ai_sender.api_key
        )

    def _apply_models(
        self,
        result: ProviderResult,
        use_defaults: bool = True,
        conversation: Conversation | None = None,
    ) -> None:
        """Synchronize the sender and selectors with valid saved defaults.

        Args:
            result (ProviderResult): The active provider's model catalog.
            use_defaults (bool): Whether to restore saved defaults instead of current chat overrides.
            conversation (Conversation, optional): The chat whose last model and effort replace the
                defaults while that model is still available.
        """
        self.ai_sender.set_models(result.models)
        model, effort = self.ai_sender.settings_store.defaults(result.provider)
        if conversation is not None and conversation.model in self.ai_sender.models:
            model, effort = conversation.model, conversation.effort
        if use_defaults and model in self.ai_sender.models:
            self.ai_sender.set_model(model)
        if (
            use_defaults
            and effort in self.ai_sender.models[self.ai_sender.model].effort_levels
        ):
            self.ai_sender.set_effort_level(effort)
        self.input_field.input_settings.set_models(
            result.models, self.ai_sender.model, self.ai_sender.effort_level
        )
        self.input_field.input_settings.model_dropdown.setToolTip(
            f"{result.provider.title()} · Model for this chat"
        )

    def _on_settings_saved(self, result: ProviderResult) -> None:
        """Apply automatic updates while keeping settings open and current turns intact.

        Args:
            result (ProviderResult): The verified provider configuration.
        """
        self.catalog_revision = -1
        self._apply_saved_connection(result.provider)
        self._apply_models(result)

    def _on_config_ai_saved(self, selected: set[str]) -> None:
        """Apply restored AI settings to the relevant provider only.

        Args:
            selected (set[str]): The AI connection and default settings restored from a backup.
        """
        provider_changed = "provider" in selected
        provider = (
            self.ai_sender.settings_store.provider()
            if provider_changed
            else self.ai_sender.provider
        )
        connection_changed = provider_changed or (
            provider == "gemini" and "gemini_key" in selected
        )
        if connection_changed and self._apply_saved_connection(provider):
            self._refresh_models()
        elif provider in selected and self.ai_sender.models:
            self._apply_models(
                ProviderResult(provider, tuple(self.ai_sender.models.values()), "")
            )
        if "gemini_key" in selected and provider == "claude":
            self.ai_sender.set_gemini_key(self.ai_sender.settings_store.gemini_key())

    def _apply_saved_connection(self, provider: str) -> bool:
        """Reconfigure the sender if the saved provider or credential has changed."""
        api_key = self.ai_sender.settings_store.gemini_key()
        if provider == self.ai_sender.provider and api_key == self.ai_sender.api_key:
            return False
        self.worker.stop()
        self.chat_area.finalize_assistant_stream()
        self.ai_sender.configure(provider, api_key)
        self._show_claude_directory()
        self._show_context_usage()
        return True

    def _choose_claude_directory(self) -> None:
        """Move Claude to another directory for subsequent turns of this session."""
        self.input_field.input_settings.close_popups()
        directory = choose_directory(
            self, str(self.ai_sender.claude_directory or Path.home())
        )
        if directory:
            self._set_claude_directory(directory)

    def _set_claude_directory(self, directory: str) -> None:
        """Use a directory for subsequent Claude turns.

        Args:
            directory (str): The directory Claude works in, or an empty string for no directory.
        """
        self.ai_sender.claude_directory = Path(directory) if directory else None
        self.ai_sender.prewarm()
        self._show_claude_directory()

    def _show_claude_directory(self) -> None:
        """Show Claude's directory below the input while Claude is the active provider."""
        directory = self.ai_sender.claude_directory
        input_settings = self.input_field.input_settings
        input_settings.set_directory(str(directory) if directory else "")
        input_settings.directory_widget.setVisible(self.ai_sender.provider == "claude")

    def _close_settings(self) -> None:
        """Return to the current chat while automatic validation continues."""
        self.pages.setCurrentIndex(0)
        self.settings_page.key_input.setEchoMode(
            self.settings_page.key_input.EchoMode.Password
        )
        self.settings_page.show_key.setChecked(False)
        self.ai_sender.prewarm()  # Edited background or sources change the next new chat's CLI
        self.input_field.show()
        self.settings_button.setText("Settings")
        self._sync_screenshot_tray()
        self._sync_transcript_panel()
        self.input_field.input_field.setFocus()

    def _new_chat(self) -> None:
        """Start a new chat in the default directory with the history sidebar closed."""
        self.history_sidebar.close_sidebar()
        self._set_claude_directory(self.ai_sender.settings_store.claude_directory())
        self._clear_all_chat()

    def _clear_all_chat(self) -> None:
        """Clear all chat data, screenshots, and screenshot tray thumbnails."""
        self.worker.stop()
        self.screenshot_viewer.close_viewer()
        self.chat_area.clear_chat_messages()
        self.ai_sender.reset_chat()
        self.screenshot_manager.clear_screenshots()
        self.screenshot_tray.clear()
        self.transcriber.clear()
        self.conversations = {"gemini": None, "claude": None}
        self._show_context_usage()
        self._refresh_history()
        if self.ai_sender.models:
            self._apply_models(
                ProviderResult(
                    self.ai_sender.provider, tuple(self.ai_sender.models.values()), ""
                )
            )

    def _grow_height(self, delta: int) -> None:
        """Change the window height for a docked panel, shrinking the chat at the screen's bottom edge.

        Args:
            delta (int): The panel's height change in pixels.
        """
        screen, layout = self.screen(), self.layout()
        assert screen is not None and layout is not None
        if self.height() != self.fitted_height:
            # The user chose a new height, so there is none to give back
            self.clipped_height = 0
        layout.activate()  # Bring the minimum height up to date with the shown panels
        wanted = self.height() + delta + self.clipped_height
        bottom = screen.geometry().bottom() - SCREEN_EDGE_GAP
        height = max(min(wanted, bottom - self.y()), self.minimumHeight())
        # A window too small to shrink enough moves up instead
        top = min(self.y(), max(screen.geometry().top(), bottom - height))
        self.setGeometry(self.x(), top, self.width(), height)
        self.clipped_height = max(0, wanted - height)
        self.fitted_height = self.height()

    def _sync_screenshot_tray(self) -> None:
        """Show queued screenshots on the chat page and grow the window by the tray's height."""
        tray = self.screenshot_tray
        height = tray.height() if tray.wanted() else 0
        delta = height - self.screenshot_tray_height
        self.screenshot_tray_height = height
        tray.setVisible(tray.wanted() and self.pages.currentIndex() == 0)
        if delta:
            self._grow_height(delta)

    def _sync_transcript_panel(self) -> None:
        """Show the transcript panel on the chat page and grow the window by its height.

        Like the input field, the panel extends the window downward instead of covering
        the chat, which only shrinks once the window reaches the screen edge.
        """
        panel = self.transcript_panel
        height = panel.height() if panel.wanted() else 0
        delta = height - self.transcript_panel_height
        self.transcript_panel_height = height
        panel.setVisible(panel.wanted() and self.pages.currentIndex() == 0)
        if delta:
            self._grow_height(delta)

    def _sync_status_banner(self) -> None:
        """Fit the status banner to its warnings and grow the window by its height change."""
        banner = self.status_banner
        height = banner.heightForWidth(self.width()) if banner.wanted() else 0
        delta = height - self.status_banner_height
        self.status_banner_height = height
        banner.setFixedHeight(height)
        banner.setVisible(height > 0)
        if delta:
            self._grow_height(delta)

    def _sync_window_policy_warnings(self) -> None:
        """Display current window protection warnings and remove resolved entries."""
        active = set(self.window_policy.active_warnings.values())
        for message in self.window_policy_warnings - active:
            self.status_banner.clear_warning(message)
        self.window_policy_warnings.intersection_update(active)
        # Keep new warnings out of the backing store while the overlay is suppressed.
        if (
            self.window_policy.is_suppressed(self)
            and self.window_policy.capture_override is not self
        ):
            return
        for message in sorted(active - self.window_policy_warnings):
            self.status_banner.show_warning(message, critical=True)
        self.window_policy_warnings = active
        self.update()

    def _paint_frame(self, painter: QPainter) -> None:
        """Paint the rounded window background and border in window coordinates.

        Args:
            painter (QPainter): The painter to draw with.
        """
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        radius = 8

        # Draw window with rounded corners
        painter.setBrush(self.BG_COLOR)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect, radius, radius)

        # Draw window border
        border_width = 1
        border_rect = rect.adjusted(
            border_width, border_width, -border_width, -border_width
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        # Red whenever this window could be captured: shown by consent, or its native hide failed
        border_color = (
            qcolor(PRIMARY_COLOR, LINE_ALPHA)
            if self.capture_hidden
            and not self.window_policy.needs_capture_recovery(self)
            else qcolor(DANGER_COLOR)
        )
        pen = QPen(border_color, border_width)
        if self.click_through:
            # Dashed means clicks pass through; the color still tells whether Que can be captured
            pen.setDashPattern([6, 6])
        painter.setPen(pen)
        painter.drawRoundedRect(border_rect, radius, radius)

    def _position_history_sidebar(self) -> None:
        """Place the sidebar below the header along the left window edge."""
        top = self.pages.y()
        self.history_sidebar.setGeometry(
            0, top, HistorySidebar.PANEL_WIDTH, self.height() - top
        )

    def _position_screenshot_viewer(self) -> None:
        """Place the screenshot viewer over everything below the header."""
        top = self.pages.y()
        self.screenshot_viewer.setGeometry(0, top, self.width(), self.height() - top)

    def _open_screenshots(self, paths: list[str], index: int) -> None:
        """Show sent or queued screenshots enlarged.

        Args:
            paths (list[str]): The screenshot files.
            index (int): The screenshot to show first.
        """
        self.history_sidebar.close_sidebar()
        self.input_field.input_settings.close_popups()
        self._position_screenshot_viewer()
        self.screenshot_viewer.open_screenshots(paths, index)

    def _refresh_history(self) -> None:
        """Rebuild the sidebar list and highlight the open conversation."""
        active = self.conversations[self.ai_sender.provider]
        self.history_sidebar.set_conversations(
            self.chat_history.conversations(),
            active.conversation_id if active is not None else "",
        )

    def _on_history_closed(self) -> None:
        """Return keyboard focus to the message input after closing the sidebar."""
        if self.pages.currentIndex() == 0:
            self.input_field.input_field.setFocus()

    def _on_turn_started(self, interaction_request: InteractionRequest) -> None:
        """Save a sent user message before its reply starts streaming.

        Args:
            interaction_request (InteractionRequest): The sent request snapshot.
        """
        provider = interaction_request.provider
        conversation = self.conversations[provider]
        shown = interaction_request.display or interaction_request.message
        if conversation is None:
            title = " ".join(shown.split())[:80]
            conversation = Conversation(provider, title or "Untitled chat")
            self.conversations[provider] = conversation
        user_message: dict[str, Any] = {
            "role": "user",
            "text": shown,
        }
        if interaction_request.transcript:
            user_message["transcript"] = interaction_request.transcript
        screenshots = self.chat_history.screenshot_names(
            interaction_request.attachments
        )
        if screenshots:
            user_message["screenshots"] = screenshots
        conversation.messages.append(user_message)
        conversation.model = interaction_request.model
        conversation.effort = interaction_request.effort_level
        self._save_conversation(conversation)

    def _on_context_used(self, provider: str, tokens: int, window: int) -> None:
        """Record and show the context size of a reply that is about to be saved.

        Args:
            provider (str): The provider that replied.
            tokens (int): The tokens in context after the reply.
            window (int): The model's context window, or 0 when unknown.
        """
        conversation = self.conversations[provider]
        assert conversation is not None
        conversation.context_tokens = tokens
        conversation.context_window = window
        self._show_context_usage()

    def _show_context_usage(self) -> None:
        """Show how full the open conversation's context is, hiding it for a new chat."""
        conversation = self.conversations[self.ai_sender.provider]
        self.input_field.input_settings.set_context_usage(
            *(
                (conversation.context_tokens, conversation.context_window)
                if conversation is not None
                else (0, 0)
            )
        )

    def _on_turn_committed(
        self,
        interaction_request: InteractionRequest,
        interaction_id: str,
        response: str,
    ) -> None:
        """Save a completed reply and update the provider's resume position.

        Args:
            interaction_request (InteractionRequest): The completed request snapshot.
            interaction_id (str): The accepted server interaction identifier.
            response (str): The full assistant response text.
        """
        provider = interaction_request.provider
        conversation = self.conversations[provider]
        assert conversation is not None
        self.transcriber.mark_sent(interaction_request.transcript_seq)
        conversation.messages.append({"role": "assistant", "text": response})
        conversation.interaction_id = interaction_id
        conversation.session_id = (
            interaction_request.session_id if provider == "claude" else ""
        )
        self._save_conversation(conversation)

    def _on_reply_interrupted(
        self, provider: str, response: str, stopped: bool
    ) -> None:
        """Save a partial reply to the conversation that received it.

        Args:
            provider (str): The provider that received the request.
            response (str): The assistant text that streamed before interruption.
            stopped (bool): Whether the user stopped the reply, so reopening shows it as stopped.
        """
        conversation = self.conversations[provider]
        assert conversation is not None
        message: dict[str, Any] = {"role": "assistant", "text": response}
        if stopped:
            message["stopped"] = True
        conversation.messages.append(message)
        self._save_conversation(conversation)

    def _save_conversation(self, conversation: Conversation) -> None:
        """Write the conversation to disk and update the open history sidebar.

        Args:
            conversation (Conversation): The conversation that changed.
        """
        conversation.updated = time.time()
        try:
            self.chat_history.save(conversation)
        except OSError as e:
            print(f"Error saving chat history: {e!s}")
        if self.history_sidebar.opened:
            self._refresh_history()

    def _open_conversation(self, conversation_id: str) -> None:
        """Show a saved conversation and resume its provider context, model and effort.

        Args:
            conversation_id (str): The saved conversation identifier.
        """
        self.history_sidebar.close_sidebar()
        self.screenshot_viewer.close_viewer()
        if self.pages.currentIndex() == 1:
            self._close_settings()
        conversation = self.chat_history.get(conversation_id)
        if conversation is None or conversation in self.conversations.values():
            return
        self.worker.stop()
        if conversation.provider != self.ai_sender.provider:
            # Switch only for this session; the saved default provider stays unchanged
            self.ai_sender.configure(
                conversation.provider, self.ai_sender.settings_store.gemini_key()
            )
            self._show_claude_directory()
            self._refresh_models()
        self.ai_sender.restore_chat(
            conversation.interaction_id, conversation.session_id
        )
        self.conversations = {"gemini": None, "claude": None}
        self.conversations[conversation.provider] = conversation
        if self.ai_sender.models:  # Otherwise applied once the provider's models load
            self._apply_models(
                ProviderResult(
                    conversation.provider, tuple(self.ai_sender.models.values()), ""
                ),
                conversation=conversation,
            )
        self._show_context_usage()
        self.chat_area.load_messages(
            [
                (
                    message["text"],
                    message["role"] == "user",
                    message.get("transcript", ""),
                    self.chat_history.screenshot_paths(message),
                    message.get("stopped", False),
                )
                for message in conversation.messages
            ]
        )

    def _delete_conversation(self, conversation_id: str) -> None:
        """Delete a saved conversation, starting a new chat if it is open.

        Args:
            conversation_id (str): The saved conversation identifier.
        """
        if any(
            conversation is not None and conversation.conversation_id == conversation_id
            for conversation in self.conversations.values()
        ):
            self._clear_all_chat()
        try:
            self.chat_history.delete(conversation_id)
        except OSError as e:
            print(f"Error saving chat history: {e!s}")
        self._refresh_history()

    # Set cursor as default texture regardless of where it is hovering on the main window
    def _unset_cursor_recursive(self, widget: QWidget) -> None:
        """Recursively unset cursor for a widget and all its children.

        Args:
            widget (QWidget): The widget to unset the cursor for.
        """
        widget.setAttribute(Qt.WidgetAttribute.WA_SetCursor, False)
        widget.unsetCursor()
        for child in widget.findChildren(QWidget):
            child.setAttribute(Qt.WidgetAttribute.WA_SetCursor, False)
            child.unsetCursor()

    def _on_input_height_changed(self, delta_height: int) -> None:
        """Resize the window downward when the input field height changes.

        Args:
            delta_height (int): The change in height of the input field in pixels.
        """
        self._grow_height(delta_height)

    def _ensure_window_visible(self) -> None:
        """Raise the main window if a window above it covers it."""
        if self.isVisible() and self._is_topmost_window() is False:
            self.raise_()

    def _is_topmost_window(self) -> bool | None:
        """Check that no window above the main window covers its corner positions.

        Returns:
            bool | None: True if the main window is topmost at all sampled points, False if a
                window above covers one, or None when the check failed (reported, never assumed).
        """
        try:
            rect = self.frameGeometry()
            assert self.primary_screen is not None
            scale = self.primary_screen.devicePixelRatio()
            ga_root = 2
            self_hwnd = int(self.winId())
            self_root = ctypes.windll.user32.GetAncestor(
                wintypes.HWND(self_hwnd), ga_root
            )
            # Compare z-order instead of identity: WindowFromPoint skips click-through windows
            # (Que itself and transparent overlays), so it returns the window beneath, which
            # must not count as covering this one
            gw_hwndprev = 3
            windows_above: set[int] = set()
            hwnd = self_root
            while hwnd := ctypes.windll.user32.GetWindow(hwnd, gw_hwndprev):
                windows_above.add(int(hwnd))
            padding = 15
            corners = [
                rect.topLeft() + QPoint(padding, padding),
                rect.topRight() + QPoint(-padding, padding),
                rect.bottomLeft() + QPoint(padding, -padding),
                rect.bottomRight() + QPoint(-padding, -padding),
            ]
            for corner in corners:
                pt = wintypes.POINT(int(corner.x() * scale), int(corner.y() * scale))
                hwnd_at_pt = ctypes.windll.user32.WindowFromPoint(pt)
                if hwnd_at_pt:
                    target_root = ctypes.windll.user32.GetAncestor(
                        wintypes.HWND(hwnd_at_pt), ga_root
                    )
                    if int(target_root) in windows_above:
                        return False
            if self.topmost_error:
                self.status_banner.clear_warning(self.topmost_error)
            self.topmost_error = ""
            return True
        except Exception as error:  # noqa: BLE001
            message = f"Could not verify Que's window visibility: {error}"
            if self.topmost_error != message:
                self.topmost_error = message
                self.status_banner.show_warning(message)
            return None
