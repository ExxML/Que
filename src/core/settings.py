import base64
import json
import os
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import win32crypt  # type: ignore[import-untyped]

from core.capture_evidence import ExtractionSettings
from core.hook_engine import PRESET_COUNT
from core.hotkeys import changed_hotkeys, resolve_hotkeys
from core.prompts import DEFAULT_PROMPTS, PROMPTS, missing_markers
from core.resume_facts import save_sheet, sheet_record

WHISPER_MODELS: tuple[str, ...] = ("parakeet-tdt-0.6b-v2",)  # Transcription models
# Kokoro accepts multipliers from 0.5 to 2.0; store them as whole percentages.
SPEECH_SPEED_MIN = 50
SPEECH_SPEED_MAX = 200
ECHO_CANCELLATION_MODES = (
    "off",
    "auto",
    "on",
)  # Automatic follows the playback device type
CONTEXT_DOCUMENTS: dict[str, str] = {
    "resume": "Resume",
    "cover_letter": "Cover letter",
    "interview_script": "Interview script",
}
CONFIG_GROUPS: dict[str, dict[str, str]] = {
    "AI": {
        "provider": "AI provider",
        "gemini": "Gemini default model and effort",
        "claude": "Claude default model and effort",
        "capture_extraction": "Capture extraction provider, model and effort",
        "prompt_protection": "Prompt injection protection",
        "cache_background": "Cache background across chats",
        "gemini_key": "Gemini API key",
        "claude_directory": "Default Claude directory",
        **{
            f"presets.{provider}.{slot}": f"{provider.title()} preset {slot + 1}"
            for provider in ("gemini", "claude")
            for slot in range(PRESET_COUNT)
        },
    },
    "Context": {
        "instruction": "Instruction",
        "job_details": "Job and interview details",
        **{
            f"context_documents.{kind}": name
            for kind, name in CONTEXT_DOCUMENTS.items()
        },
        "resume_details": "Resume detail links",
        "fact_sheets": "Resume fact sheets",
        "fact_sheet_writer": "Fact sheet provider, model and effort",
        "source_skipped": "Linked folders sent without source",
        "blank_slate": "Blank-slate chats",
    },
    "Voice": {
        "whisper_model": "Transcription model",
        "speech_volume": "Speech volume",
        "speech_speed": "Speech speed",
        "speech_autoscroll": "Autoscroll while reading aloud",
        "speech_highlight": "Highlight words while reading aloud",
    },
    "Audio": {
        "audio_device_you": "Microphone",
        "audio_device_them": "Playback device",
        "audio_device_speaker": "Speech output",
        "echo_cancellation": "Echo cancellation",
    },
    "Window": {
        "system_tray": "Show system tray icon",
        "capture_hidden": "Hide from screen recording",
        "click_through": "Click through window",
        "elevate_helper": "Allow shortcuts in admin apps",
    },
    "Hotkeys": {"hotkeys": "Keyboard shortcuts"},
    "Prompts": {
        f"prompts.{key}": f"{prompt.section} · {prompt.label}"
        for key, prompt in PROMPTS.items()
    },
}
CONFIG_KEYS = frozenset(key for group in CONFIG_GROUPS.values() for key in group)


