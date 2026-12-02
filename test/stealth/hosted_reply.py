"""Render a synthetic provider reply on the Qt thread in a staged offscreen process."""

import hashlib
import json
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import onnxruntime  # type: ignore[import-untyped]  # noqa: F401  # Load before PyQt6's Windows runtime.
from google import genai
from google.genai import types
from PyQt6.QtWidgets import QApplication, QWidget

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stealth.coverage import SourceCoverage
from stealth.results import atomic_json, read_json

if TYPE_CHECKING:
    from core.settings import SettingsStore


class PendingStream(httpx.SyncByteStream):
    """Hold the final provider event until the measured cancellation occurs."""

    def __init__(self, chunks: list[str], cancelled: threading.Event) -> None:
        self.chunks = chunks
        self.cancelled = cancelled

    def __iter__(self) -> Iterator[bytes]:
        """Yield the reply prefix, then wait for the test to release the transport."""
        for chunk in self.chunks[:-1]:
            yield chunk.encode()
        if not self.cancelled.wait(timeout=6):
            raise RuntimeError(
                "The fixture did not release the pending provider stream."
            )
        yield self.chunks[-1].encode()


def main() -> None:
    """Return the assistant bubble's before and after state for this attempt."""
    source, directory = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    sys.path.insert(0, str(source))
    app = QApplication([])
    (source.parent / "ready").touch()
    for line in sys.stdin:
        command = json.loads(line)
        attempt = str(uuid.UUID(command["attempt"]))
        operation = command["operation"]
        coverage = SourceCoverage(source, (operation["source"], operation["line"]))
        trace_path = directory / f"trace-{attempt}.json"
        coverage.start()
        try:
            action = command["action"]
            if action == "attachment":
                result = exercise_attachment(source, attempt)
            elif action in {"reply", "cancel", "provider-error"}:
                result = exercise(source, attempt, app, action)
            else:
                after = exercise_state(source, attempt, action)
                result = {
                    "attempt": attempt,
                    "observed_ms": time.time_ns() // 1_000_000,
                    "before": False,
                    "after": after,
                    "finalized": True,
                }
            result["action"] = action
        finally:
            coverage.stop(trace_path)
            trace = read_json(trace_path)
            trace.update(
                schema=1,
                attempt=attempt,
                trial=command["trial"],
                scope="isolated-fixture",
                records=[
                    {
                        "attempt": attempt,
                        "identity": operation["identity"],
                        "event": "line",
                        "source": operation["source"],
                        "line": operation["line"],
                        "wall_ms": coverage.target_wall_ms,
                    }
                ]
                if coverage.target_wall_ms is not None
                else [],
            )
            atomic_json(trace_path, trace)
        print(json.dumps(result), flush=True)


