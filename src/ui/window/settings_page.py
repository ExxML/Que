from collections import Counter
from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import QSignalBlocker, Qt, QTimer, pyqtBoundSignal, pyqtSignal
from PyQt6.QtGui import QFocusEvent, QHideEvent, QStandardItemModel, QWheelEvent
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from core.capture_evidence import ExtractionSettings
from core.chat_history import ChatHistory
from core.claude_bridge import ClaudeBridge, describe_cache
from core.document_text import extract_text
from core.hook_engine import PRESET_COUNT
from core.hotkeys import hotkey_texts
from core.model_catalog import ModelOption
from core.project_sources import plan_sources
from core.prompts import (
    ANSWER,
    CAPTURE_PROMPTS,
    FOLLOW_UP,
    PROMPTS,
    fill,
    missing_markers,
)
from core.provider_catalog import ProviderCatalog, ProviderResult
from core.resume_facts import ResumeFacts
from core.settings import (
    CONTEXT_DOCUMENTS,
    SPEECH_SPEED_MAX,
    SPEECH_SPEED_MIN,
    WHISPER_MODELS,
    SettingsStore,
    facts_directory,
)
from core.speaker import Speaker
from core.transcriber import Transcriber
from ui.chat.chat_area import SCROLLBAR_STYLE
from ui.directory_picker import choose_directory, choose_file
from ui.theme import (
    BG_COLOR,
    DANGER_COLOR,
    PRIMARY_COLOR,
    SUCCESS_COLOR,
    WARNING_COLOR,
    qss,
    set_armed,
)
from ui.window.config_panel import ConfigPanel
from ui.window.hotkeys_panel import HotkeysPanel

WHISPER_LABELS: dict[str, str] = {
    "parakeet-tdt-0.6b-v2": "Parakeet TDT 0.6B · English · 670 MB",
}
SPEECH_LABEL = "Kokoro 82M · English · 350 MB"