class SettingsStore:
    """Persist provider defaults and protect the Gemini key with Windows DPAPI."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = (
            path or Path(__file__).resolve().parent.parent / "data" / "config.json"
        )
        self.data: dict[str, Any] = {}
        self.error = ""
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Settings must contain a JSON object.")
                self.data = data
        except (OSError, ValueError):
            self.error = "Could not read saved settings. Choose your settings again to repair them automatically."

    def provider(self) -> str:
        """Return the saved provider, defaulting to Gemini.

        Returns:
            str: The selected provider identifier.
        """
        return "claude" if self.data.get("provider") == "claude" else "gemini"

    def defaults(self, provider: str) -> tuple[str, str]:
        """Read independent model and effort defaults for a provider.

        Args:
            provider (str): The provider identifier.

        Returns:
            tuple[str, str]: The model identifier and effort level.
        """
        values = self.data.get(provider, {})
        if not isinstance(values, dict):
            return "", "default"
        return str(values.get("model", "")), str(values.get("effort", "default"))

    def capture_extraction(self) -> ExtractionSettings:
        """Load the capture-only model selection, defaulting to the reply model.

        Returns:
            ExtractionSettings: The saved selection.
        """
        values = self.data.get("capture_extraction")
        if isinstance(values, dict) and _valid_config_value(
            "capture_extraction", values
        ):
            return ExtractionSettings(
                values["provider"], values["model"], values["effort"]
            )
        return ExtractionSettings()

    def fact_sheet_writer(self) -> ExtractionSettings:
        """Load the model that writes fact sheets, defaulting to the Claude default.

        Returns:
            ExtractionSettings: The saved selection.
        """
        values = self.data.get("fact_sheet_writer")
        if isinstance(values, dict) and _valid_config_value(
            "fact_sheet_writer", values
        ):
            return ExtractionSettings(
                values["provider"], values["model"], values["effort"]
            )
        return ExtractionSettings()

    def prompt_protection(self) -> bool:
        """Return whether captured inputs use prompt injection protection.

        Returns:
            bool: True only when protection has been explicitly turned on.
        """
        return self.data.get("prompt_protection") is True

    def cache_background(self) -> bool:
        """Return whether Claude gets each chat's background in a cached system prompt, defaulting to off.

        Returns:
            bool: True only when caching has been explicitly turned on.
        """
        return self.data.get("cache_background") is True

    def blank_slate(self) -> bool:
        """Return whether chats start without any instruction or context, defaulting to off.

        Returns:
            bool: True only when blank-slate chats have been explicitly turned on.
        """
        return self.data.get("blank_slate") is True

    def source_skipped(self) -> list[str]:
        """Return the linked folders whose source files are never sent.

        Returns:
            list[str]: The folder paths.
        """
        skipped = self.data.get("source_skipped")
        if not isinstance(skipped, list):
            return []
        return [path for path in skipped if isinstance(path, str)]

    def presets(self, provider: str) -> list[tuple[str, str]]:
        """Return a provider's model presets, one per number key shortcut.

        Args:
            provider (str): The provider identifier.

        Returns:
            list[tuple[str, str]]: The model identifier and effort level of each preset, with an empty model when unset.
        """
        saved = self.data.get("presets", {})
        saved = saved.get(provider, []) if isinstance(saved, dict) else []
        saved = saved if isinstance(saved, list) else []
        presets = [
            (str(preset.get("model", "")), str(preset.get("effort", "default")))
            if isinstance(preset, dict)
            else ("", "default")
            for preset in saved[:PRESET_COUNT]
        ]
        return presets + [("", "default")] * (PRESET_COUNT - len(presets))

    def claude_directory(self) -> str:
        """Return the saved default Claude working directory.

        Returns:
            str: The directory path, or an empty string when unset.
        """
        return str(self.data.get("claude_directory", ""))

    def whisper_model(self) -> str:
        """Return the saved transcription model, defaulting to the first one.

        Returns:
            str: The transcription model name.
        """
        model = self.data.get("whisper_model")
        return str(model) if model in WHISPER_MODELS else WHISPER_MODELS[0]

    def speech_volume(self) -> int:
        """Return the saved speech volume percentage, defaulting to 100."""
        volume = self.data.get("speech_volume")
        return volume if type(volume) is int and 0 <= volume <= 100 else 100

    def speech_speed(self) -> int:
        """Return the saved speech speed percentage, defaulting to 100."""
        speed = self.data.get("speech_speed")
        return (
            speed
            if type(speed) is int and SPEECH_SPEED_MIN <= speed <= SPEECH_SPEED_MAX
            else 100
        )

    def speech_autoscroll(self) -> bool:
        """Return whether the chat scrolls with speech, defaulting to on.

        Returns:
            bool: True when the chat should keep the line being read in view.
        """
        return self.data.get("speech_autoscroll") is not False

    def speech_highlight(self) -> bool:
        """Return whether to highlight the word being read, defaulting to on.

        Returns:
            bool: True when the spoken word should be coloured.
        """
        return self.data.get("speech_highlight") is not False

    def audio_device(self, source: str) -> str:
        """Return the saved WASAPI device name or an empty string for the Windows default.

        Args:
            source (str): The transcript source, you or them, or speaker for speech output.

        Returns:
            str: The device name to match when recording starts.
        """
        name = self.data.get(f"audio_device_{source}")
        return name if isinstance(name, str) else ""

    def echo_cancellation(self) -> str:
        """Return when to remove speaker echo from the microphone, defaulting to automatic.

        Returns:
            str: "off", "auto" or "on".
        """
        mode = self.data.get("echo_cancellation")
        return mode if mode in ECHO_CANCELLATION_MODES else "auto"

    def system_tray(self) -> bool:
        """Return whether to show the system tray icon, defaulting to hidden.

        Returns:
            bool: True when the tray icon should be visible.
        """
        return self.data.get("system_tray") is True

    def capture_hidden(self) -> bool:
        """Return whether to hide the window from screen capture, defaulting to hidden.

        Returns:
            bool: True when screenshots and recordings should omit the window.
        """
        return self.data.get("capture_hidden") is not False

    def click_through(self) -> bool:
        """Return whether mouse input passes through the window, defaulting to off.

        Returns:
            bool: True when the window should ignore mouse input.
        """
        return self.data.get("click_through") is True

    def elevate_helper(self) -> bool:
        """Return whether to start the input helper as administrator, defaulting to on.

        Returns:
            bool: True when Que should ask for administrator permission at startup.
        """
        return self.data.get("elevate_helper") is not False

    def instruction(self) -> str:
        """Return the saved instruction that starts every new conversation.

        Returns:
            str: The instruction, or an empty string when unset.
        """
        return str(self.data.get("instruction", ""))

    def job_details(self) -> str:
        """Return the saved job description and interview details that start every new conversation.

        Returns:
            str: The details, or an empty string when unset.
        """
        return str(self.data.get("job_details", ""))

    def prompts(self) -> dict[str, str]:
        """Return the current text of every prompt sent to the AI, using defaults for unedited ones.

        Returns:
            dict[str, str]: Each prompt's text keyed by its `PROMPTS` key.
        """
        saved = self.data.get("prompts")
        custom = saved if isinstance(saved, dict) else {}
        return {
            key: text
            if isinstance(text := custom.get(key), str) and _valid_prompt(key, text)
            else default
            for key, default in DEFAULT_PROMPTS.items()
        }

    def hotkeys(self) -> dict[str, tuple[int, int]]:
        """Return the keys of every shortcut, using defaults for unchanged ones.

        Returns:
            dict[str, tuple[int, int]]: The modifier mask and virtual key per action.
        """
        return resolve_hotkeys(self.data.get("hotkeys"))

    def context_documents(self) -> dict[str, tuple[str, str]]:
        """Return the saved documents that give the AI context about the user.

        Returns:
            dict[str, tuple[str, str]]: The file name and extracted text by document kind.
        """
        documents = self.data.get("context_documents")
        if not isinstance(documents, dict):
            return {}
        return {
            kind: (str(document.get("name", "")), str(document["text"]))
            for kind, document in documents.items()
            if kind in CONTEXT_DOCUMENTS
            and isinstance(document, dict)
            and document.get("text")
        }

    def resume_details(self) -> list[tuple[str, str]]:
        """Return the saved links from resume items to the files or folders that explain them.

        Returns:
            list[tuple[str, str]]: The item name and file or folder path of each link, in order.
        """
        details = self.data.get("resume_details")
        if not isinstance(details, list):
            return []
        return [
            (str(detail.get("name", "")), str(detail["path"]))
            for detail in details
            if isinstance(detail, dict) and detail.get("path")
        ]

    def gemini_key(self) -> str:
        """Decrypt the key for the current Windows user.

        Returns:
            str: The saved API key, or an empty string when unavailable.
        """
        encrypted = self.data.get("gemini_key", "")
        if not encrypted:
            return ""
        try:
            return _decrypt_key(encrypted)
        except Exception:  # noqa: BLE001
            self.error = "The saved Gemini key cannot be opened by this Windows account. Paste it again."
            return ""

    def save(self, provider: str, model: str, effort: str, api_key: str) -> None:
        """Atomically save defaults and an encrypted Gemini credential.

        Args:
            provider (str): The provider to use.
            model (str): Its default model.
            effort (str): Its default effort.
            api_key (str): The Gemini API key, or an empty string to remove it.
        """
        data = dict(self.data)
        data["provider"] = provider
        data[provider] = {"model": model, "effort": effort}
        data["gemini_key"] = (
            base64.b64encode(
                win32crypt.CryptProtectData(
                    api_key.encode("utf-8"), "Que Gemini API key", None, None, None, 0
                )
            ).decode("ascii")
            if api_key
            else ""
        )
        self._write(data)
        self.error = ""

    def save_presets(self, provider: str, presets: list[tuple[str, str]]) -> None:
        """Atomically save a provider's model presets.

        Args:
            provider (str): The provider identifier.
            presets (list[tuple[str, str]]): The model identifier and effort level of each preset.
        """
        saved = self.data.get("presets")
        self._write(
            {
                **self.data,
                "presets": {
                    **(saved if isinstance(saved, dict) else {}),
                    provider: [
                        {"model": model, "effort": effort} for model, effort in presets
                    ],
                },
            }
        )

    def save_capture_extraction(self, selection: ExtractionSettings) -> None:
        """Atomically save the independent capture model selection.

        Args:
            selection (ExtractionSettings): The default or an explicit provider and model.
        """
        values = asdict(selection)
        if not _valid_config_value("capture_extraction", values):
            raise ValueError("Invalid capture extraction settings.")
        self._write({**self.data, "capture_extraction": values})

    def save_fact_sheet_writer(self, selection: ExtractionSettings) -> None:
        """Atomically save the model that writes fact sheets.

        Args:
            selection (ExtractionSettings): The default or an explicit Claude model.
        """
        values = asdict(selection)
        if not _valid_config_value("fact_sheet_writer", values):
            raise ValueError("Invalid fact sheet settings.")
        self._write({**self.data, "fact_sheet_writer": values})

    def save_prompt_protection(self, enabled: bool) -> None:
        """Atomically save whether captured inputs should be protected.

        Args:
            enabled (bool): Whether protection is on.
        """
        self._write({**self.data, "prompt_protection": enabled})

    def save_cache_background(self, enabled: bool) -> None:
        """Atomically save whether Claude gets each chat's background in a cached system prompt.

        Args:
            enabled (bool): Whether caching is on.
        """
        self._write({**self.data, "cache_background": enabled})

    def save_blank_slate(self, enabled: bool) -> None:
        """Atomically save whether chats start without any instruction or context.

        Args:
            enabled (bool): Whether blank-slate chats are on.
        """
        self._write({**self.data, "blank_slate": enabled})

    def save_source_skipped(self, skipped: list[str]) -> None:
        """Atomically save the linked folders whose source files are never sent.

        Args:
            skipped (list[str]): The folder paths.
        """
        self._write({**self.data, "source_skipped": skipped})

    def save_claude_directory(self, directory: str) -> None:
        """Atomically save the default Claude working directory.

        Args:
            directory (str): The directory new sessions start in.
        """
        self._write({**self.data, "claude_directory": directory})

    def save_whisper_model(self, model: str) -> None:
        """Atomically save the transcription model.

        Args:
            model (str): The transcription model name.
        """
        self._write({**self.data, "whisper_model": model})

    def save_speech_volume(self, volume: int) -> None:
        """Atomically save the speech volume.

        Args:
            volume (int): The playback volume as a percentage from 0 to 100.
        """
        self._write({**self.data, "speech_volume": volume})

    def save_speech_speed(self, speed: int) -> None:
        """Atomically save the speech speed.

        Args:
            speed (int): The synthesis speed as a percentage of the normal speed.
        """
        self._write({**self.data, "speech_speed": speed})

    def save_speech_autoscroll(self, enabled: bool) -> None:
        """Atomically save whether the chat scrolls with speech.

        Args:
            enabled (bool): Whether the chat should keep the line being read in view.
        """
        self._write({**self.data, "speech_autoscroll": enabled})

    def save_speech_highlight(self, enabled: bool) -> None:
        """Atomically save whether to highlight the word being read.

        Args:
            enabled (bool): Whether the spoken word should be coloured.
        """
        self._write({**self.data, "speech_highlight": enabled})

    def save_audio_device(self, source: str, name: str) -> None:
        """Atomically save one transcript source's or the speech output's audio device.

        Args:
            source (str): The transcript source, you or them, or speaker for speech output.
            name (str): The WASAPI device name, or an empty string for the Windows default.
        """
        self._write({**self.data, f"audio_device_{source}": name})

    def save_echo_cancellation(self, mode: str) -> None:
        """Atomically save when to remove speaker echo from the microphone.

        Args:
            mode (str): "off", "auto" or "on".
        """
        self._write({**self.data, "echo_cancellation": mode})

    def save_system_tray(self, enabled: bool) -> None:
        """Atomically save whether to show the system tray icon.

        Args:
            enabled (bool): Whether the tray icon should be visible.
        """
        self._write({**self.data, "system_tray": enabled})

    def save_capture_hidden(self, hidden: bool) -> None:
        """Atomically save whether to hide the window from screen capture.

        Args:
            hidden (bool): Whether screenshots and recordings should omit the window.
        """
        self._write({**self.data, "capture_hidden": hidden})

    def save_click_through(self, enabled: bool) -> None:
        """Atomically save whether mouse input passes through the window.

        Args:
            enabled (bool): Whether the window should ignore mouse input.
        """
        self._write({**self.data, "click_through": enabled})

    def save_elevate_helper(self, enabled: bool) -> None:
        """Atomically save whether to start the input helper as administrator.

        Args:
            enabled (bool): Whether Que should ask for administrator permission at startup.
        """
        self._write({**self.data, "elevate_helper": enabled})

    def save_instruction(self, instruction: str) -> None:
        """Atomically save the instruction that starts every new conversation.

        Args:
            instruction (str): The instruction, or an empty string to remove it.
        """
        self._write({**self.data, "instruction": instruction})

    def save_job_details(self, job_details: str) -> None:
        """Atomically save the job description and interview details that start every new conversation.

        Args:
            job_details (str): The details, or an empty string to remove them.
        """
        self._write({**self.data, "job_details": job_details})

    def save_prompt(self, key: str, text: str) -> None:
        """Atomically save an edited prompt, forgetting it when it matches the default.

        Args:
            key (str): The prompt's key in `PROMPTS`.
            text (str): The prompt text, which must keep its markers.
        """
        saved = self.data.get("prompts")
        custom = dict(saved) if isinstance(saved, dict) else {}
        if text == PROMPTS[key].default:
            custom.pop(key, None)
        else:
            custom[key] = text
        self._write({**self.data, "prompts": custom})

    def save_hotkeys(self, hotkeys: dict[str, tuple[int, int]]) -> None:
        """Atomically save the shortcuts' keys, forgetting those that match the defaults.

        Args:
            hotkeys (dict[str, tuple[int, int]]): The modifier mask and virtual key per action.
        """
        self._write({**self.data, "hotkeys": changed_hotkeys(hotkeys)})

    def save_context_document(self, kind: str, name: str, text: str) -> None:
        """Atomically save a context document, or remove it when the text is empty.

        Args:
            kind (str): The document kind from CONTEXT_DOCUMENTS.
            name (str): The original file name to display.
            text (str): The extracted document text.
        """
        documents = {
            saved_kind: {"name": saved_name, "text": saved_text}
            for saved_kind, (saved_name, saved_text) in self.context_documents().items()
            if saved_kind != kind
        }
        if text:
            documents[kind] = {"name": name, "text": text}
        self._write({**self.data, "context_documents": documents})

    def save_resume_details(self, details: list[tuple[str, str]]) -> None:
        """Atomically replace the links from resume items to their files or folders.

        Args:
            details (list[tuple[str, str]]): The item name and file or folder path of each link.
        """
        self._write(
            {
                **self.data,
                "resume_details": [
                    {"name": name, "path": path} for name, path in details
                ],
            }
        )

    def config_values(self) -> dict[str, Any]:
        """Collect exportable preferences, including defaults and the encrypted credential.

        Returns:
            dict[str, Any]: Saved settings keyed by their import selection identifiers.
        """
        documents = self.context_documents()
        encrypted_key = (
            str(self.data.get("gemini_key", "")) if self.gemini_key() else ""
        )
        return {
            "provider": self.provider(),
            "capture_extraction": asdict(self.capture_extraction()),
            "prompt_protection": self.prompt_protection(),
            "cache_background": self.cache_background(),
            **{
                provider: _model_settings(*self.defaults(provider))
                for provider in ("gemini", "claude")
            },
            "gemini_key": encrypted_key,
            "claude_directory": self.claude_directory(),
            **{
                f"presets.{provider}.{slot}": _model_settings(*preset)
                for provider in ("gemini", "claude")
                for slot, preset in enumerate(self.presets(provider))
            },
            "instruction": self.instruction(),
            "job_details": self.job_details(),
            **{
                f"context_documents.{kind}": dict(
                    zip(("name", "text"), documents[kind], strict=True)
                )
                if kind in documents
                else None
                for kind in CONTEXT_DOCUMENTS
            },
            "resume_details": [
                {"name": name, "path": path} for name, path in self.resume_details()
            ],
            "fact_sheets": [
                record
                for _name, path in self.resume_details()
                if (record := sheet_record(facts_directory(self), Path(path)))
            ],
            "fact_sheet_writer": asdict(self.fact_sheet_writer()),
            "source_skipped": self.source_skipped(),
            "blank_slate": self.blank_slate(),
            "whisper_model": self.whisper_model(),
            "speech_volume": self.speech_volume(),
            "speech_speed": self.speech_speed(),
            "speech_autoscroll": self.speech_autoscroll(),
            "speech_highlight": self.speech_highlight(),
            "audio_device_you": self.audio_device("you"),
            "audio_device_them": self.audio_device("them"),
            "audio_device_speaker": self.audio_device("speaker"),
            "echo_cancellation": self.echo_cancellation(),
            "system_tray": self.system_tray(),
            "capture_hidden": self.capture_hidden(),
            "click_through": self.click_through(),
            "elevate_helper": self.elevate_helper(),
            "hotkeys": changed_hotkeys(self.hotkeys()),
            **{f"prompts.{key}": text for key, text in self.prompts().items()},
        }

    def export_config(self, path: Path) -> None:
        """Write a versioned settings backup atomically outside Que's data folder.

        Args:
            path (Path): The destination chosen by the user.
        """
        if path.resolve().is_relative_to(self.path.resolve().parent):
            raise ValueError("Choose a destination outside Que’s data folder.")
        backup = {
            "format": "que-settings",
            "version": 1,
            "settings": self.config_values(),
        }
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False
        ) as temporary:
            json.dump(backup, temporary, ensure_ascii=False, indent=2)
            temporary.close()
            os.replace(temporary.name, path)

    def read_config(self, path: Path) -> tuple[dict[str, Any], bool]:
        """Validate a backup and return only settings available for selection.

        Args:
            path (Path): The backup chosen by the user.

        Returns:
            tuple[dict[str, Any], bool]: Selectable values and whether the key is unavailable.
        """
        backup = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(backup, dict) or backup.get("format") != "que-settings":
            raise ValueError("Choose a JSON settings backup exported by Que.")
        if type(backup.get("version")) is not int or backup["version"] != 1:
            raise ValueError("This backup uses an unsupported settings format.")
        values = backup.get("settings")
        if not isinstance(values, dict) or not values.keys() & CONFIG_KEYS:
            raise ValueError("This backup contains no recognized settings.")
        settings = {key: value for key, value in values.items() if key in CONFIG_KEYS}
        for key, value in settings.items():
            if not _valid_config_value(key, value):
                label = next(
                    group[key] for group in CONFIG_GROUPS.values() if key in group
                )
                raise ValueError(f"The backup contains an invalid value for {label}.")
        encrypted = settings.get("gemini_key")
        if encrypted:
            try:
                _decrypt_key(encrypted)
            except Exception:  # noqa: BLE001
                del settings["gemini_key"]
                return settings, True
        return settings, False

    def import_config(self, settings: dict[str, Any]) -> None:
        """Merge reviewed preferences into the live config with one atomic write.

        Args:
            settings (dict[str, Any]): The selected values from a validated backup.
        """
        # Sheets first, so a failed cache write leaves the config unchanged
        for record in settings.get("fact_sheets", []):
            save_sheet(facts_directory(self), record)
        data = dict(self.data)
        for key in settings.keys() & CONFIG_KEYS - {"fact_sheets"}:
            value = settings[key]
            parent, separator, child = key.partition(".")
            if not separator:
                data[parent] = value
                continue
            existing = data.get(parent)
            group = dict(existing) if isinstance(existing, dict) else {}
            if parent == "presets":
                provider, _, slot = child.partition(".")
                rows = group.get(provider)
                presets = list(rows) if isinstance(rows, list) else []
                presets.extend(
                    _model_settings("", "default")
                    for _ in range(PRESET_COUNT - len(presets))
                )
                presets[int(slot)] = value
                group[provider] = presets
            elif value is None or (
                parent == "prompts" and value == PROMPTS[child].default
            ):
                group.pop(child, None)
            else:
                group[child] = value
            data[parent] = group
        self._write(data)
        self.error = ""

    def _write(self, data: dict[str, Any]) -> None:
        """Atomically replace the settings file and adopt its contents.

        Args:
            data (dict[str, Any]): The complete settings to save.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)
        self.data = data