def exercise(
    source: Path, attempt: str, app: QApplication, action: str
) -> dict[str, object]:
    """Run the real sender, receiver and chat against a controlled SDK transport."""
    from core.ai_receiver import AIReceiver
    from core.ai_sender import AISender
    from core.model_catalog import ModelOption
    from core.settings import SettingsStore
    from ui.chat.chat_area import ChatArea
    from ui.chat.chat_bubble import ChatBubble

    parent = QWidget()
    chat = ChatArea(parent)
    marker = f"QUE-AUDIT-{attempt}"
    interaction = f"offline-{attempt}"
    calls: list[str] = []
    cancelled = threading.Event()

    def respond(request: httpx.Request) -> httpx.Response:
        """Return only the registered synthetic conversation over the mocked transport."""
        if request.method != "POST" or not request.url.path.endswith("/interactions"):
            raise ValueError("Unexpected provider request.")
        data = json.loads(request.content)
        calls.append(data["input"][0]["content"][0]["text"])
        if action == "provider-error":
            return httpx.Response(
                401,
                json={
                    "error": {
                        "code": 401,
                        "message": marker,
                        "status": "UNAUTHENTICATED",
                    }
                },
            )
        events: list[dict[str, Any]] = [
            {
                "event_type": "interaction.created",
                "interaction": {"id": interaction, "status": "in_progress"},
            },
            *[
                {
                    "event_type": "step.delta",
                    "index": 0,
                    "delta": {"type": "text", "text": chunk},
                }
                for chunk in ("Synthetic reply ", marker)
            ],
            {
                "event_type": "interaction.completed",
                "interaction": {"id": interaction, "status": "completed"},
            },
        ]
        chunks = [
            f"event: {event['event_type']}\ndata: {json.dumps(event)}\n\n"
            for event in events
        ]
        body = b"".join(chunk.encode() for chunk in chunks)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=PendingStream(chunks, cancelled)
            if action == "cancel"
            else httpx.ByteStream(body),
        )

    settings = SettingsStore(source / "data" / "config.json")
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        client = genai.Client(
            api_key="audit", http_options=types.HttpOptions(httpx_client=transport)
        )
        try:
            sender = AISender(settings, client=client)
            sender.set_models(
                (ModelOption("gemini-3-flash-preview", "Offline audit", ("minimal",)),)
            )
            receiver = AIReceiver(sender, chat)
            before = chat.streaming_bubble is not None
            receiver.handle_message("Synthetic request")
            deadline = time.monotonic() + 5
            while receiver.request is not None and time.monotonic() < deadline:
                app.processEvents()
                if action == "cancel" and marker in chat.streaming_text:
                    receiver.cancel()
                    cancelled.set()
                time.sleep(0.005)
            cancelled.set()
            if receiver.ai_thread is not None:
                receiver.ai_thread.join(timeout=2)
            app.processEvents()
        finally:
            client.close()
    messages = [
        label.message
        for label in chat.findChildren(ChatBubble)
        if marker in label.message and marker in label.message_label.text()
    ]
    after = messages[0] if len(messages) == 1 else ""
    success = action == "reply"
    expected = f"Synthetic reply {marker}"
    if (
        before
        or calls != ["Synthetic request"]
        or sender.previous_interaction_id != (interaction if success else None)
        or (
            not after.startswith("Error generating response:")
            if action == "provider-error"
            else after != expected
        )
        or receiver.request is not None
        or receiver.ai_thread is None
        or receiver.ai_thread.is_alive()
        or (action == "cancel" and not receiver.stop_flag.is_set())
        or chat.streaming_bubble is not None
    ):
        raise RuntimeError(
            f"The offscreen {action} action did not reach its expected state."
        )
    return {
        "attempt": attempt,
        "observed_ms": time.time_ns() // 1_000_000,
        "before": before,
        "after": after,
        "finalized": True,
        "interaction": sender.previous_interaction_id,
        "provider_requests": calls,
    }


def exercise_attachment(source: Path, attempt: str) -> dict[str, object]:
    """Run screenshot encoding, thumbnail creation and removal with synthetic capture pixels."""
    import mss
    from mss.screenshot import ScreenShot

    from core.screenshot_manager import ScreenshotManager
    from core.window_policy import native
    from ui.window.screenshot_tray import ScreenshotTray

    size = (4, 4)
    pixels = ScreenShot.from_size(bytearray([40, 80, 120, 255] * 16), *size)
    capture = MagicMock()
    capture.__enter__.return_value.grab.return_value = pixels

    def monitor_info(_handle: int, pointer: Any) -> int:
        """Populate the native rectangle from the synthetic capture size."""
        pointer._obj.rcMonitor.right, pointer._obj.rcMonitor.bottom = size
        return 1

    manager = ScreenshotManager()
    manager.screenshots_dir = source / "data" / "cache" / "screenshots" / attempt
    manager.screenshots_dir.mkdir()
    parent = QWidget()
    tray = ScreenshotTray(manager, parent)
    with (
        patch.object(native, "MonitorFromWindow", return_value=1),
        patch.object(native, "GetMonitorInfoW", side_effect=monitor_info),
        patch.object(mss, "mss", return_value=capture),
    ):
        path = manager.take_screenshot(0)
    if not path or manager.pending_paths != [path] or tray.tray_layout.count() != 1:
        raise RuntimeError("The synthetic screenshot did not attach.")
    image = Path(path).read_bytes()
    tray.remove_latest()
    manager.clear_screenshots()
    if (
        not image.startswith(b"\x89PNG\r\n\x1a\n")
        or manager.pending_paths
        or tray.tray_layout.count()
        or Path(path).exists()
    ):
        raise RuntimeError("The screenshot attachment did not clean up.")
    return {
        "attempt": attempt,
        "observed_ms": time.time_ns() // 1_000_000,
        "before": False,
        "after": "screenshot attached and removed",
        "finalized": True,
        "image_sha256": hashlib.sha256(image).hexdigest(),
    }