class SettingsPage(QWidget):
    """Configure provider connections and independent model defaults inside the overlay."""

    saved = pyqtSignal(object)
    extraction_saved = pyqtSignal()
    prompt_protection_saved = pyqtSignal(bool)
    cache_background_saved = pyqtSignal(bool)
    blank_slate_saved = pyqtSignal(bool)
    config_ai_saved = pyqtSignal(object)
    directory_saved = pyqtSignal(str)
    system_tray_saved = pyqtSignal(bool)
    capture_hidden_saved = pyqtSignal(bool)
    click_through_saved = pyqtSignal(bool)
    elevation_saved = pyqtSignal(bool)  # Applies at the next launch, so nothing listens
    hotkeys_saved = pyqtSignal(object)
    speech_autoscroll_saved = pyqtSignal(bool)
    speech_highlight_saved = pyqtSignal(bool)

    def __init__(
        self,
        settings_store: SettingsStore,
        claude_bridge: ClaudeBridge,
        transcriber: Transcriber,
        chat_history: ChatHistory,
        parent: QWidget,
        speaker: Speaker | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings_store = settings_store
        self.chat_history = chat_history
        self.screenshots_armed = False
        self.transcriber = transcriber
        self.speaker = speaker or Speaker(settings_store)
        transcriber.download_finished.connect(self._on_whisper_downloaded)
        self.catalog = ProviderCatalog(claude_bridge)
        self.capture_catalog = ProviderCatalog(claude_bridge)
        self.resume_facts = ResumeFacts(claude_bridge, facts_directory(settings_store))
        self.resume_facts.progress.connect(self._show_fact_sheets)
        self.catalog.completed.connect(self._on_loaded)
        self.catalog.failed.connect(self._on_failed)
        self.capture_catalog.completed.connect(self._on_capture_models_loaded)
        self.capture_catalog.failed.connect(self._on_capture_models_failed)
        self.capture_revision = -1
        self.fact_catalog = ProviderCatalog(claude_bridge)
        self.fact_catalog.completed.connect(self._on_fact_models_loaded)
        self.fact_catalog.failed.connect(self._on_fact_models_failed)
        self.fact_revision = -1
        self.fact_models: tuple[ModelOption, ...] = ()
        self.revision = 0
        self.provider = settings_store.provider()
        self.models: tuple[ModelOption, ...] = ()
        self.drafts: dict[str, tuple[str, str]] = {}
        self.loading = False
        self.restoring_config = False
        self.keep_voice_preference = False
        self.key_timer = QTimer(self)
        self.key_timer.setSingleShot(True)
        self.key_timer.setInterval(500)
        self.key_timer.timeout.connect(lambda: self._refresh(False))
        self.context_text_timer = QTimer(self)
        self.context_text_timer.setSingleShot(True)
        self.context_text_timer.setInterval(500)
        self.context_text_timer.timeout.connect(self._save_context_text)
        self.details_timer = QTimer(self)
        self.details_timer.setSingleShot(True)
        self.details_timer.setInterval(500)
        self.details_timer.timeout.connect(self._save_detail_names)
        self.prompts_timer = QTimer(self)
        self.prompts_timer.setSingleShot(True)
        self.prompts_timer.setInterval(500)
        self.prompts_timer.timeout.connect(self._save_prompts)
        self.prompt_edits: set[str] = (
            set()
        )  # Prompts typed in since they were last saved
        self.detail_rows: list[tuple[_ResumeDetailNameEdit, str]] = []
        self.detail_layout: list[tuple[str, bool, bool]] = []  # Path, is folder, exists
        self.armed_detail_remove: QPushButton | None = None
        self.fact_marks: dict[str, tuple[QCheckBox, QLabel]] = {}
        self.source_marks: dict[
            str, QCheckBox
        ] = {}  # Whether each linked folder sends its files
        self.source_column: list[
            QCheckBox
        ] = []  # Every row's source mark, hidden ones included
        self.audio_devices: dict[str, list[str]] = {}
        self.hotkey_texts: list[
            tuple[Callable[[str], None], str]
        ] = []  # Setters for text that names shortcut keys, with its {action} markers
        self._init_UI()
        self._show_resume_details()  # Built at startup so the first open need not wait for it

    def open_settings(self) -> None:
        """Load saved values when opening or reopening the settings page."""
        self._select_whisper(
            self.transcriber.downloading
            or (
                self.settings_store.whisper_model()
                if self.keep_voice_preference
                else ""
            )
            or self.transcriber.active_model()
            or WHISPER_MODELS[0]
        )
        self._refresh_voice_buttons()
        self._refresh_speech_volume()
        self._refresh_speech_speed()
        self.tray_checkbox.blockSignals(True)
        self.tray_checkbox.setChecked(self.settings_store.system_tray())
        self.tray_checkbox.blockSignals(False)
        self.instruction_input.blockSignals(True)
        self.instruction_input.setPlainText(self.settings_store.instruction())
        self.instruction_input.blockSignals(False)
        with QSignalBlocker(self.job_details_input):
            self.job_details_input.setPlainText(self.settings_store.job_details())
        self._show_job_details_count()
        self._show_documents()
        self._show_resume_details()
        self._show_fact_sheets()
        self._load_fact_settings()
        self._show_screenshots_size()
        self._show_prompts()
        with QSignalBlocker(self.prompt_protection_checkbox):
            self.prompt_protection_checkbox.setChecked(
                self.settings_store.prompt_protection()
            )
        with QSignalBlocker(self.cache_background_checkbox):
            self.cache_background_checkbox.setChecked(
                self.settings_store.cache_background()
            )
        with QSignalBlocker(self.blank_slate_checkbox):
            self.blank_slate_checkbox.setChecked(self.settings_store.blank_slate())
        self._on_settings_tab_changed(self.tab_bar.currentIndex())
        self._load_ai_settings()

    def set_cache_status(self, state: str, tokens: int) -> None:
        """Show how many tokens of background Claude caches, hidden while caching is off.

        Args:
            state (str): off, filling, cached, expired or failed.
            tokens (int): The cached or estimated token count.
        """
        text = describe_cache(state, tokens)
        self.cache_status.setText(text)
        self.cache_status.setVisible(bool(text))

    def shortcut_scroll(self, amount: int) -> None:
        """Scroll the open settings tab by a specified amount.

        Args:
            amount (int): The pixel amount to scroll (positive for down, negative for up).
        """
        tab = self.tab_pages.currentWidget()
        assert isinstance(tab, QScrollArea)
        scrollbar = tab.verticalScrollBar()
        assert scrollbar is not None
        scrollbar.setValue(scrollbar.value() + amount)

    def hideEvent(self, event: QHideEvent | None) -> None:
        """Cancel link removal and save pending edits when leaving settings or hiding Que.

        Args:
            event (QHideEvent | None): The hide event.
        """
        self._clear_resume_detail_removal()
        if self.context_text_timer.isActive():
            self._save_context_text()
        if self.details_timer.isActive():
            self._save_detail_names()
        if self.prompts_timer.isActive():
            self._save_prompts()
        super().hideEvent(event)

    def _init_UI(self) -> None:
        """Build accessible, tabbed forms that apply verified settings automatically."""
        # Styling the drop-down area replaces the native arrow, so supply one
        arrow_path = (
            Path(__file__).resolve().parents[2] / "assets" / "dropdown_arrow.svg"
        ).as_posix()
        self.setStyleSheet(f"""
            QLabel, QCheckBox {{ color: {qss(PRIMARY_COLOR, 235)}; background: transparent; }}
            QLineEdit, QPlainTextEdit, QComboBox, QPushButton {{
                color: {qss(PRIMARY_COLOR)}; background: transparent;
                border: 1px solid {qss(PRIMARY_COLOR, 140)}; border-radius: 6px;
                padding: 7px 10px; min-height: 20px;
            }}
            QPushButton:hover, QPushButton:checked {{ background: {qss(PRIMARY_COLOR, 40)}; }}
            QComboBox::drop-down {{ background: transparent; border: none; width: 24px; }}
            QComboBox::down-arrow {{ image: url({arrow_path}); width: 8px; height: 5px; }}
            QSlider {{ background: transparent; min-height: 24px; }}
            QSlider::groove:horizontal {{
                height: 4px; background: transparent;
                border: 1px solid {qss(PRIMARY_COLOR, 140)}; border-radius: 3px;
            }}
            QSlider::sub-page:horizontal {{ background: {qss(PRIMARY_COLOR, 140)}; border-radius: 2px; }}
            QSlider::handle:horizontal {{
                width: 12px; margin: -5px 0; border-radius: 7px;
                background: {qss(PRIMARY_COLOR, 235)}; border: 1px solid transparent;
            }}
            QSlider::handle:horizontal:hover, QSlider::handle:horizontal:focus {{
                background: {qss(PRIMARY_COLOR)}; border-color: {qss(BG_COLOR)};
            }}
            QPushButton:focus, QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{ border-color: {qss(PRIMARY_COLOR, 200)}; }}
            QPushButton:disabled, QComboBox:disabled {{ color: {qss(PRIMARY_COLOR, 80)}; }}
            QLineEdit[missing="true"], QPlainTextEdit[missing="true"] {{ color: {qss(DANGER_COLOR)}; border-color: {qss(DANGER_COLOR, 160)}; }}
            QPushButton[armed="true"] {{
                color: {qss(DANGER_COLOR)}; background: {qss(DANGER_COLOR, 40)}; border-color: {qss(DANGER_COLOR, 160)};
            }}
            QComboBox QAbstractItemView {{ background: {qss(BG_COLOR)}; color: {qss(PRIMARY_COLOR)};
                selection-background-color: {qss(PRIMARY_COLOR, 50)}; }}
            QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; }}
            QFrame#tab_row {{ background: transparent; border-bottom: 1px solid {qss(PRIMARY_COLOR, 40)}; }}
            QTabBar::tab {{
                color: {qss(PRIMARY_COLOR, 210)}; background: transparent; border: none;
                border-bottom: 2px solid transparent; padding: 6px 2px; margin-right: 14px;
            }}
            QTabBar::tab:hover {{ color: {qss(PRIMARY_COLOR, 220)}; }}
            QTabBar::tab:selected {{ color: {qss(PRIMARY_COLOR)}; border-bottom-color: {qss(PRIMARY_COLOR)}; }}
        """)
        # Only the tab contents scroll, so the title, tabs, and save status stay visible
        page_layout = QVBoxLayout(self)
        page_layout.setContentsMargins(0, 12, 0, 18)
        page_layout.setSpacing(8)
        title = QLabel("Settings")
        font = title.font()
        font.setPointSize(17)
        title.setFont(font)
        title.setContentsMargins(22, 0, 22, 0)
        page_layout.addWidget(title)
        tab_row = QFrame()
        tab_row.setObjectName("tab_row")
        tab_row_layout = QHBoxLayout(tab_row)
        tab_row_layout.setContentsMargins(22, 0, 22, 0)
        self.tab_bar = QTabBar()
        self.tab_bar.setDrawBase(False)
        self.tab_bar.setExpanding(False)
        self.tab_bar.setAccessibleName("Settings sections")
        tab_row_layout.addWidget(self.tab_bar)
        tab_row_layout.addStretch()
        page_layout.addWidget(tab_row)
        self.tab_pages = QStackedWidget()
        self.tab_bar.currentChanged.connect(self.tab_pages.setCurrentIndex)
        page_layout.addWidget(self.tab_pages, 1)
        layout = self._add_tab("AI")
        description = QLabel("Choose your AI provider and the defaults for new chats.")
        description.setWordWrap(True)
        layout.addWidget(description)
        provider_row = QHBoxLayout()
        self.gemini_button = QPushButton("Gemini")
        self.claude_button = QPushButton("Claude")
        self.provider_group = QButtonGroup(self)
        for button in (self.gemini_button, self.claude_button):
            button.setCheckable(True)
            self.provider_group.addButton(button)
            provider_row.addWidget(button)
        self.gemini_button.clicked.connect(lambda: self._select_provider("gemini"))
        self.claude_button.clicked.connect(lambda: self._select_provider("claude"))
        layout.addLayout(provider_row)
        self.connection_hint = QLabel()
        self.connection_hint.setWordWrap(True)
        layout.addWidget(self.connection_hint)
        self.key_panel = QWidget()
        key_layout = QVBoxLayout(self.key_panel)
        key_layout.setContentsMargins(0, 0, 0, 0)
        key_label = QLabel("Gemini API key")
        self.key_input = QLineEdit()
        self.key_input.setPlaceholderText("Paste your Gemini API key")
        self.key_input.setAccessibleName("Gemini API key")
        self.key_input.textChanged.connect(self._on_key_changed)
        key_label.setBuddy(self.key_input)
        key_layout.addWidget(key_label)
        key_row = QHBoxLayout()
        key_row.addWidget(self.key_input, 1)
        self.show_key = QPushButton("Show")
        self.show_key.setCheckable(True)
        self.show_key.toggled.connect(self._toggle_key)
        key_row.addWidget(self.show_key)
        key_layout.addLayout(key_row)
        key_layout.addWidget(
            QLabel("Saved encrypted for your Windows account. No .env needed.")
        )
        layout.addWidget(self.key_panel)
        self.directory_panel = QWidget()
        directory_layout = QVBoxLayout(self.directory_panel)
        directory_layout.setContentsMargins(0, 0, 0, 0)
        directory_label = QLabel("Default directory")
        self.directory_input = QLineEdit()
        self.directory_input.setReadOnly(True)
        self.directory_input.setPlaceholderText("No directory")
        self.directory_input.setAccessibleName("Default Claude directory")
        directory_label.setBuddy(self.directory_input)
        directory_layout.addWidget(directory_label)
        directory_row = QHBoxLayout()
        directory_row.addWidget(self.directory_input, 1)
        self.directory_button = QPushButton("Browse…")
        self.directory_button.clicked.connect(self._choose_directory)
        directory_row.addWidget(self.directory_button)
        self.no_directory_button = QPushButton("Use none")
        self.no_directory_button.setToolTip(
            "Start Claude with no directory so it sees no project files"
        )
        self.no_directory_button.clicked.connect(lambda: self._save_directory(""))
        directory_row.addWidget(self.no_directory_button)
        directory_layout.addLayout(directory_row)
        directory_hint = QLabel(
            "Claude starts here with read-only access to its files. With no directory, it sees no project files. Change it for this session below the chat input."
        )
        directory_hint.setWordWrap(True)
        directory_layout.addWidget(directory_hint)
        layout.addWidget(self.directory_panel)
        check_row = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh models")
        self.refresh_button.clicked.connect(lambda: self._refresh(False))
        self.test_button = QPushButton("Test key")
        self.test_button.setToolTip(
            "Send a tiny Gemini request to verify generation access. Uses API quota."
        )
        self.test_button.clicked.connect(lambda: self._refresh(True))
        check_row.addWidget(self.refresh_button)
        check_row.addWidget(self.test_button)
        check_row.addStretch()
        layout.addLayout(check_row)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setAccessibleName("Connection status")
        layout.addWidget(self.status)
        form = QFormLayout()
        self.model_combo = _SettingsComboBox()
        self.model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.model_combo.setMinimumContentsLength(20)
        self.effort_combo = _SettingsComboBox()
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.effort_combo.currentIndexChanged.connect(self._save)
        form.addRow("Default model", self.model_combo)
        form.addRow("Default effort", self.effort_combo)
        layout.addLayout(form)
        effort_hint = QLabel(
            "Higher effort can take longer. You can change model and effort below the chat input."
        )
        effort_hint.setWordWrap(True)
        layout.addWidget(effort_hint)
        context_hint = QLabel(
            "Each provider keeps its own conversation in this chat. New chat resets both."
        )
        context_hint.setWordWrap(True)
        layout.addWidget(context_hint)
        self.cache_background_checkbox = QCheckBox("Cache background across chats")
        self.cache_background_checkbox.setChecked(
            self.settings_store.cache_background()
        )
        self.cache_background_checkbox.toggled.connect(
            lambda enabled: self._save_toggle(
                self.settings_store.save_cache_background,
                self.cache_background_saved,
                "background caching",
                enabled,
            )
        )
        self._add_toggle(
            layout,
            self.cache_background_checkbox,
            "Claude only. {toggle_cache_background} toggles it. Your instruction, job details, documents, and resume details go in Claude's system prompt on every turn, so new chats reuse Anthropic's prompt cache and start replying sooner. Que also sends a tiny request to fill the cache when they change and about once an hour while you use Claude, which counts toward your plan's usage. Filling the cache takes about 3 seconds after Que starts or the instructions/context change.",
        )
        # The cached size, including Claude Code's own instructions; the disks beside the model picker show it too
        self.cache_status = QLabel()
        self.cache_status.setTextFormat(Qt.TextFormat.PlainText)
        self.cache_status.setWordWrap(True)
        self.cache_status.setAccessibleName("Background cache status")
        self.cache_status.hide()
        layout.addWidget(self.cache_status)
        self._init_capture_settings(layout)
        presets_label = QLabel("Presets")
        presets_description = QLabel(
            "Each preset's shortcut switches this chat to a model and effort, such as a fast model for short answers and a high effort for detailed ones. New chat returns to the defaults above."
        )
        presets_description.setWordWrap(True)
        presets_form = QFormLayout()
        self.preset_rows: list[tuple[QComboBox, QComboBox]] = []
        for slot in range(1, PRESET_COUNT + 1):
            shortcut = f"{{preset_{slot}}}"
            preset_label = QLabel()
            self._name_hotkeys(preset_label.setText, shortcut)
            preset_model = _SettingsComboBox()
            preset_model.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            preset_model.setMinimumContentsLength(14)
            self._name_hotkeys(
                preset_model.setAccessibleName, f"{shortcut} preset model"
            )
            preset_effort = _SettingsComboBox()
            self._name_hotkeys(
                preset_effort.setAccessibleName, f"{shortcut} preset effort"
            )
            row = len(self.preset_rows)
            preset_model.currentIndexChanged.connect(
                lambda _index, row=row: self._on_preset_model_changed(row)
            )
            preset_effort.currentIndexChanged.connect(self._save_presets)
            preset_row = QHBoxLayout()
            preset_row.addWidget(preset_model, 3)
            preset_row.addWidget(preset_effort, 2)
            presets_form.addRow(preset_label, preset_row)
            self.preset_rows.append((preset_model, preset_effort))
        presets_group = QVBoxLayout()
        presets_group.setSpacing(4)
        presets_group.addWidget(presets_label)
        presets_group.addWidget(presets_description)
        presets_group.addLayout(presets_form)
        layout.addLayout(presets_group)
        layout.addStretch(1)
        documents_layout = self._add_tab("Context")
        instruction_label = QLabel("Instruction")
        self.instruction_input = QPlainTextEdit()
        self.instruction_input.setPlaceholderText(
            "e.g., This is a practice online technical assessment for a job. Answer the questions concisely."
        )
        self.instruction_input.setAccessibleName("Instruction")
        self.instruction_input.setTabChangesFocus(True)
        self.instruction_input.setFixedHeight(96)
        instruction_scrollbar = self.instruction_input.verticalScrollBar()
        assert instruction_scrollbar is not None
        instruction_scrollbar.setStyleSheet(SCROLLBAR_STYLE)
        self.instruction_input.textChanged.connect(self.context_text_timer.start)
        instruction_label.setBuddy(self.instruction_input)
        instruction_hint = QLabel(
            "Sent once at the start of each new chat to tell the AI what the conversation is for, so changes apply to your next new chat."
        )
        instruction_hint.setWordWrap(True)
        self.instruction_input.setAccessibleDescription(instruction_hint.text())
        instruction_group = QVBoxLayout()
        instruction_group.setSpacing(4)
        instruction_group.addWidget(instruction_label)
        instruction_group.addWidget(self.instruction_input)
        instruction_group.addWidget(instruction_hint)
        documents_layout.addLayout(instruction_group)
        job_details_label = QLabel("Job and interview details")
        self.job_details_input = QPlainTextEdit()
        self.job_details_input.setPlaceholderText(
            "Paste the job description, plus anything else that helps, such as the company, team, interviewers, and interview format."
        )
        self.job_details_input.setAccessibleName("Job and interview details")
        self.job_details_input.setTabChangesFocus(True)
        self.job_details_input.setFixedHeight(160)
        job_details_scrollbar = self.job_details_input.verticalScrollBar()
        assert job_details_scrollbar is not None
        job_details_scrollbar.setStyleSheet(SCROLLBAR_STYLE)
        self.job_details_input.textChanged.connect(self.context_text_timer.start)
        self.job_details_input.textChanged.connect(self._show_job_details_count)
        job_details_label.setBuddy(self.job_details_input)
        self.job_details_count = QLabel()
        self.job_details_count.hide()
        job_details_hint = QLabel(
            "Sent once at the start of each new chat so answers fit the role, so changes apply to your next new chat."
        )
        job_details_hint.setWordWrap(True)
        self.job_details_input.setAccessibleDescription(job_details_hint.text())
        job_details_group = QVBoxLayout()
        job_details_group.setSpacing(4)
        job_details_group.addWidget(job_details_label)
        job_details_group.addWidget(self.job_details_input)
        job_details_group.addWidget(self.job_details_count)
        job_details_group.addWidget(job_details_hint)
        documents_layout.addLayout(job_details_group)
        documents_description = QLabel(
            "Add your resume, cover letter, and interview script so answers fit your experience, like during an interview."
        )
        documents_description.setWordWrap(True)
        documents_layout.addWidget(documents_description)
        self.document_names: dict[str, QLineEdit] = {}
        self.document_remove_buttons: dict[str, QPushButton] = {}
        for kind, label in CONTEXT_DOCUMENTS.items():
            document_label = QLabel(label)
            document_name = QLineEdit()
            document_name.setReadOnly(True)
            document_name.setPlaceholderText("No file")
            document_name.setAccessibleName(label)
            document_label.setBuddy(document_name)
            upload_button = QPushButton("Upload…")
            upload_button.setAccessibleName(f"Upload {label.lower()}")
            upload_button.clicked.connect(
                lambda _checked, kind=kind: self._upload_document(kind)
            )
            remove_button = QPushButton("Remove")
            remove_button.setAccessibleName(f"Remove {label.lower()}")
            remove_button.clicked.connect(
                lambda _checked, kind=kind: self._save_document(kind, "", "")
            )
            document_row = QHBoxLayout()
            document_row.addWidget(document_name, 1)
            document_row.addWidget(upload_button)
            document_row.addWidget(remove_button)
            document_group = QVBoxLayout()
            document_group.setSpacing(4)
            document_group.addWidget(document_label)
            document_group.addLayout(document_row)
            documents_layout.addLayout(document_group)
            self.document_names[kind] = document_name
            self.document_remove_buttons[kind] = remove_button
        documents_hint = QLabel(
            "PDF, Word (.docx), or text files. Que saves only their text on this computer and sends it once at the start of each new chat, so changes apply to your next new chat."
        )
        documents_hint.setWordWrap(True)
        documents_layout.addWidget(documents_hint)
        details_label = QLabel("Resume details")
        details_description = QLabel(
            "Link resume items to notes or project folders so the AI can explain them in depth. For the link name, use the full bullet or a key phrase, your role and employer, or the project or activity name. Include relevant technologies you used so the AI can easily look it up."
        )
        details_description.setWordWrap(True)
        # Rows sit in a plain widget so rebuilding them never disturbs the buttons below
        details_list = QWidget()
        self.details_list = QVBoxLayout(details_list)
        self.details_list.setContentsMargins(0, 0, 0, 0)
        self.details_list.setSpacing(6)
        link_file_button = QPushButton("Link file…")
        link_file_button.setAccessibleName("Link a file to a resume item")
        link_file_button.clicked.connect(lambda: self._link_resume_detail(False))
        link_folder_button = QPushButton("Link folder…")
        link_folder_button.setAccessibleName("Link a folder to a resume item")
        link_folder_button.clicked.connect(lambda: self._link_resume_detail(True))
        self.fact_sheets_button = QPushButton("Write selected fact sheets")
        self.fact_sheets_button.setAccessibleName(
            "Write fact sheets for the selected linked folders"
        )
        self.fact_sheets_button.clicked.connect(self._write_selected_fact_sheets)
        self.fact_select_button = QPushButton("Select all")
        self.fact_select_button.setAccessibleName(
            "Select linked folders for fact sheets"
        )
        self.fact_select_button.clicked.connect(self._toggle_fact_selection)
        link_row = QHBoxLayout()
        link_row.addWidget(link_file_button)
        link_row.addWidget(link_folder_button)
        link_row.addWidget(self.fact_sheets_button)
        link_row.addWidget(self.fact_select_button)
        link_row.addStretch(1)
        self.fact_sheets_status = QLabel()
        self.fact_sheets_status.setWordWrap(True)
        self.sources_status = QLabel()
        self.sources_status.setTextFormat(Qt.TextFormat.PlainText)
        self.sources_status.setWordWrap(True)
        self.sources_status.setAccessibleName("Linked folder source status")
        sources_hint = QLabel(
            "The checkbox beside each linked folder chooses whether its source files are sent with each new chat, so answers can quote your code without waiting on file reads. Lockfiles, generated code, temporary copies and large data files are left out. The number is the folder's approximate size in tokens. Checked folders send their files along with their fact sheet; unchecked folders send only the fact sheet. Every token sent uses more of your plan's usage on each turn and slows the first reply, so we recommend 50K–100K tokens in total, with only the one or two projects most relevant to the role checked."
        )
        sources_hint.setWordWrap(True)
        details_hint = QLabel(
            "Files (PDF, Word, or text) are read again at the start of each new chat, so edits apply to your next new chat. When you link a folder, Claude reads it once and writes a fact sheet that new chats start from, so answers rarely wait on file reads. The dot beside each folder shows whether its fact sheet is up to date; select folders to write their fact sheets again. Claude can still open linked folders, and Gemini uses the fact sheet or, without one, the folder's README."
        )
        details_hint.setWordWrap(True)
        details_group = QVBoxLayout()
        details_group.setSpacing(4)
        details_group.addWidget(details_label)
        details_group.addWidget(details_description)
        details_group.addWidget(details_list)
        details_group.addLayout(link_row)
        details_group.addWidget(self.fact_sheets_status)
        details_group.addWidget(self.sources_status)
        details_group.addWidget(sources_hint)
        self._init_fact_sheet_settings(details_group)
        details_group.addWidget(details_hint)
        documents_layout.addLayout(details_group)
        self.blank_slate_checkbox = QCheckBox("Blank-slate chats")
        self.blank_slate_checkbox.setChecked(self.settings_store.blank_slate())
        self.blank_slate_checkbox.toggled.connect(
            lambda enabled: self._save_toggle(
                self.settings_store.save_blank_slate,
                self.blank_slate_saved,
                "blank-slate chats",
                enabled,
            )
        )
        self._add_toggle(
            documents_layout,
            self.blank_slate_checkbox,
            "Send no context so Que answers like a plain chatbot. Your instruction, job details, documents, and resume details, including fact sheets, READMEs, and source files are not sent. Shortcuts, screenshots, and transcripts still work. The chat input's outline turns amber while this is on. We recommend only enabling this for testing purposes to save tokens.",
        )
        documents_layout.addStretch(1)
        self._init_prompts_tab()
        voice_layout = self._add_tab("Voice")
        # One form for transcription and speech so their labels and controls share columns
        voice_form = QFormLayout()
        voice_form.setVerticalSpacing(voice_layout.spacing())
        self.whisper_combo = _SettingsComboBox()
        for model in WHISPER_MODELS:
            self.whisper_combo.addItem(WHISPER_LABELS[model], model)
        self.whisper_combo.currentIndexChanged.connect(self._on_whisper_changed)
        self.download_button = QPushButton("Download")
        self.download_button.clicked.connect(self._download_whisper)
        self._add_model_row(
            voice_form, "Transcription", self.whisper_combo, self.download_button
        )
        self.download_status = QLabel()
        self.download_status.setTextFormat(Qt.TextFormat.PlainText)
        self.download_status.setWordWrap(True)
        self.download_status.setAccessibleName("Transcription model download status")
        self.download_status.hide()
        voice_form.addRow(self.download_status)
        transcription_hint = QLabel(
            "Audio is transcribed on this computer and never uploaded. Download a model once to use it. Larger models are more accurate but slower. Applies the next time you start recording (Ctrl+Shift+R)."
        )
        transcription_hint.setWordWrap(True)
        voice_form.addRow(transcription_hint)
        self._init_speech_settings(voice_layout, voice_form)
        voice_layout.addStretch(1)
        self._init_audio_tab()
        window_layout = self._add_tab("Window")
        self.tray_checkbox = QCheckBox("Show system tray icon")
        self.tray_checkbox.toggled.connect(
            lambda enabled: self._save_toggle(
                self.settings_store.save_system_tray,
                self.system_tray_saved,
                "tray",
                enabled,
            )
        )
        self._add_toggle(
            window_layout,
            self.tray_checkbox,
            "Without the tray icon, show or hide Que with its hotkey and quit with the close button or quit hotkey.",
        )
        # Checked before connecting so the saved state is shown without re-saving it
        self.capture_checkbox = QCheckBox("Hide from screen recording")
        self.capture_checkbox.setChecked(self.settings_store.capture_hidden())
        self.capture_checkbox.toggled.connect(
            lambda hidden: self._save_toggle(
                self.settings_store.save_capture_hidden,
                self.capture_hidden_saved,
                "screen recording",
                hidden,
            )
        )
        self._add_toggle(
            window_layout,
            self.capture_checkbox,
            "Screenshots, recordings, and screen sharing don't show Que. When off, Que also appears in its own screenshots.",
        )
        self.click_through_checkbox = QCheckBox("Click through window")
        self.click_through_checkbox.setChecked(self.settings_store.click_through())
        self.click_through_checkbox.toggled.connect(
            lambda enabled: self._save_toggle(
                self.settings_store.save_click_through,
                self.click_through_saved,
                "click-through",
                enabled,
            )
        )
        self._add_toggle(
            window_layout,
            self.click_through_checkbox,
            "Mouse clicks pass through Que to the windows behind it, so you can't click Que itself. Press {toggle_click_through} to turn click-through on or off.",
        )
        self.elevation_checkbox = QCheckBox("Allow shortcuts in admin apps")
        self.elevation_checkbox.setChecked(self.settings_store.elevate_helper())
        self.elevation_checkbox.toggled.connect(
            lambda enabled: self._save_toggle(
                self.settings_store.save_elevate_helper,
                self.elevation_saved,
                "admin apps",
                enabled,
            )
        )
        self._add_toggle(
            window_layout,
            self.elevation_checkbox,
            "Que asks for administrator permission when it starts, so its shortcuts work and keys stay hidden in apps running as administrator, such as Task Manager. The permission prompt takes focus from the active app, so start Que before opening other apps. Takes effect the next time Que starts.",
        )
        window_layout.addStretch(1)
        hotkeys_layout = self._add_tab("Hotkeys")
        self.hotkeys_panel = HotkeysPanel(self.settings_store)
        self.hotkeys_panel.changed.connect(self.hotkeys_saved)
        self.hotkeys_saved.connect(self._on_hotkeys_saved)
        hotkeys_layout.addWidget(self.hotkeys_panel)
        hotkeys_layout.addStretch(1)
        storage_layout = self._add_tab("Storage")
        self.screenshots_size_label = QLabel()
        self.screenshots_size_label.setTextFormat(Qt.TextFormat.PlainText)
        self.screenshots_size_label.setAccessibleName("Screenshot storage used")
        storage_layout.addWidget(self.screenshots_size_label)
        self.delete_screenshots_button = QPushButton()
        self.delete_screenshots_button.clicked.connect(self._delete_screenshots)
        delete_row = QHBoxLayout()
        delete_row.addWidget(self.delete_screenshots_button)
        delete_row.addStretch()
        storage_layout.addLayout(delete_row)
        storage_hint = QLabel(
            "Screenshots you send are saved so saved chats can show them. Deleting them frees storage. Saved chats keep their messages but show their screenshots as missing."
        )
        storage_hint.setWordWrap(True)
        storage_layout.addWidget(storage_hint)
        storage_layout.addStretch(1)
        self.config_tab_index = self.tab_bar.count()
        config_layout = self._add_tab("Config")
        self.config_panel = ConfigPanel(self.settings_store, self._flush_context_edits)
        self.config_panel.imported.connect(self._apply_imported_config)
        config_layout.addWidget(self.config_panel, 1)
        # Connected after the tabs exist; switching tabs cancels a pending delete and remeasures
        self.tab_bar.currentChanged.connect(
            lambda _index: self._show_screenshots_size()
        )
        self.tab_bar.currentChanged.connect(self._on_settings_tab_changed)
        self._show_screenshots_size()
        self.save_status = QLabel("Changes are saved automatically after validation.")
        self.save_status.setWordWrap(True)
        self.save_status.setContentsMargins(22, 0, 22, 0)
        page_layout.addWidget(self.save_status)
        self.hotkeys_panel.status_changed.connect(self.save_status.setText)

    def _load_ai_settings(self) -> None:
        """Reload the saved AI preferences and check the active connection."""
        self.key_timer.stop()
        self.provider = self.settings_store.provider()
        self.models = ()
        self.drafts = {
            provider: self.settings_store.defaults(provider)
            for provider in ("gemini", "claude")
        }
        self.key_input.blockSignals(True)
        self.key_input.setText(self.settings_store.gemini_key())
        self.key_input.blockSignals(False)
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.show_key.setChecked(False)
        self._show_directory(self.settings_store.claude_directory())
        self.gemini_button.setChecked(self.provider == "gemini")
        self.claude_button.setChecked(self.provider == "claude")
        self._update_provider()
        self._load_capture_settings()
        if self.settings_store.error:
            self.status.setText(self.settings_store.error)

    def _flush_context_edits(self) -> bool:
        """Persist buffered Context and prompt edits before reading or writing a backup.

        Returns:
            bool: True if every Context field and valid prompt edit is saved.
        """
        text_saved = self._save_context_text()
        details_saved = self._save_detail_names()
        prompts_saved = self._save_prompts()
        return text_saved and details_saved and prompts_saved

    def _apply_imported_config(self, selected: set[str]) -> None:
        """Update only controls and runtime consumers affected by the import.

        Args:
            selected (set[str]): The imported preference identifiers.
        """
        store = self.settings_store
        ai_changes = selected & {"provider", "gemini_key", "gemini", "claude"}
        if ai_changes:
            self.restoring_config = True
            self._load_ai_settings()
            self.config_ai_saved.emit(ai_changes)
        capture_settings_changed = "capture_extraction" in selected
        if capture_settings_changed and not ai_changes:
            self._load_capture_settings()
        if capture_settings_changed or selected.intersection(
            f"prompts.{key}" for key in CAPTURE_PROMPTS
        ):
            self.extraction_saved.emit()
        if self.models and any(
            key.startswith(f"presets.{self.provider}.") for key in selected
        ):
            self._show_presets()
        if "claude_directory" in selected:
            directory = store.claude_directory()
            self._show_directory(directory)
            self.directory_saved.emit(directory)
        if "instruction" in selected:
            with QSignalBlocker(self.instruction_input):
                self.instruction_input.setPlainText(store.instruction())
        if "job_details" in selected:
            with QSignalBlocker(self.job_details_input):
                self.job_details_input.setPlainText(store.job_details())
            self._show_job_details_count()
        if any(key.startswith("context_documents.") for key in selected):
            self._show_documents()
        if "resume_details" in selected:
            self._show_resume_details()
        if "source_skipped" in selected:
            self._show_sources()
        if selected & {"resume_details", "fact_sheets"}:
            self._show_fact_sheets()
        if "fact_sheet_writer" in selected:
            self._load_fact_settings()
        if "whisper_model" in selected:
            self.keep_voice_preference = True
            self._select_whisper(store.whisper_model())
            self._show_download_status(
                "Download the imported model if it is unavailable on this device."
            )
        if any(key.startswith("prompts.") for key in selected):
            self._show_prompts()
        if "hotkeys" in selected:
            self.hotkeys_panel.show_hotkeys()
            self.hotkeys_saved.emit(store.hotkeys())
        if "speech_volume" in selected:
            self._refresh_speech_volume()
        if "speech_speed" in selected:
            self._refresh_speech_speed()
        if (
            selected & {"audio_device_you", "audio_device_them", "audio_device_speaker"}
            and self.audio_refresh.isEnabled()
        ):
            self._on_audio_devices_loaded(self.audio_devices, "")
        if "echo_cancellation" in selected:
            with QSignalBlocker(self.echo_combo):
                self.echo_combo.setCurrentIndex(
                    self.echo_combo.findData(store.echo_cancellation())
                )
        for key, checkbox, value, signal in (
            (
                "system_tray",
                self.tray_checkbox,
                store.system_tray(),
                self.system_tray_saved,
            ),
            (
                "capture_hidden",
                self.capture_checkbox,
                store.capture_hidden(),
                self.capture_hidden_saved,
            ),
            (
                "click_through",
                self.click_through_checkbox,
                store.click_through(),
                self.click_through_saved,
            ),
            (
                "elevate_helper",
                self.elevation_checkbox,
                store.elevate_helper(),
                self.elevation_saved,
            ),
            (
                "speech_autoscroll",
                self.autoscroll_checkbox,
                store.speech_autoscroll(),
                self.speech_autoscroll_saved,
            ),
            (
                "speech_highlight",
                self.highlight_checkbox,
                store.speech_highlight(),
                self.speech_highlight_saved,
            ),
            (
                "prompt_protection",
                self.prompt_protection_checkbox,
                store.prompt_protection(),
                self.prompt_protection_saved,
            ),
            (
                "cache_background",
                self.cache_background_checkbox,
                store.cache_background(),
                self.cache_background_saved,
            ),
            (
                "blank_slate",
                self.blank_slate_checkbox,
                store.blank_slate(),
                self.blank_slate_saved,
            ),
        ):
            if key in selected:
                with QSignalBlocker(checkbox):
                    checkbox.setChecked(value)
                signal.emit(value)
        self.save_status.setText("Imported settings saved.")

    def _init_capture_settings(self, layout: QVBoxLayout) -> None:
        """Add the capture-only provider, model, and effort selectors to AI settings.

        Args:
            layout (QVBoxLayout): The AI settings layout.
        """
        layout.addSpacing(8)
        layout.addWidget(QLabel("Capture extraction"))
        self.prompt_protection_checkbox = QCheckBox("Prompt injection protection")
        self.prompt_protection_checkbox.setChecked(
            self.settings_store.prompt_protection()
        )
        self.prompt_protection_checkbox.toggled.connect(self._save_prompt_protection)
        self._add_toggle(
            layout,
            self.prompt_protection_checkbox,
            "{toggle_prompt_protection} toggles protection. When off, screenshots and transcripts go directly to the reply provider and the shield beside the model picker disappears.",
        )
        hint = QLabel(
            "Choose which provider reads screenshots and transcripts before Que replies."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.capture_provider_combo = _SettingsComboBox()
        self.capture_provider_combo.setAccessibleName("Capture extraction provider")
        self.capture_provider_combo.addItem("Same as reply (default effort)", "")
        self.capture_provider_combo.addItem("Gemini", "gemini")
        self.capture_provider_combo.addItem("Claude", "claude")
        self.capture_model_combo = _SettingsComboBox()
        self.capture_model_combo.setAccessibleName("Capture extraction model")
        self.capture_model_combo.setMinimumContentsLength(18)
        self.capture_model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.capture_effort_combo = _SettingsComboBox()
        self.capture_effort_combo.setAccessibleName("Capture extraction effort")
        self.capture_refresh_button = QPushButton("Refresh extraction models")
        self.capture_status = QLabel()
        self.capture_status.setTextFormat(Qt.TextFormat.PlainText)
        self.capture_status.setWordWrap(True)
        self.capture_status.setAccessibleName("Capture extraction status")
        self.capture_options = QWidget()
        refresh_row = QHBoxLayout(self.capture_options)
        refresh_row.setContentsMargins(0, 0, 0, 0)
        refresh_row.addWidget(self.capture_refresh_button)
        refresh_row.addWidget(self.capture_status, 1)
        # One form keeps every label column the same width, so the combos line up.
        self.capture_form = QFormLayout()
        self.capture_form.addRow("Provider", self.capture_provider_combo)
        self.capture_form.addRow("Model", self.capture_model_combo)
        self.capture_form.addRow("Effort", self.capture_effort_combo)
        self.capture_form.addRow("", self.capture_options)
        self._set_capture_options_visible(False)
        layout.addLayout(self.capture_form)
        layout.addSpacing(8)
        self.capture_models: tuple[ModelOption, ...] = ()
        self.capture_provider_combo.currentIndexChanged.connect(
            self._on_capture_provider_changed
        )
        self.capture_model_combo.currentIndexChanged.connect(
            self._on_capture_model_changed
        )
        self.capture_effort_combo.currentIndexChanged.connect(
            self._save_capture_selection
        )
        self.capture_refresh_button.clicked.connect(self._refresh_capture_models)

    def _save_prompt_protection(self, enabled: bool) -> None:
        """Save the shared checkbox and shortcut setting, rolling back a failed write.

        Args:
            enabled (bool): The requested protection state for new turns.
        """
        self._save_toggle(
            self.settings_store.save_prompt_protection,
            self.prompt_protection_saved,
            "prompt injection protection",
            enabled,
        )
        saved = self.settings_store.prompt_protection()
        if saved != enabled:
            with QSignalBlocker(self.prompt_protection_checkbox):
                self.prompt_protection_checkbox.setChecked(saved)

    def _load_capture_settings(self) -> None:
        """Restore the saved selection and refresh an explicitly selected provider."""
        with QSignalBlocker(self.capture_provider_combo):
            self.capture_provider_combo.setCurrentIndex(
                self.capture_provider_combo.findData(
                    self.settings_store.capture_extraction().provider
                )
            )
        self._refresh_capture_models()

    def _set_capture_options_visible(self, visible: bool) -> None:
        """Show or hide the extraction model, effort and refresh rows below Provider.

        Args:
            visible (bool): Whether an explicit extraction provider is selected.
        """
        for row in range(1, self.capture_form.rowCount()):
            self.capture_form.setRowVisible(row, visible)

    def _on_capture_provider_changed(self) -> None:
        """Apply the default immediately and verify any explicitly chosen provider."""
        self._refresh_capture_models()
        if not self.capture_provider_combo.currentData():
            self._save_capture_selection()

    def _refresh_capture_models(self) -> None:
        """Load extraction models independently of the reply connection."""
        provider = str(self.capture_provider_combo.currentData())
        self.capture_revision = -1
        self.capture_models = ()
        with (
            QSignalBlocker(self.capture_model_combo),
            QSignalBlocker(self.capture_effort_combo),
        ):
            self.capture_model_combo.clear()
            self.capture_effort_combo.clear()
        self.capture_model_combo.setEnabled(False)
        self.capture_effort_combo.setEnabled(False)
        self.capture_model_combo.setPlaceholderText("Select a model")
        self.capture_effort_combo.setPlaceholderText("Select a model first")
        self._set_capture_options_visible(bool(provider))
        if not provider:
            return
        self.capture_refresh_button.setEnabled(True)
        api_key = self.settings_store.gemini_key() if provider == "gemini" else ""
        if provider == "gemini" and not api_key:
            self.capture_status.setText(
                "Save your Gemini API key in AI settings to load extraction models."
            )
            return
        self.capture_refresh_button.setEnabled(False)
        self.capture_status.setText("Loading extraction models…")
        self.capture_revision = self.capture_catalog.refresh(provider, api_key)

    def _on_capture_models_loaded(self, revision: int, result: ProviderResult) -> None:
        """Offer verified choices and restore the exact saved model when available.

        Args:
            revision (int): The completed capture discovery.
            result (ProviderResult): The verified provider catalog.
        """
        if (
            revision != self.capture_revision
            or result.provider != self.capture_provider_combo.currentData()
        ):
            return
        self.capture_models = result.models
        self.capture_refresh_button.setEnabled(True)
        saved = self.settings_store.capture_extraction()
        same_provider = saved.provider == result.provider
        with QSignalBlocker(self.capture_model_combo):
            self.capture_model_combo.clear()
            for model in self.capture_models:
                self.capture_model_combo.addItem(model.display_name, model.model_id)
            index = (
                self.capture_model_combo.findData(saved.model) if same_provider else -1
            )
            self.capture_model_combo.setCurrentIndex(index)
        self.capture_model_combo.setEnabled(bool(self.capture_models))
        self._show_capture_efforts(index, saved.effort, restore=True)
        if same_provider and (
            index == -1 or self.capture_effort_combo.currentIndex() == -1
        ):
            self.capture_status.setText(
                "The saved extraction model or effort is unavailable. Choose a supported option."
            )
        else:
            self.capture_status.setText(
                "Select a model to apply this provider." if index == -1 else ""
            )

    def _on_capture_models_failed(self, revision: int, error: str) -> None:
        """Display the current extraction provider's connection error.

        Args:
            revision (int): The failed capture discovery.
            error (str): The provider error with credentials removed.
        """
        if revision == self.capture_revision:
            self.capture_refresh_button.setEnabled(True)
            self.capture_status.setText(error)

    def _show_capture_efforts(
        self, index: int, effort: str, *, restore: bool = False
    ) -> None:
        """Fill the verified effort choices for an extraction model.

        Args:
            index (int): The selected model index.
            effort (str): The preferred effort.
            restore (bool): Preserve an unavailable saved effort until the user changes it.
        """
        _fill_efforts(
            self.capture_effort_combo, self.capture_models, index, effort, restore
        )

    def _on_capture_model_changed(self, index: int) -> None:
        """Apply a selected extraction model with a compatible effort.

        Args:
            index (int): The new model index.
        """
        self._show_capture_efforts(
            index, str(self.capture_effort_combo.currentData() or "default")
        )
        self._save_capture_selection()

    def _save_capture_selection(self) -> None:
        """Save a complete extraction selection without changing reply settings."""
        provider = self.capture_provider_combo.currentData()
        model = self.capture_model_combo.currentData()
        effort = self.capture_effort_combo.currentData()
        if provider and (model is None or effort is None):
            return
        selection = (
            ExtractionSettings(str(provider), str(model), str(effort))
            if provider
            else ExtractionSettings()
        )
        if selection == self.settings_store.capture_extraction():
            return
        try:
            self.settings_store.save_capture_extraction(selection)
        except (OSError, ValueError):
            self._load_capture_settings()
            self.save_status.setText(
                "The capture extraction settings could not be saved."
            )
            return
        self.capture_status.clear()
        self.save_status.setText("Changes saved automatically.")
        self.extraction_saved.emit()

    def _init_fact_sheet_settings(self, layout: QVBoxLayout) -> None:
        """Add the provider, model and effort that write fact sheets.

        Args:
            layout (QVBoxLayout): The resume details group.
        """
        self.fact_provider_combo = _SettingsComboBox()
        self.fact_provider_combo.setAccessibleName("Fact sheet provider")
        self.fact_provider_combo.addItem("Same as Claude default", "")
        self.fact_provider_combo.addItem("Claude", "claude")
        self.fact_model_combo = _SettingsComboBox()
        self.fact_model_combo.setAccessibleName("Fact sheet model")
        self.fact_model_combo.setMinimumContentsLength(18)
        self.fact_model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.fact_effort_combo = _SettingsComboBox()
        self.fact_effort_combo.setAccessibleName("Fact sheet effort")
        self.fact_refresh_button = QPushButton("Refresh fact sheet models")
        self.fact_status = QLabel()
        self.fact_status.setTextFormat(Qt.TextFormat.PlainText)
        self.fact_status.setWordWrap(True)
        self.fact_status.setAccessibleName("Fact sheet model status")
        self.fact_options = QWidget()
        refresh_row = QHBoxLayout(self.fact_options)
        refresh_row.setContentsMargins(0, 0, 0, 0)
        refresh_row.addWidget(self.fact_refresh_button)
        refresh_row.addWidget(self.fact_status, 1)
        # One form keeps every label column the same width, so the combos line up
        self.fact_form = QFormLayout()
        self.fact_form.addRow("Fact sheet provider", self.fact_provider_combo)
        self.fact_form.addRow("Model", self.fact_model_combo)
        self.fact_form.addRow("Effort", self.fact_effort_combo)
        self.fact_form.addRow("", self.fact_options)
        for row in range(1, self.fact_form.rowCount()):
            self.fact_form.setRowVisible(row, False)
        layout.addLayout(self.fact_form)
        self.fact_provider_combo.currentIndexChanged.connect(
            self._on_fact_provider_changed
        )
        self.fact_model_combo.currentIndexChanged.connect(self._on_fact_model_changed)
        self.fact_effort_combo.currentIndexChanged.connect(self._save_fact_selection)
        self.fact_refresh_button.clicked.connect(self._refresh_fact_models)

    def _load_fact_settings(self) -> None:
        """Restore the saved fact sheet selection and refresh an explicitly chosen provider."""
        with QSignalBlocker(self.fact_provider_combo):
            self.fact_provider_combo.setCurrentIndex(
                self.fact_provider_combo.findData(
                    self.settings_store.fact_sheet_writer().provider
                )
            )
        self._refresh_fact_models()

    def _on_fact_provider_changed(self) -> None:
        """Apply the default immediately and load models for an explicitly chosen provider."""
        self._refresh_fact_models()
        if not self.fact_provider_combo.currentData():
            self._save_fact_selection()

    def _refresh_fact_models(self) -> None:
        """Load fact sheet models independently of the reply connection."""
        provider = str(self.fact_provider_combo.currentData())
        self.fact_revision = -1
        self.fact_models = ()
        with (
            QSignalBlocker(self.fact_model_combo),
            QSignalBlocker(self.fact_effort_combo),
        ):
            self.fact_model_combo.clear()
            self.fact_effort_combo.clear()
        self.fact_model_combo.setEnabled(False)
        self.fact_effort_combo.setEnabled(False)
        self.fact_model_combo.setPlaceholderText("Select a model")
        self.fact_effort_combo.setPlaceholderText("Select a model first")
        for row in range(1, self.fact_form.rowCount()):
            self.fact_form.setRowVisible(row, bool(provider))
        if not provider:
            return
        self.fact_refresh_button.setEnabled(False)
        self.fact_status.setText("Loading fact sheet models…")
        self.fact_revision = self.fact_catalog.refresh(provider, "")

    def _on_fact_models_loaded(self, revision: int, result: ProviderResult) -> None:
        """Offer verified fact sheet models and restore the saved one when available.

        Args:
            revision (int): The completed fact sheet model discovery.
            result (ProviderResult): The verified provider catalog.
        """
        if (
            revision != self.fact_revision
            or result.provider != self.fact_provider_combo.currentData()
        ):
            return
        self.fact_models = result.models
        self.fact_refresh_button.setEnabled(True)
        saved = self.settings_store.fact_sheet_writer()
        same_provider = saved.provider == result.provider
        with QSignalBlocker(self.fact_model_combo):
            self.fact_model_combo.clear()
            for model in self.fact_models:
                self.fact_model_combo.addItem(model.display_name, model.model_id)
            index = self.fact_model_combo.findData(saved.model) if same_provider else -1
            self.fact_model_combo.setCurrentIndex(index)
        self.fact_model_combo.setEnabled(bool(self.fact_models))
        _fill_efforts(
            self.fact_effort_combo, self.fact_models, index, saved.effort, True
        )
        if same_provider and (
            index == -1 or self.fact_effort_combo.currentIndex() == -1
        ):
            self.fact_status.setText(
                "The saved fact sheet model or effort is unavailable. Choose a supported option."
            )
        else:
            self.fact_status.setText(
                "Select a model to apply this provider." if index == -1 else ""
            )

    def _on_fact_models_failed(self, revision: int, error: str) -> None:
        """Display the fact sheet provider's connection error.

        Args:
            revision (int): The failed fact sheet model discovery.
            error (str): The provider error.
        """
        if revision == self.fact_revision:
            self.fact_refresh_button.setEnabled(True)
            self.fact_status.setText(error)

    def _on_fact_model_changed(self, index: int) -> None:
        """Apply a selected fact sheet model with a compatible effort.

        Args:
            index (int): The new model index.
        """
        _fill_efforts(
            self.fact_effort_combo,
            self.fact_models,
            index,
            str(self.fact_effort_combo.currentData() or "default"),
            False,
        )
        self._save_fact_selection()

    def _save_fact_selection(self) -> None:
        """Save a complete fact sheet selection without changing reply settings."""
        provider = self.fact_provider_combo.currentData()
        model = self.fact_model_combo.currentData()
        effort = self.fact_effort_combo.currentData()
        if provider and (model is None or effort is None):
            return
        selection = (
            ExtractionSettings(str(provider), str(model), str(effort))
            if provider
            else ExtractionSettings()
        )
        if selection == self.settings_store.fact_sheet_writer():
            return
        try:
            self.settings_store.save_fact_sheet_writer(selection)
        except (OSError, ValueError):
            self._load_fact_settings()
            self.save_status.setText("The fact sheet settings could not be saved.")
            return
        self.fact_status.clear()
        self.save_status.setText("Changes saved automatically.")

    def _fact_sheet_model(self) -> tuple[str, str]:
        """Return the Claude model and effort that write fact sheets.

        Returns:
            tuple[str, str]: The chosen model and effort, or the Claude default's.
        """
        selection = self.settings_store.fact_sheet_writer()
        if selection.provider:
            return selection.model, selection.effort
        return self.settings_store.defaults("claude")

    def _init_prompts_tab(self) -> None:
        """Add an editor with a reset button for every prompt Que sends to the AI."""
        layout = self._add_tab("Prompts")
        description = QLabel(
            "Edit the text Que sends to the AI. Words in braces, like {message}, mark where Que inserts content, so keep them. Changes apply to your next message, and prompts sent at the start of a chat apply to your next new chat."
        )
        description.setWordWrap(True)
        layout.addWidget(description)
        self.prompt_inputs: dict[str, QPlainTextEdit] = {}
        self.prompt_resets: dict[str, QPushButton] = {}
        section = ""
        for key, prompt in PROMPTS.items():
            if prompt.section != section:
                section = prompt.section
                heading = QLabel()
                action = {ANSWER: "answer", FOLLOW_UP: "follow_up"}.get(section)
                self._name_hotkeys(
                    heading.setText, f"{section} ({{{action}}})" if action else section
                )
                font = heading.font()
                font.setBold(True)
                heading.setFont(font)
                layout.addWidget(heading)
            label = QLabel(prompt.label)
            editor = QPlainTextEdit()
            editor.setAccessibleName(f"{prompt.label} prompt")
            editor.setTabChangesFocus(True)
            editor.setFixedHeight(160 if len(prompt.default) > 300 else 72)
            scrollbar = editor.verticalScrollBar()
            assert scrollbar is not None
            scrollbar.setStyleSheet(SCROLLBAR_STYLE)
            editor.textChanged.connect(lambda key=key: self._on_prompt_edited(key))
            label.setBuddy(editor)
            reset = QPushButton("Reset to default")
            reset.setAccessibleName(f"Reset the {prompt.label} prompt to its default")
            reset.clicked.connect(lambda _checked, key=key: self._reset_prompt(key))
            markers = " and ".join(
                f"{{{name}}} for {meaning}" for name, meaning in prompt.markers
            )
            hint = QLabel(f"{prompt.hint} Keep {markers}." if markers else prompt.hint)
            hint.setWordWrap(True)
            editor.setAccessibleDescription(hint.text())
            header = QHBoxLayout()
            header.addWidget(label, 1)
            header.addWidget(reset)
            group = QVBoxLayout()
            group.setSpacing(4)
            group.addLayout(header)
            group.addWidget(editor)
            group.addWidget(hint)
            layout.addLayout(group)
            self.prompt_inputs[key] = editor
            self.prompt_resets[key] = reset
        layout.addStretch(1)
        self._show_prompts()

    def _init_speech_settings(self, layout: QVBoxLayout, form: QFormLayout) -> None:
        """Add the speech model download, playback sliders and sample to Voice settings.

        Args:
            layout (QVBoxLayout): The Voice tab layout.
            form (QFormLayout): The Voice form shared with the transcription model.
        """
        self.voice_combo = _SettingsComboBox()
        self.voice_combo.addItem(SPEECH_LABEL)
        self.voice_download_button = QPushButton("Download")
        self.voice_download_button.setAccessibleName("Download speech model")
        self.voice_download_button.clicked.connect(self._download_voice)
        self._add_model_row(
            form, "Speech", self.voice_combo, self.voice_download_button
        )
        self._init_speech_volume(form)
        self._init_speech_speed(form)
        self.voice_test_button = QPushButton("Test voice")
        self.voice_test_button.setAccessibleName("Test voice")
        self.voice_test_button.clicked.connect(self.speaker.speak_sample)
        test_row = QHBoxLayout()
        test_row.addStretch()
        test_row.addWidget(self.voice_test_button)
        form.addRow("", test_row)
        layout.addLayout(form)
        self.voice_download_status = QLabel()
        self.voice_download_status.setTextFormat(Qt.TextFormat.PlainText)
        self.voice_download_status.setWordWrap(True)
        self.voice_download_status.setAccessibleName("Speech model download status")
        self.voice_download_status.hide()
        layout.addWidget(self.voice_download_status)
        hint = QLabel()
        self._name_hotkeys(
            hint.setText,
            "Download Que's voice once to read replies aloud ({speak_latest}).",
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self._init_speech_follow(layout)
        self.speaker.download_finished.connect(self._on_voice_downloaded)
        self._refresh_voice_buttons()

    def _init_speech_follow(self, layout: QVBoxLayout) -> None:
        """Add the autoscroll and word highlight toggles for reading aloud.

        Args:
            layout (QVBoxLayout): The Voice tab layout.
        """
        # Checked before connecting so the saved state is shown without re-saving it
        self.autoscroll_checkbox = QCheckBox("Autoscroll while reading aloud")
        self.autoscroll_checkbox.setChecked(self.settings_store.speech_autoscroll())
        self.autoscroll_checkbox.toggled.connect(
            lambda enabled: self._save_toggle(
                self.settings_store.save_speech_autoscroll,
                self.speech_autoscroll_saved,
                "autoscroll",
                enabled,
            )
        )
        self._add_toggle(
            layout,
            self.autoscroll_checkbox,
            "The chat scrolls to keep the line being read in view. If you scroll yourself, it holds your place until you resume or start another reading.",
        )
        self.highlight_checkbox = QCheckBox("Highlight words while reading aloud")
        self.highlight_checkbox.setChecked(self.settings_store.speech_highlight())
        self.highlight_checkbox.toggled.connect(
            lambda enabled: self._save_toggle(
                self.settings_store.save_speech_highlight,
                self.speech_highlight_saved,
                "word highlighting",
                enabled,
            )
        )
        self._add_toggle(
            layout,
            self.highlight_checkbox,
            "Colors each word in the reply as Que reads it.",
        )

    def _init_speech_volume(self, form: QFormLayout) -> None:
        """Add the playback volume slider below the speech model.

        Args:
            form (QFormLayout): The speech settings form.
        """
        self.speech_volume_slider = _SettingsSlider(Qt.Orientation.Horizontal)
        self.speech_volume_slider.setRange(0, 100)
        self.speech_volume_value = self._add_speech_slider(
            form, "Volume", self.speech_volume_slider
        )
        self._refresh_speech_volume()
        self.speech_volume_slider.sliderMoved.connect(self._show_speech_volume_value)
        self.speech_volume_slider.valueChanged.connect(self._save_speech_volume)

    def _init_speech_speed(self, form: QFormLayout) -> None:
        """Add the speech speed slider below the volume slider.

        Args:
            form (QFormLayout): The speech settings form.
        """
        self.speech_speed_slider = _SettingsSlider(Qt.Orientation.Horizontal)
        self.speech_speed_slider.setRange(SPEECH_SPEED_MIN, SPEECH_SPEED_MAX)
        self.speech_speed_value = self._add_speech_slider(
            form, "Speed", self.speech_speed_slider
        )
        self._refresh_speech_speed()
        self.speech_speed_slider.sliderMoved.connect(self._show_speech_speed_value)
        self.speech_speed_slider.valueChanged.connect(self._save_speech_speed)

    def _add_model_row(
        self, form: QFormLayout, name: str, combo: QComboBox, button: QPushButton
    ) -> None:
        """Add a labelled model dropdown with its download button to the Voice form.

        Args:
            form (QFormLayout): The Voice settings form.
            name (str): The label shown beside the dropdown.
            combo (QComboBox): The model dropdown.
            button (QPushButton): The model's download button.
        """
        label = QLabel(name)
        label.setBuddy(combo)
        # QFormLayout top-aligns labels on rows taller than the label; spanning the row centres the text
        label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.MinimumExpanding
        )
        row = QHBoxLayout()
        row.addWidget(combo, 1)
        row.addWidget(button)
        form.addRow(label, row)

    def _add_speech_slider(
        self, form: QFormLayout, name: str, slider: QSlider
    ) -> QLabel:
        """Add an aligned speech control with a label and room for its value.

        Args:
            form (QFormLayout): The speech settings form.
            name (str): The name shown beside the slider.
            slider (QSlider): The slider to add to the form.

        Returns:
            QLabel: The readout beside the slider.
        """
        label = QLabel(name)
        label.setBuddy(slider)
        slider.setAccessibleName(f"Speech {name.lower()}")
        slider.setTracking(False)
        value = QLabel()
        metrics = value.fontMetrics()
        value.setMinimumWidth(
            max(metrics.horizontalAdvance("100%"), metrics.horizontalAdvance("2.00×"))
        )
        value.setAlignment(Qt.AlignmentFlag.AlignRight)
        row = QHBoxLayout()
        row.addWidget(slider, 1)
        row.addWidget(value)
        form.addRow(label, row)
        return value

    def _init_audio_tab(self) -> None:
        """Build the two independent recording source selectors and the speech output selector."""
        self.audio_tab_index = self.tab_bar.count()
        layout = self._add_tab("Audio")
        self.audio_combos: dict[str, QComboBox] = {}
        for source, label, hint in (
            (
                "you",
                "You · Microphone",
                "Choose the microphone that picks up your voice.",
            ),
            (
                "them",
                "Them · Playback device",
                "Choose the speakers or headphones your call or app plays through.",
            ),
            (
                "speaker",
                "Speech output",
                "Choose where Que reads replies aloud ({speak_latest}), such as your earbuds.",
            ),
        ):
            title = QLabel(label)
            combo = _SettingsComboBox()
            combo.setAccessibleName(label)
            self._name_hotkeys(combo.setAccessibleDescription, hint)
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            combo.setMinimumContentsLength(16)
            combo.addItem("Windows default", "")
            title.setBuddy(combo)
            description = QLabel()
            self._name_hotkeys(description.setText, hint)
            description.setWordWrap(True)
            group = QVBoxLayout()
            group.setSpacing(4)
            group.addWidget(title)
            group.addWidget(combo)
            group.addWidget(description)
            layout.addLayout(group)
            self.audio_combos[source] = combo
            combo.currentIndexChanged.connect(
                lambda index, source=source: self._save_audio_device(source, index)
            )
        echo_hint = (
            "Removes the call audio your microphone picks up from speakers, so it isn't transcribed "
            "as You. Automatic turns it on for speakers and off for headphones and headsets, which "
            "don't echo, using the type each device reports to Windows. It adapts during the first "
            "30 seconds or so of call audio after Que launches (short echoes can slip through in "
            "this time). When echo cancellation is enabled with speakers, words you say while "
            "talking over the computer audio may get cut."
        )
        echo_title = QLabel("Echo cancellation")
        self.echo_combo = _SettingsComboBox()
        self.echo_combo.setAccessibleName("Echo cancellation")
        self.echo_combo.setAccessibleDescription(echo_hint)
        self.echo_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.echo_combo.setMinimumContentsLength(16)
        for label, mode in (
            ("Always off", "off"),
            ("Automatic", "auto"),
            ("Always on", "on"),
        ):
            self.echo_combo.addItem(label, mode)
        self.echo_combo.setCurrentIndex(
            self.echo_combo.findData(self.settings_store.echo_cancellation())
        )
        echo_title.setBuddy(self.echo_combo)
        echo_description = QLabel(echo_hint)
        echo_description.setWordWrap(True)
        group = QVBoxLayout()
        group.setSpacing(4)
        group.addWidget(echo_title)
        group.addWidget(self.echo_combo)
        group.addWidget(echo_description)
        layout.addLayout(group)
        self.echo_combo.currentIndexChanged.connect(self._save_echo_cancellation)
        hint_label = QLabel(
            "Changes apply the next time you start recording or Que starts reading."
        )
        hint_label.setWordWrap(True)
        layout.addWidget(hint_label)
        self.audio_refresh = QPushButton("Refresh devices")
        self.audio_refresh.clicked.connect(self._refresh_audio_devices)
        layout.addWidget(self.audio_refresh, alignment=Qt.AlignmentFlag.AlignLeft)
        self.audio_status = QLabel()
        self.audio_status.setWordWrap(True)
        self.audio_status.setAccessibleName("Audio device status")
        self.audio_status.hide()
        layout.addWidget(self.audio_status)
        layout.addStretch(1)
        self.transcriber.audio_devices_loaded.connect(self._on_audio_devices_loaded)

    def _on_settings_tab_changed(self, index: int) -> None:
        """Cancel link removal, refresh Audio devices and let Config show its own status.

        Args:
            index (int): The selected settings tab.
        """
        self._clear_resume_detail_removal()
        self.save_status.setVisible(index != self.config_tab_index)
        if index == self.audio_tab_index:
            self._refresh_audio_devices()

    def _refresh_audio_devices(self) -> None:
        """Refresh the source list once and show progress inline."""
        if not self.audio_refresh.isEnabled():
            return
        self.audio_refresh.setEnabled(False)
        for combo in self.audio_combos.values():
            combo.setEnabled(False)
        self.audio_status.setText("Looking for audio devices…")
        self.audio_status.show()
        self.transcriber.refresh_audio_devices()

    def _on_audio_devices_loaded(
        self, devices: dict[str, list[str]], error: str
    ) -> None:
        """Display available choices while keeping disconnected preferences visible.

        Args:
            devices (dict[str, list[str]]): The WASAPI device names by source.
            error (str): The refresh error, or an empty string on success.
        """
        if not error:
            self.audio_devices = devices
        duplicate_names = False
        for source, combo in self.audio_combos.items():
            counts = Counter(self.audio_devices.get(source, ()))
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItem("Windows default", "")
                for name, count in sorted(
                    counts.items(), key=lambda item: item[0].casefold()
                ):
                    if count > 1:
                        duplicate_names = True
                        continue
                    combo.addItem(
                        name.removesuffix(" [Loopback]") if source == "them" else name,
                        name,
                    )
                saved = self.settings_store.audio_device(source)
                index = combo.findData(saved)
                if index < 0:
                    label = (
                        saved.removesuffix(" [Loopback]") if source == "them" else saved
                    )
                    combo.addItem(f"{label} (unavailable)", saved)
                    index = combo.count() - 1
                    model = combo.model()
                    assert isinstance(model, QStandardItemModel)
                    item = model.item(index)
                    assert item is not None
                    item.setEnabled(False)
                combo.setCurrentIndex(index)
            combo.setEnabled(True)
        if not error and duplicate_names:
            error = "Some devices share a name. Give them unique names in Windows Sound settings, then refresh."
        elif not error and not any(self.audio_devices.values()):
            error = "No audio devices found. Connect a device and refresh."
        self.audio_status.setText(error)
        self.audio_status.setVisible(bool(error))
        self.audio_refresh.setEnabled(True)

    def _save_audio_device(self, source: str, index: int) -> None:
        """Save one selection and restore the previous choice if the write fails.

        Args:
            source (str): The transcript source whose selection changed.
            index (int): The selected row in that source's device list.
        """
        combo = self.audio_combos[source]
        name = combo.itemData(index)
        saved = self.settings_store.audio_device(source)
        if not isinstance(name, str) or name == saved:
            return
        try:
            self.settings_store.save_audio_device(source, name)
        except OSError:
            with QSignalBlocker(combo):
                combo.setCurrentIndex(combo.findData(saved))
            self.save_status.setText(
                "The audio device could not be saved. Check that Que's data folder is writable."
            )
            return
        self.save_status.setText("Changes saved automatically.")

    def _save_echo_cancellation(self, index: int) -> None:
        """Save the echo cancellation mode and restore the previous one if the write fails.

        Args:
            index (int): The selected row.
        """
        saved = self.settings_store.echo_cancellation()
        try:
            self.settings_store.save_echo_cancellation(
                str(self.echo_combo.itemData(index))
            )
        except OSError:
            with QSignalBlocker(self.echo_combo):
                self.echo_combo.setCurrentIndex(self.echo_combo.findData(saved))
            self.save_status.setText(
                "Echo cancellation could not be saved. Check that Que's data folder is writable."
            )
            return
        self.save_status.setText("Changes saved automatically.")

    def _add_tab(self, name: str) -> QVBoxLayout:
        """Add a tab whose contents scroll independently below the tab bar.

        Args:
            name (str): The tab label.

        Returns:
            QVBoxLayout: The layout to fill with the tab's settings.
        """
        content = QWidget()
        tab_layout = QVBoxLayout(content)
        tab_layout.setContentsMargins(22, 14, 22, 8)
        tab_layout.setSpacing(12)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        # Styled on the bar itself so combo popups inside settings keep their own look
        scrollbar = scroll.verticalScrollBar()
        assert scrollbar is not None
        scrollbar.setStyleSheet(SCROLLBAR_STYLE)
        scroll.setWidget(content)
        self.tab_pages.addWidget(scroll)
        self.tab_bar.addTab(name)
        return tab_layout

    def _add_toggle(self, layout: QVBoxLayout, checkbox: QCheckBox, hint: str) -> None:
        """Add a checkbox with its explanation grouped closely below it.

        Args:
            layout (QVBoxLayout): The tab layout to add the setting to.
            checkbox (QCheckBox): The checkbox that toggles the setting.
            hint (str): What the setting does, with an `{action}` marker for each shortcut's keys.
        """
        group = QVBoxLayout()
        group.setSpacing(4)
        group.addWidget(checkbox)
        hint_label = QLabel()
        hint_label.setWordWrap(True)
        group.addWidget(hint_label)
        for show in (hint_label.setText, checkbox.setAccessibleDescription):
            self._name_hotkeys(show, hint)
        layout.addLayout(group)

    def _name_hotkeys(self, show: Callable[[str], None], text: str) -> None:
        """Show text that names shortcut keys, now and whenever they change.

        Args:
            show (Callable[[str], None]): Displays the text, such as a label's `setText`.
            text (str): The text, with an `{action}` marker for each shortcut's keys.
        """
        self.hotkey_texts.append((show, text))
        show(fill(text, **hotkey_texts(self.settings_store.hotkeys())))

    def _on_hotkeys_saved(self, hotkeys: dict[str, tuple[int, int]]) -> None:
        """Name the new keys everywhere on the page.

        Args:
            hotkeys (dict[str, tuple[int, int]]): The modifier mask and virtual key per action.
        """
        texts = hotkey_texts(hotkeys)
        for show, text in self.hotkey_texts:
            show(fill(text, **texts))

    def _select_provider(self, provider: str) -> None:
        """Retain draft defaults when switching the provider toggle.

        Args:
            provider (str): The provider selected in the form.
        """
        if self.provider == provider:
            return
        self.restoring_config = False
        if self.models:
            self.drafts[self.provider] = (
                str(self.model_combo.currentData()),
                str(self.effort_combo.currentData()),
            )
        self.provider = provider
        self.models = ()
        self.gemini_button.setChecked(provider == "gemini")
        self.claude_button.setChecked(provider == "claude")
        self._update_provider()

    def _update_provider(self) -> None:
        """Show only the selected provider's connection fields and capabilities."""
        gemini = self.provider == "gemini"
        self.key_panel.setVisible(gemini)
        self.directory_panel.setVisible(not gemini)
        self.test_button.setVisible(gemini)
        self.refresh_button.setText("Refresh models" if gemini else "Check connection")
        self.connection_hint.setText(
            "Connect with a key from Google AI Studio."
            if gemini
            else "Requires Claude Pro and Claude Code Terminal. Sign in there with claude auth login, then check the connection."
        )
        self._refresh(False)

    def _choose_directory(self) -> None:
        """Ask for a new default directory."""
        directory = choose_directory(
            self, self.directory_input.text() or str(Path.home())
        )
        if directory:
            self._save_directory(directory)

    def _save_directory(self, directory: str) -> None:
        """Save the default directory and apply it to the current session.

        Args:
            directory (str): The directory, or an empty string for no directory.
        """
        try:
            self.settings_store.save_claude_directory(directory)
        except OSError:
            self.save_status.setText(
                "The directory could not be saved. Check that Que's data folder is writable."
            )
            return
        self._show_directory(directory)
        self.save_status.setText("Changes saved automatically.")
        self.directory_saved.emit(directory)

    def _show_directory(self, directory: str) -> None:
        """Display the default directory and offer to clear it only when one is set.

        Args:
            directory (str): The directory, or an empty string for no directory.
        """
        self.directory_input.setText(directory)
        self.no_directory_button.setEnabled(bool(directory))

    def _upload_document(self, kind: str) -> None:
        """Ask for a document and save its text as context for new chats.

        Args:
            kind (str): The document kind from CONTEXT_DOCUMENTS.
        """
        filename = choose_file(
            self,
            f"Choose your {CONTEXT_DOCUMENTS[kind].lower()}",
            str(Path.home()),
            "Documents (*.pdf *.docx *.txt *.md)",
        )
        if not filename:
            return
        path = Path(filename)
        try:
            text = extract_text(path)
        except ValueError as error:
            self.save_status.setText(str(error))
            return
        self._save_document(kind, path.name, text)

    def _save_document(self, kind: str, name: str, text: str) -> None:
        """Save a document's text, or remove the document when the text is empty.

        Args:
            kind (str): The document kind from CONTEXT_DOCUMENTS.
            name (str): The original file name to display.
            text (str): The extracted document text.
        """
        try:
            self.settings_store.save_context_document(kind, name, text)
        except OSError:
            self.save_status.setText(
                f"The {CONTEXT_DOCUMENTS[kind].lower()} could not be saved. Check that Que's data folder is writable."
            )
            return
        self._show_documents()
        self.save_status.setText(
            "Changes saved automatically. They apply to new chats."
        )

    def _save_context_text(self) -> bool:
        """Save the typed instruction and job details where they differ from the saved ones.

        Returns:
            bool: True if both fields are up to date.
        """
        self.context_text_timer.stop()
        saved = True
        for name, text_input, current, save in (
            (
                "instruction",
                self.instruction_input,
                self.settings_store.instruction,
                self.settings_store.save_instruction,
            ),
            (
                "job details",
                self.job_details_input,
                self.settings_store.job_details,
                self.settings_store.save_job_details,
            ),
        ):
            text = text_input.toPlainText().strip()
            if text == current():
                continue
            try:
                save(text)
            except OSError:
                self.save_status.setText(
                    f"The {name} could not be saved. Check that Que's data folder is writable."
                )
                saved = False
                continue
            if saved:  # Keeps an earlier field's failure message visible
                self.save_status.setText(
                    "Changes saved automatically. They apply to new chats."
                )
        return saved

    def _show_prompts(self) -> None:
        """Show every saved prompt, replacing edits that were never saved."""
        self.prompts_timer.stop()
        self.prompt_edits.clear()
        for key, text in self.settings_store.prompts().items():
            editor = self.prompt_inputs[key]
            # Leaves the cursor and scroll of unchanged prompts alone
            if editor.toPlainText() != text:
                with QSignalBlocker(editor):
                    editor.setPlainText(text)
            self._mark_prompt(key, False)

    def _on_prompt_edited(self, key: str) -> None:
        """Queue a typed prompt for saving and offer a reset once it differs from the default.

        Args:
            key (str): The edited prompt's key in `PROMPTS`.
        """
        self.prompt_edits.add(key)
        self.prompt_resets[key].setEnabled(
            self.prompt_inputs[key].toPlainText() != PROMPTS[key].default
        )
        self.prompts_timer.start()

    def _reset_prompt(self, key: str) -> None:
        """Restore a prompt's default text and save it at once.

        Args:
            key (str): The prompt's key in `PROMPTS`.
        """
        editor = self.prompt_inputs[key]
        with QSignalBlocker(editor):
            editor.setPlainText(PROMPTS[key].default)
        self.prompt_edits.add(key)
        self._save_prompts()

    def _save_prompts(self) -> bool:
        """Save typed prompts that keep their markers, and mark the ones that don't.

        Returns:
            bool: False if a prompt could not be written to disk.
        """
        self.prompts_timer.stop()
        saved = True
        capture_changed = False
        for key in list(self.prompt_edits):
            text = self.prompt_inputs[key].toPlainText()
            missing = missing_markers(key, text)
            invalid = not text.strip() or bool(missing)
            self._mark_prompt(key, invalid)
            self.prompt_edits.discard(key)
            label = PROMPTS[key].label
            if invalid:
                self.save_status.setText(
                    f"The {label} prompt wasn't saved. Put back {' and '.join(missing)} so Que can fill it in."
                    if missing
                    else f"The {label} prompt wasn't saved because it's empty. Type a prompt or reset it to the default."
                )
                continue
            if text == self.settings_store.prompts()[key]:
                continue
            try:
                self.settings_store.save_prompt(key, text)
            except OSError:
                self.prompt_edits.add(key)  # Retried on the next edit, hide or backup
                self.save_status.setText(
                    f"The {label} prompt could not be saved. Check that Que's data folder is writable."
                )
                saved = False
                continue
            self.save_status.setText("Changes saved automatically.")
            capture_changed |= key in CAPTURE_PROMPTS
        if capture_changed:
            self.extraction_saved.emit()
        return saved

    def _mark_prompt(self, key: str, invalid: bool) -> None:
        """Show whether a prompt's edit was refused, and offer a reset when it differs from the default.

        Args:
            key (str): The prompt's key in `PROMPTS`.
            invalid (bool): Whether the edit lacks text or a marker, so it was not saved.
        """
        editor = self.prompt_inputs[key]
        self.prompt_resets[key].setEnabled(editor.toPlainText() != PROMPTS[key].default)
        editor.setProperty("missing", invalid)
        style = editor.style()
        assert style is not None
        style.unpolish(editor)
        style.polish(editor)

    def _show_job_details_count(self) -> None:
        """Show how many words the job details hold, hiding the count when they are empty."""
        words = len(self.job_details_input.toPlainText().split())
        self.job_details_count.setText(f"{words:,} word{'' if words == 1 else 's'}")
        self.job_details_count.setVisible(bool(words))

    def _show_documents(self) -> None:
        """Display each saved document's name and size, and offer removal only when saved."""
        documents = self.settings_store.context_documents()
        for kind, document_name in self.document_names.items():
            name, text = documents.get(kind, ("", ""))
            document_name.setText(
                f"{name} · {len(text.split()):,} words" if text else ""
            )
            self.document_remove_buttons[kind].setEnabled(bool(text))

    def _link_resume_detail(self, folder: bool) -> None:
        """Ask for a file or folder that explains a resume item, then link it and focus its name.

        Args:
            folder (bool): Whether to link a folder instead of a file.
        """
        details = self._resume_details()
        current = str(Path(details[-1][1]).parent) if details else str(Path.home())
        if folder:
            path = choose_directory(
                self, current, "Choose the folder behind a resume item"
            )
        else:
            path = choose_file(
                self,
                "Choose notes about a resume item",
                current,
                "Documents (*.pdf *.docx *.txt *.md)",
            )
            if path:
                try:
                    extract_text(Path(path))
                except ValueError as error:
                    self.save_status.setText(str(error))
                    return
        if not path:
            return
        source = Path(path)
        name = source.name if folder else source.stem
        skipped = self.settings_store.source_skipped()
        if folder and path not in skipped:
            # New folders start unsent so linking one never grows every chat's background unasked
            try:
                self.settings_store.save_source_skipped([*skipped, path])
            except OSError:
                self.save_status.setText(
                    "The linked folder setting could not be saved. Check that Que's data folder is writable."
                )
                return
        if not self._save_resume_details([*details, (name, path)]):
            return
        if folder:
            model, effort = self._fact_sheet_model()
            self.resume_facts.refresh(
                [(name, path)],
                model,
                effort,
                request=self.settings_store.prompts()["fact_sheet_request"],
            )
            self._show_fact_sheets()
        name_input = self.detail_rows[-1][0]
        name_input.setFocus()
        name_input.select_from_start()

    def _save_detail_names(self) -> bool:
        """Save typed resume item names when they differ from the saved ones."""
        self.details_timer.stop()
        details = self._resume_details()
        if details != self.settings_store.resume_details():
            return self._save_resume_details(details, False)
        return True

    def _save_resume_details(
        self, details: list[tuple[str, str]], rebuild: bool = True
    ) -> bool:
        """Save the resume detail links and show them.

        Args:
            details (list[tuple[str, str]]): The item name and file or folder path of each link.
            rebuild (bool): Whether the links were added or removed, so their rows must be rebuilt.

        Returns:
            bool: Whether the links were saved.
        """
        self.details_timer.stop()
        try:
            self.settings_store.save_resume_details(details)
        except OSError:
            self.save_status.setText(
                "The resume details could not be saved. Check that Que's data folder is writable."
            )
            return False
        if rebuild:
            self._show_resume_details()
            self._show_fact_sheets()
        self.save_status.setText(
            "Changes saved automatically. They apply to new chats."
        )
        return True

    def _write_selected_fact_sheets(self) -> None:
        """Have Claude write, or rewrite, the fact sheets of the selected linked folders."""
        selected = [
            (name, path)
            for name, path in self.settings_store.resume_details()
            if path in self.fact_marks and self.fact_marks[path][0].isChecked()
        ]
        model, effort = self._fact_sheet_model()
        self.resume_facts.refresh(
            selected,
            model,
            effort,
            rewrite=True,
            request=self.settings_store.prompts()["fact_sheet_request"],
        )
        for checkbox, _dot in self.fact_marks.values():
            with QSignalBlocker(checkbox):
                checkbox.setChecked(False)
        self._show_fact_sheets()

    def _toggle_fact_selection(self) -> None:
        """Select or clear every linked folder whose fact sheet is not being written."""
        boxes = [box for box, _dot in self.fact_marks.values() if box.isEnabled()]
        checked = not all(box.isChecked() for box in boxes)
        for box in boxes:
            with QSignalBlocker(box):
                box.setChecked(checked)
        self._update_fact_selection()

    def _update_fact_selection(self) -> None:
        """Enable writing only when a folder is selected, and name the selection toggle."""
        boxes = [box for box, _dot in self.fact_marks.values() if box.isEnabled()]
        count = sum(box.isChecked() for box in boxes)
        self.fact_sheets_button.setEnabled(count > 0)
        self.fact_select_button.setEnabled(bool(boxes))
        self.fact_select_button.setText(
            "Clear selection" if boxes and count == len(boxes) else "Select all"
        )

    def _show_fact_sheets(self) -> None:
        """Show each linked folder's fact sheet state and how many are up to date."""
        for path, (checkbox, dot) in self.fact_marks.items():
            state, failure = self.resume_facts.state(Path(path))
            glyph, color, description = {
                "current": ("\u25cf", qss(SUCCESS_COLOR), "Fact sheet is up to date"),
                "outdated": (
                    "\u25cf",
                    qss(WARNING_COLOR),
                    "Fact sheet was written before the folder last changed",
                ),
                "none": ("\u25cb", qss(PRIMARY_COLOR, 150), "No fact sheet yet"),
                "writing": (
                    "\u25cc",
                    qss(PRIMARY_COLOR, 150),
                    "Writing fact sheet\u2026",
                ),
                "failed": (
                    "\u25cf",
                    qss(DANGER_COLOR),
                    f"Last write failed: {failure}",
                ),
            }[state]
            dot.setText(f"<span style='color: {color};'>{glyph}</span>")
            dot.setToolTip(description)
            dot.setAccessibleDescription(description)
            if state == "writing":
                with QSignalBlocker(checkbox):
                    checkbox.setChecked(False)
            checkbox.setEnabled(state != "writing")
        current, total, writing, error = self.resume_facts.status(
            self.settings_store.resume_details()
        )
        if not total:
            text = ""
        elif writing:
            text = (
                f"Writing fact sheets… {current} of {total} linked folders are ready."
            )
        else:
            text = f"Fact sheets: {current} of {total} linked folders are up to date."
            if error:
                text += f" The last one failed: {error}"
        self.fact_sheets_status.setText(text)
        self.fact_sheets_status.setVisible(bool(text))
        self.fact_sheets_button.setVisible(bool(total))
        self.fact_select_button.setVisible(bool(total))
        self._update_fact_selection()

    def _resume_details(self) -> list[tuple[str, str]]:
        """Return the resume detail links as currently shown, including unsaved name edits.

        Returns:
            list[tuple[str, str]]: The item name and file or folder path of each link.
        """
        return [
            (name_input.text().strip(), path) for name_input, path in self.detail_rows
        ]

    def _show_resume_details(self) -> None:
        """Rebuild one row per saved link, flagging files and folders that no longer exist."""
        details = self.settings_store.resume_details()
        layout = [
            (path, Path(path).is_dir(), Path(path).exists()) for _name, path in details
        ]
        # Rebuilding dozens of widgets made Settings slow to open, so unchanged rows are kept
        if layout == self.detail_layout and self._resume_details() == details:
            for checkbox, _dot in self.fact_marks.values():
                with QSignalBlocker(checkbox):
                    checkbox.setChecked(False)
            self._show_sources()
            return
        self._clear_resume_detail_removal()
        self.detail_layout = layout
        while (item := self.details_list.takeAt(0)) is not None:
            if (widget := item.widget()) is not None:
                widget.setEnabled(False)
                widget.deleteLater()
        self.detail_rows = []
        self.fact_marks = {}
        self.source_marks = {}
        self.source_column = []
        for index, ((name, path), (_path, is_dir, exists)) in enumerate(
            zip(details, layout, strict=True)
        ):
            source = Path(path)
            kind = "folder" if is_dir else "file"
            checkbox = QCheckBox()
            checkbox.setAccessibleName(f"Select {source.name} for a fact sheet")
            checkbox.toggled.connect(self._update_fact_selection)
            dot = QLabel()
            dot.setTextFormat(Qt.TextFormat.RichText)
            dot.setAccessibleName(f"Fact sheet for {source.name}")
            source_mark = QCheckBox()
            source_mark.setAccessibleName(f"Send the files in {source.name}")
            source_mark.toggled.connect(self._save_source_skipped)
            for mark in (checkbox, dot, source_mark):
                # Files have no fact sheet; their hidden marks keep the name fields aligned
                policy = mark.sizePolicy()
                policy.setRetainSizeWhenHidden(True)
                mark.setSizePolicy(policy)
                if kind != "folder":
                    # Only hide: showing a widget before it joins the row opens it as its own window
                    mark.hide()
            self.source_column.append(source_mark)
            if kind == "folder":
                self.fact_marks[path] = (checkbox, dot)
                self.source_marks[path] = source_mark
            name_input = _ResumeDetailNameEdit(name)
            name_input.setPlaceholderText("Resume item, e.g., Que overlay")
            name_input.setAccessibleName(f"Resume item linked to {source.name}")
            name_input.textChanged.connect(self.details_timer.start)
            path_input = QLineEdit(path)
            path_input.setReadOnly(True)
            path_input.setCursorPosition(0)
            path_input.setAccessibleName(f"Linked {kind}")
            path_input.setToolTip(path)
            if not exists:
                path_input.setProperty("missing", True)
                path_input.setToolTip(
                    f"{path} no longer exists. Remove this link, then link the file or folder again."
                )
            path_input.setAccessibleDescription(path_input.toolTip())
            remove_button = QPushButton("Remove")
            remove_button.setAccessibleName(f"Remove link to {source.name}")
            remove_button.clicked.connect(
                lambda _checked, button=remove_button, index=index: (
                    self._confirm_resume_detail_removal(button, index)
                )
            )
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.addWidget(checkbox)
            row_layout.addWidget(dot)
            row_layout.addWidget(name_input, 2)
            row_layout.addWidget(path_input, 3)
            row_layout.addWidget(remove_button)
            row_layout.addWidget(source_mark)
            self.details_list.addWidget(row)
            self.detail_rows.append((name_input, path))
        self._show_sources()

    def _show_sources(self) -> None:
        """Show each linked folder's source size, whether it is sent and the total sent."""
        skipped = self.settings_store.source_skipped()
        plan = plan_sources(list(self.source_marks), skipped)
        for path, mark in self.source_marks.items():
            tokens, fits = plan.get(path, (0, False))
            with QSignalBlocker(mark):
                mark.setChecked(path not in skipped)
            mark.setText(f"{_format_tokens(tokens)} tok")
            if path in skipped:
                description = "Not sent; uses its fact sheet"
            elif fits:
                description = "Sent with each new chat"
            else:
                description = "No text files to send"
            mark.setToolTip(description)
            mark.setAccessibleDescription(description)
        # One width for every row's mark so the fields and Remove buttons line up
        width = max(
            (mark.sizeHint().width() for mark in self.source_marks.values()), default=0
        )
        for mark in self.source_column:
            mark.setFixedWidth(width)
        sent = [tokens for tokens, fits in plan.values() if fits]
        text = (
            f"Source files: {len(sent)} of {len(self.source_marks)} linked folders sent, {_format_tokens(sum(sent))} tokens."
            if self.source_marks
            else ""
        )
        self.sources_status.setText(text)
        self.sources_status.setVisible(bool(text))

    def _save_source_skipped(self) -> None:
        """Save which linked folders send their files, from their checkboxes."""
        linked = set(self.source_marks)
        skipped = [
            path for path in self.settings_store.source_skipped() if path not in linked
        ] + [path for path, mark in self.source_marks.items() if not mark.isChecked()]
        try:
            self.settings_store.save_source_skipped(skipped)
        except OSError:
            self.save_status.setText(
                "The linked folder setting could not be saved. Check that Que's data folder is writable."
            )
        else:
            self.save_status.setText(
                "Changes saved automatically. They apply to new chats."
            )
        self._show_sources()

    def _confirm_resume_detail_removal(self, button: QPushButton, index: int) -> None:
        """Ask for confirmation on the first click and remove the link on the second.

        Args:
            button (QPushButton): The link's Remove button.
            index (int): The link's row index.
        """
        confirmed = self.armed_detail_remove is button
        self._clear_resume_detail_removal()
        if not confirmed:
            self.armed_detail_remove = button
            button.setText("Click again to remove")
            button.setAccessibleDescription("Activate again to remove this link.")
            set_armed(button, True)
            return
        details = self._resume_details()
        del details[index]
        self._save_resume_details(details)

    def _clear_resume_detail_removal(self) -> None:
        """Return the pending Remove button to its normal state."""
        button = self.armed_detail_remove
        if button is not None:
            self.armed_detail_remove = None
            button.setText("Remove")
            button.setAccessibleDescription("")
            set_armed(button, False)

    def _show_screenshots_size(self) -> None:
        """Display the storage used by stored screenshots and reset the delete button."""
        size = self.chat_history.screenshots_size()
        self.screenshots_size_label.setText(f"Screenshots use {_format_size(size)}.")
        self._set_screenshots_armed(False)
        self.delete_screenshots_button.setEnabled(size > 0)

    def _delete_screenshots(self) -> None:
        """Ask for confirmation on the first click and delete every stored screenshot on the second."""
        if not self.screenshots_armed:
            self._set_screenshots_armed(True)
            return
        if self.chat_history.delete_screenshots():
            self.save_status.setText("Deleted all screenshots.")
        else:
            self.save_status.setText(
                "Some screenshots could not be deleted. Check that Que's data folder is writable."
            )
        self._show_screenshots_size()

    def _set_screenshots_armed(self, armed: bool) -> None:
        """Show the delete button in its confirming or normal state.

        Args:
            armed (bool): Whether the next click deletes every stored screenshot.
        """
        self.screenshots_armed = armed
        button = self.delete_screenshots_button
        button.setText(
            "Click again to delete permanently" if armed else "Delete all screenshots"
        )
        button.setToolTip(
            "This can't be undone. Switch tabs to cancel." if armed else ""
        )
        set_armed(button, armed)

    def _select_whisper(self, model: str) -> None:
        """Show a transcription model as selected without saving it.

        Args:
            model (str): The transcription model name.
        """
        self.whisper_combo.blockSignals(True)
        self.whisper_combo.setCurrentIndex(max(0, self.whisper_combo.findData(model)))
        self.whisper_combo.blockSignals(False)
        self._refresh_whisper()

    def _refresh_whisper(self) -> None:
        """Mark downloaded models and offer to download the selected one when missing."""
        downloaded = self.transcriber.downloaded_models()
        for index, model in enumerate(WHISPER_MODELS):
            self.whisper_combo.setItemText(
                index,
                f"{WHISPER_LABELS[model]} · downloaded"
                if model in downloaded
                else WHISPER_LABELS[model],
            )
        selected = self.whisper_combo.currentData() in downloaded
        downloading = bool(self.transcriber.downloading)
        self.download_button.setEnabled(not selected and not downloading)
        self.download_button.setText(
            "Downloading…" if downloading else "Downloaded" if selected else "Download"
        )

    def _on_whisper_changed(self, index: int) -> None:
        """Save a downloaded model, or explain that the selected model must be downloaded.

        Args:
            index (int): The selected model index.
        """
        model = str(self.whisper_combo.itemData(index))
        self._refresh_whisper()
        if model in self.transcriber.downloaded_models():
            self._save_whisper_model(model)
            if not self.transcriber.downloading:
                self.download_status.hide()
            return
        if self.transcriber.downloading:
            return
        active = self.transcriber.active_model()
        self._show_download_status(
            f"Download this model to use it. Recording uses the {active} model until then."
            if active
            else "Download this model to start transcribing."
        )

    def _download_whisper(self) -> None:
        """Start downloading the selected model."""
        self.keep_voice_preference = False
        model = str(self.whisper_combo.currentData())
        self.transcriber.download(model)
        self.download_status.hide()
        self._refresh_whisper()

    def _on_whisper_downloaded(self, model: str, error: str) -> None:
        """Report a finished download and select the new model for transcription.

        Args:
            model (str): The transcription model name.
            error (str): The download error, or an empty string on success.
        """
        if error:
            self._show_download_status(
                f"Could not download the {model} model. Check your internet connection and try again. ({error})"
            )
        elif self.keep_voice_preference:
            self._show_download_status(f"Downloaded the {model} model.")
        else:
            try:
                self.settings_store.save_whisper_model(model)
            except OSError:
                self._show_download_status(
                    f"Downloaded the {model} model, but it could not be selected. Check that Que's data folder is writable."
                )
            else:
                self._show_download_status(
                    f"Downloaded the {model} model and selected it for transcription."
                )
                self._select_whisper(model)
        self._refresh_whisper()

    def _show_download_status(self, text: str) -> None:
        """Show download progress or results below the transcription settings.

        Args:
            text (str): The status to show.
        """
        self.download_status.setText(text)
        self.download_status.show()

    def _refresh_voice_buttons(self) -> None:
        """Keep the download and sample buttons in sync with the cache and worker."""
        downloading = self.speaker.downloading
        downloaded = self.speaker.model_downloaded()
        self.voice_download_button.setEnabled(not downloading and not downloaded)
        self.voice_test_button.setEnabled(downloaded and not downloading)
        self.voice_download_button.setText(
            "Downloading…"
            if downloading
            else "Downloaded"
            if downloaded
            else "Download"
        )
        self.voice_combo.setItemText(
            0, f"{SPEECH_LABEL} · downloaded" if downloaded else SPEECH_LABEL
        )

    def _download_voice(self) -> None:
        """Start downloading the speech model."""
        self.speaker.download()
        self.voice_download_status.hide()
        self._refresh_voice_buttons()

    def _on_voice_downloaded(self, error: str) -> None:
        """Report the speech model download result.

        Args:
            error (str): The download error, or an empty string on success.
        """
        self.voice_download_status.setText(
            f"Could not download Que's voice. Check your internet connection and try again. ({error})"
            if error
            else "Downloaded Que's voice."
        )
        self.voice_download_status.show()
        self._refresh_voice_buttons()

    def _refresh_speech_volume(self) -> None:
        """Restore the slider and percentage from the saved volume."""
        volume = self.settings_store.speech_volume()
        with QSignalBlocker(self.speech_volume_slider):
            self.speech_volume_slider.setValue(volume)
        self._show_speech_volume_value(volume)

    def _show_speech_volume_value(self, volume: int) -> None:
        """Show the slider's current percentage.

        Args:
            volume (int): The selected playback volume.
        """
        self.speech_volume_value.setText(f"{volume}%")

    def _save_speech_volume(self, volume: int) -> None:
        """Save the volume selection or restore the previous value on failure.

        Args:
            volume (int): The selected playback volume.
        """
        try:
            self.settings_store.save_speech_volume(volume)
        except OSError:
            self._refresh_speech_volume()
            self.save_status.setText(
                "The speech volume could not be saved. Check that Que's data folder is writable."
            )
            return
        self._show_speech_volume_value(volume)
        self.save_status.setText("Changes saved automatically.")

    def _refresh_speech_speed(self) -> None:
        """Restore the slider and multiplier from the saved speed."""
        speed = self.settings_store.speech_speed()
        with QSignalBlocker(self.speech_speed_slider):
            self.speech_speed_slider.setValue(speed)
        self._show_speech_speed_value(speed)

    def _show_speech_speed_value(self, speed: int) -> None:
        """Show the slider's speed multiplier.

        Args:
            speed (int): The selected speed as a percentage.
        """
        self.speech_speed_value.setText(f"{speed / 100:.2f}×")

    def _save_speech_speed(self, speed: int) -> None:
        """Save the speed selection or restore the previous value on failure.

        Args:
            speed (int): The selected speed as a percentage.
        """
        try:
            self.settings_store.save_speech_speed(speed)
        except OSError:
            self._refresh_speech_speed()
            self.save_status.setText(
                "The speech speed could not be saved. Check that Que's data folder is writable."
            )
            return
        self._show_speech_speed_value(speed)
        self.save_status.setText("Changes saved automatically.")

    def _save_whisper_model(self, model: str) -> None:
        """Save the chosen transcription model.

        Args:
            model (str): The transcription model name.
        """
        try:
            self.settings_store.save_whisper_model(model)
        except OSError:
            self.save_status.setText(
                "The transcription model could not be saved. Check that Que's data folder is writable."
            )
            return
        self.save_status.setText("Changes saved automatically.")

    def _save_toggle(
        self,
        save: Callable[[bool], None],
        saved: pyqtBoundSignal,
        name: str,
        enabled: bool,
    ) -> None:
        """Save and apply an on/off setting.

        Args:
            save (Callable[[bool], None]): The settings store method that saves the value.
            saved (pyqtBoundSignal): The signal that applies the saved value.
            name (str): The setting's name for the error message.
            enabled (bool): Whether the setting is on.
        """
        try:
            save(enabled)
        except OSError:
            self.save_status.setText(
                f"The {name} setting could not be saved. Check that Que's data folder is writable."
            )
            return
        self.save_status.setText("Changes saved automatically.")
        saved.emit(enabled)

    def _on_key_changed(self, _text: str) -> None:
        """Validate a new key automatically after a short typing pause."""
        self.restoring_config = False
        self.revision = -1
        self._set_loading(False)
        self._clear_models()
        self.status.setText("Waiting to check the new key…")
        self.save_status.setText(
            "Your saved settings stay active until this key is verified."
        )
        self.key_timer.start()

    def _toggle_key(self, visible: bool) -> None:
        """Reveal or mask the API key on explicit request.

        Args:
            visible (bool): Whether to reveal the credential.
        """
        self.key_input.setEchoMode(
            QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        )
        self.show_key.setText("Hide" if visible else "Show")

    def _refresh(self, test_generation: bool) -> None:
        """Check the captured provider and credential in a background worker.

        Args:
            test_generation (bool): Whether to send a Gemini test request.
        """
        self.key_timer.stop()
        if self.models:
            self.drafts[self.provider] = (
                str(self.model_combo.currentData()),
                str(self.effort_combo.currentData()),
            )
        self._clear_models()
        if self.provider == "gemini" and not self.key_input.text().strip():
            self.revision = -1
            self._set_loading(False)
            self.status.setText("Paste a Gemini API key to get started.")
            return
        self._set_loading(True)
        self.save_status.setText(
            "Changes will apply automatically when the connection is verified."
        )
        self.status.setText(
            "Testing key…"
            if test_generation
            else "Checking connection and loading models…"
        )
        self.revision = self.catalog.refresh(
            self.provider, self.key_input.text().strip(), test_generation
        )

    def _clear_models(self) -> None:
        """Remove stale choices until the selected provider is verified."""
        self.models = ()
        self.model_combo.clear()
        self.effort_combo.clear()
        self.model_combo.setPlaceholderText("Connect to load models")
        self.effort_combo.setPlaceholderText("Select a model first")
        self.model_combo.setEnabled(False)
        self.effort_combo.setEnabled(False)
        for preset_model, preset_effort in self.preset_rows:
            for combo in (preset_model, preset_effort):
                combo.blockSignals(True)
                combo.clear()
                combo.blockSignals(False)
                combo.setEnabled(False)
            preset_model.setPlaceholderText("Connect to load models")
            preset_effort.setPlaceholderText("Select a model first")

    def _set_loading(self, loading: bool) -> None:
        """Prevent duplicate checks while leaving provider switching available.

        Args:
            loading (bool): Whether a connection check is running.
        """
        self.loading = loading
        self.refresh_button.setEnabled(not loading)
        self.test_button.setEnabled(not loading)

    def _on_loaded(self, revision: int, result: ProviderResult) -> None:
        """Display only the latest connection check and restore valid defaults.

        Args:
            revision (int): The completed check identifier.
            result (ProviderResult): The provider catalog and status.
        """
        if revision != self.revision or result.provider != self.provider:
            return
        self._set_loading(False)
        self.models = result.models
        self.status.setText(result.status)
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for model in self.models:
            self.model_combo.addItem(model.display_name, model.model_id)
        default_model, _ = self.drafts[self.provider]
        index = self.model_combo.findData(default_model)
        self.model_combo.setCurrentIndex(max(0, index))
        self.model_combo.blockSignals(False)
        self.model_combo.setEnabled(True)
        self._show_presets()
        self._on_model_changed(
            self.model_combo.currentIndex(), save=not self.restoring_config
        )

    def _on_failed(self, revision: int, error: str) -> None:
        """Show actionable connection failures without exposing stale choices.

        Args:
            revision (int): The completed check identifier.
            error (str): The redacted error message.
        """
        if revision != self.revision:
            return
        self._set_loading(False)
        self.status.setText(error)
        self.save_status.setText(
            "Changes were not applied. Your saved settings are still active."
        )

    def _on_model_changed(self, index: int, *, save: bool = True) -> None:
        """Restrict effort choices to the current model's discovered capabilities.

        Args:
            index (int): The selected model index.
            save (bool): Whether to save the displayed choice as a new default.
        """
        previous = self.effort_combo.currentData() or self.drafts[self.provider][1]
        self.effort_combo.blockSignals(True)
        try:
            self.effort_combo.clear()
            if not 0 <= index < len(self.models):
                return
            for level in self.models[index].effort_levels:
                self.effort_combo.addItem(level.title(), level)
            self.effort_combo.setCurrentIndex(
                max(0, self.effort_combo.findData(previous))
            )
            self.effort_combo.setEnabled(self.effort_combo.count() > 1)
        finally:
            self.effort_combo.blockSignals(False)
        if save:
            self._save()

    def _save(self) -> None:
        """Persist changed, verified settings without interrupting page navigation."""
        if not self.models or self.loading:
            return
        model = self.model_combo.currentData()
        effort = self.effort_combo.currentData()
        if model is None or effort is None:
            return
        saved_key = self.settings_store.gemini_key()
        api_key = (
            self.key_input.text().strip() if self.provider == "gemini" else saved_key
        )
        if (
            self.provider == self.settings_store.provider()
            and (model, effort) == self.settings_store.defaults(self.provider)
            and api_key == saved_key
            and not self.settings_store.error
        ):
            self.save_status.setText("Settings are up to date.")
            return
        try:
            self.settings_store.save(
                self.provider,
                str(model),
                str(effort),
                api_key,
            )
        except Exception:  # noqa: BLE001
            self.save_status.setText(
                "Changes could not be saved. Check that Que's data folder is writable, then refresh to retry."
            )
            return
        self.drafts[self.provider] = (str(model), str(effort))
        self.save_status.setText("Changes saved automatically.")
        if (
            api_key != saved_key
            and self.capture_provider_combo.currentData() == "gemini"
        ):
            self._refresh_capture_models()
        self.saved.emit(ProviderResult(self.provider, self.models, self.status.text()))

    def _show_presets(self) -> None:
        """Show the provider's saved presets, keeping any whose model is no longer offered."""
        presets = self.settings_store.presets(self.provider)
        for (preset_model, preset_effort), (model, effort) in zip(
            self.preset_rows, presets, strict=True
        ):
            preset_model.blockSignals(True)
            preset_model.clear()
            preset_model.addItem("Not set", "")
            for option in self.models:
                preset_model.addItem(option.display_name, option.model_id)
            if preset_model.findData(model) < 0:
                # Kept rather than shown as "Not set", so the shortcut's explanation matches
                preset_model.addItem(f"{model} · unavailable", model)
            preset_model.setCurrentIndex(preset_model.findData(model))
            preset_model.blockSignals(False)
            preset_model.setEnabled(True)
            self._show_preset_efforts(preset_model, preset_effort, effort)

    def _show_preset_efforts(
        self, preset_model: QComboBox, preset_effort: QComboBox, effort: str
    ) -> None:
        """Offer the efforts a preset's model supports, selecting the given one when supported.

        Args:
            preset_model (QComboBox): The preset's model selector.
            preset_effort (QComboBox): The preset's effort selector.
            effort (str): The effort to select.
        """
        model = preset_model.currentData()
        levels = next(
            (
                option.effort_levels
                for option in self.models
                if option.model_id == model
            ),
            (effort,) if model else (),
        )
        preset_effort.blockSignals(True)
        preset_effort.clear()
        for level in levels:
            preset_effort.addItem(level.title(), level)
        preset_effort.setCurrentIndex(max(0, preset_effort.findData(effort)))
        preset_effort.setEnabled(len(levels) > 1)
        preset_effort.blockSignals(False)

    def _on_preset_model_changed(self, row: int) -> None:
        """Restrict a preset's effort choices to its new model, then save the presets.

        Args:
            row (int): The preset's position, from 0.
        """
        preset_model, preset_effort = self.preset_rows[row]
        self._show_preset_efforts(
            preset_model, preset_effort, str(preset_effort.currentData() or "default")
        )
        self._save_presets()

    def _save_presets(self) -> None:
        """Persist changed presets for the provider shown."""
        if not self.models or self.loading:
            return
        presets = [
            (
                str(preset_model.currentData()),
                str(preset_effort.currentData() or "default"),
            )
            for preset_model, preset_effort in self.preset_rows
        ]
        if presets == self.settings_store.presets(self.provider):
            return
        try:
            self.settings_store.save_presets(self.provider, presets)
        except OSError:
            self.save_status.setText(
                "The presets could not be saved. Check that Que's data folder is writable."
            )
            return
        self.save_status.setText("Changes saved automatically.")


class _SettingsComboBox(QComboBox):
    """Exclude native settings popups from Windows screen capture and ignore wheel selection."""

    def wheelEvent(self, event: QWheelEvent | None) -> None:
        """Pass wheel scrolling to the settings page instead of changing the selection.

        Args:
            event (QWheelEvent): The wheel event to forward to the parent.
        """
        if event is not None:
            event.ignore()


class _SettingsSlider(QSlider):
    """Keep scrolling the settings page from changing the slider value."""

    def wheelEvent(self, event: QWheelEvent | None) -> None:
        """Pass the wheel event to the settings page.

        Args:
            event (QWheelEvent): The wheel event to forward to the parent.
        """
        if event is not None:
            event.ignore()


def _format_tokens(tokens: int) -> str:
    """Describe a token count briefly, such as "36K".

    Args:
        tokens (int): The token count.

    Returns:
        str: The count, rounded to thousands from 1,000 up.
    """
    return f"{tokens / 1000:.0f}K" if tokens >= 1000 else str(tokens)


def _format_size(size: int) -> str:
    """Describe a file size in bytes with the largest fitting unit.

    Args:
        size (int): The size in bytes.

    Returns:
        str: The size, such as "12.3 MB".
    """
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


class _ResumeDetailNameEdit(QLineEdit):
    """Show the beginning of a resume detail name when editing ends."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.setCursorPosition(0)

    def select_from_start(self) -> None:
        """Select the entire name with its beginning in view."""
        self.end(False)
        self.home(True)

    def focusOutEvent(self, event: QFocusEvent | None) -> None:
        """Reset horizontal scrolling when leaving the editor.

        Args:
            event (QFocusEvent): The focus event.
        """
        super().focusOutEvent(event)
        if event is not None and event.reason() not in (
            Qt.FocusReason.PopupFocusReason,
            Qt.FocusReason.ActiveWindowFocusReason,
        ):
            self.setCursorPosition(0)


def _fill_efforts(
    combo: QComboBox,
    models: tuple[ModelOption, ...],
    index: int,
    effort: str,
    restore: bool,
) -> None:
    """Fill the verified effort choices for a selected model.

    Args:
        combo (QComboBox): The effort dropdown.
        models (tuple[ModelOption, ...]): The models offered in the paired model dropdown.
        index (int): The selected model index.
        effort (str): The preferred effort.
        restore (bool): Preserve an unavailable saved effort until the user changes it.
    """
    with QSignalBlocker(combo):
        combo.clear()
        combo.setPlaceholderText(
            "Select an effort" if index >= 0 else "Select a model first"
        )
        if 0 <= index < len(models):
            for level in models[index].effort_levels:
                combo.addItem(level.title(), level)
            selection = combo.findData(effort)
            combo.setCurrentIndex(selection if restore else max(0, selection))
        combo.setEnabled(
            combo.count() > 1 or (combo.count() == 1 and combo.currentIndex() == -1)
        )