def facts_directory(settings_store: SettingsStore) -> Path:
    """Return the fact sheet cache beside the settings file.

    Args:
        settings_store (SettingsStore): The settings whose data folder holds the cache.

    Returns:
        Path: The cache folder.
    """
    return settings_store.path.parent / "cache" / "resume_facts"


def _decrypt_key(encrypted: str) -> str:
    """Decrypt a Gemini credential using the current Windows account."""
    return bytes(
        win32crypt.CryptUnprotectData(base64.b64decode(encrypted), None, None, None, 0)[
            1
        ]
    ).decode("utf-8")


def _model_settings(model: str, effort: str) -> dict[str, str]:
    """Represent a model and its compatible effort as one setting."""
    return {"model": model, "effort": effort}


def _has_string_fields(value: Any, *fields: str) -> bool:
    """Check an imported object against an exact set of string-valued fields."""
    return (
        isinstance(value, dict)
        and value.keys() == set(fields)
        and all(isinstance(value[field], str) for field in fields)
    )


def _valid_config_value(key: str, value: Any) -> bool:
    """Check the type and shape of a setting before presenting it for import."""
    if key == "provider":
        return value in ("gemini", "claude")
    if key == "whisper_model":
        return value in WHISPER_MODELS
    if key == "echo_cancellation":
        return value in ECHO_CANCELLATION_MODES
    if key == "speech_volume":
        return type(value) is int and 0 <= value <= 100
    if key == "speech_speed":
        return type(value) is int and SPEECH_SPEED_MIN <= value <= SPEECH_SPEED_MAX
    if key in CONFIG_GROUPS["Window"] or key in (
        "speech_autoscroll",
        "speech_highlight",
        "prompt_protection",
        "cache_background",
        "blank_slate",
    ):
        return isinstance(value, bool)
    if key == "source_skipped":
        return isinstance(value, list) and all(isinstance(path, str) for path in value)
    if key in ("gemini", "claude") or key.startswith("presets."):
        return _has_string_fields(value, "model", "effort")
    if key in ("capture_extraction", "fact_sheet_writer"):
        if not _has_string_fields(value, "provider", "model", "effort"):
            return False
        if value["provider"] == "":
            return bool(value["model"] == "" and value["effort"] == "default")
        # Fact sheets need Claude's file tools to read a folder
        providers = ("claude",) if key == "fact_sheet_writer" else ("gemini", "claude")
        return value["provider"] in providers and bool(
            value["model"].strip() and value["effort"].strip()
        )
    if key.startswith("context_documents."):
        return value is None or (
            _has_string_fields(value, "name", "text") and bool(value["text"])
        )
    if key == "resume_details":
        return isinstance(value, list) and all(
            _has_string_fields(detail, "name", "path") and bool(detail["path"])
            for detail in value
        )
    if key == "fact_sheets":
        return isinstance(value, list) and all(
            _has_string_fields(sheet, "path", "fingerprint", "text")
            and bool(sheet["path"] and sheet["text"])
            for sheet in value
        )
    if key == "hotkeys":
        # Refused rather than partly dropped, so an import never binds other keys than it shows
        hotkeys = resolve_hotkeys(value)
        return isinstance(value, dict) and all(
            isinstance(chord, list) and hotkeys.get(name) == tuple(chord)
            for name, chord in value.items()
        )
    if key.startswith("prompts."):
        return isinstance(value, str) and _valid_prompt(key.partition(".")[2], value)
    return isinstance(value, str)


def _valid_prompt(key: str, text: str) -> bool:
    """Check that an edited prompt has text and keeps every marker Que fills in."""
    return bool(text.strip()) and not missing_markers(key, text)