def exercise_state(source: Path, attempt: str, action: str) -> str:
    """Verify a real state transition with attempt-specific state and offline dependencies."""
    from core.ai_sender import AISender
    from core.chat_history import ChatHistory, Conversation
    from core.settings import SettingsStore

    private = source / "data" / f"fixture-{attempt}"
    private.mkdir()
    settings = SettingsStore(private / "config.json")
    if action == "settings":
        if settings.defaults("claude")[0] == attempt:
            raise ValueError("The settings fixture was already modified.")
        settings.save("claude", attempt, "default", "")
        stored = SettingsStore(private / "config.json")
        if stored.provider() != "claude" or stored.defaults("claude")[0] != attempt:
            raise ValueError("The requested setting was not persisted.")
        return "Provider settings saved and loaded from the staged file."
    if action == "history":
        history = ChatHistory(private / "history.json")
        conversation = Conversation("gemini", attempt)
        if history.conversations():
            raise ValueError("The history fixture did not start empty.")
        history.save(conversation)
        restored = ChatHistory(private / "history.json").get(
            conversation.conversation_id
        )
        if restored != conversation:
            raise ValueError(
                "The staged conversation did not survive reopening history."
            )
        return "Synthetic conversation saved and reopened."
    if action == "provider-switch":
        sender = AISender(settings, client=MagicMock())
        sender.previous_interaction_id = attempt
        with patch.object(sender, "prewarm"):
            sender.configure("claude", "")
            if (
                sender.provider != "claude"
                or sender.previous_interaction_id is not None
            ):
                raise ValueError("The provider change reused Gemini context.")
            sender.configure("gemini", "")
        if sender.provider != "gemini" or sender.previous_interaction_id != attempt:
            raise ValueError("Switching back did not restore Gemini context.")
        return "Provider switch isolated and restored the conversation context."
    return _exercise_lifecycle(settings, action, attempt)


def _exercise_lifecycle(settings: "SettingsStore", action: str, attempt: str) -> str:
    """Check UI lifecycle and audio state with native hardware and network replaced."""
    from core.ai_sender import AISender
    from core.screenshot_manager import ScreenshotManager
    from core.speaker import Speaker
    from core.transcriber import Transcriber
    from ui.chat.chat_bubble import ChatBubble
    from ui.window.main_window import MainWindow

    if action == "recording":
        transcriber = Transcriber(settings)
        states: list[bool] = []
        transcriber.recording_changed.connect(states.append)
        with (
            patch.object(transcriber, "active_model", side_effect=["", "fixture"]),
            patch.object(transcriber, "_capture_sources"),
            patch.object(transcriber, "_transcribe_loop"),
        ):
            transcriber.start()
            if transcriber.recording or not transcriber.missing_model:
                raise ValueError("The missing-model attempt did not stop safely.")
            transcriber.start()
            transcriber.stop()
        if (
            transcriber.recording
            or not transcriber.stop_event.is_set()
            or states != [True, False]
        ):
            raise ValueError("Recording did not start, recover, and stop in order.")
        return "Missing-model refusal, recording restart and stop confirmed."
    if action == "playback":
        speaker = Speaker(settings)
        with (
            patch.object(speaker, "model_downloaded", return_value=True),
            patch.object(speaker, "_run"),
        ):
            speaker.speak(object(), attempt, True)
            started = speaker.active and speaker.reading_open
            speaker.toggle_pause()
            paused = speaker.paused
            speaker.toggle_pause()
            resumed = not speaker.paused
            speaker.stop()
            if speaker.speech_thread is not None:
                speaker.speech_thread.join(timeout=2)
        if (
            not all((started, paused, resumed))
            or speaker.active
            or speaker.reading_open
        ):
            raise ValueError(
                "Playback did not start, pause, resume, and stop in order."
            )
        return "Synthetic playback lifecycle confirmed without opening a device."
    if action != "lifecycle":
        raise ValueError(f"Unknown fixture action {action}.")
    with patch("core.provider_catalog.ProviderCatalog.refresh", return_value=1):
        window = MainWindow(AISender(settings, client=MagicMock()), ScreenshotManager())
    try:
        window.show()
        if not window.isVisible():
            raise ValueError("The staged overlay did not become visible.")
        window.chat_area.add_message(attempt, is_user=True)
        if not any(
            bubble.message == attempt
            for bubble in window.chat_area.findChildren(ChatBubble)
        ):
            raise ValueError("The staged reply did not render before shutdown.")
        window.finish_quit()
        if window.chat_area.chat_layout.count() != 1:
            raise ValueError("Shutdown retained a staged reply.")
    finally:
        window.close()
    return "Staged overlay initialized and its shutdown handler completed."


if __name__ == "__main__":
    main()
