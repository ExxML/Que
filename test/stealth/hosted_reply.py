"""Render a synthetic provider reply on the Qt thread in a staged offscreen process."""

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from google import genai
from google.genai import types
from PyQt6.QtWidgets import QApplication, QWidget

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stealth.coverage import SourceCoverage
from stealth.results import atomic_json, read_json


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
            result = exercise(source, attempt, app)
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


def exercise(source: Path, attempt: str, app: QApplication) -> dict[str, object]:
    """Run the real sender, Qt-thread receiver and chat against an offline SDK transport."""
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

    def respond(request: httpx.Request) -> httpx.Response:
        """Return only the registered synthetic conversation over the mocked transport."""
        if request.method != "POST" or not request.url.path.endswith("/interactions"):
            raise ValueError("Unexpected provider request.")
        data = json.loads(request.content)
        calls.append(data["input"][0]["content"][0]["text"])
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
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text="".join(
                f"event: {event['event_type']}\ndata: {json.dumps(event)}\n\n"
                for event in events
            ),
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
                time.sleep(0.005)
            app.processEvents()
        finally:
            client.close()
    after = f"Synthetic reply {marker}"
    if (
        before
        or calls != ["Synthetic request"]
        or sender.previous_interaction_id != interaction
        or not any(
            after == label.message and marker in label.message_label.text()
            for label in chat.findChildren(ChatBubble)
        )
        or chat.streaming_bubble is not None
    ):
        raise RuntimeError("The offline provider turn did not commit and render.")
    return {
        "attempt": attempt,
        "observed_ms": time.time_ns() // 1_000_000,
        "before": before,
        "after": after,
        "finalized": True,
        "interaction": interaction,
        "provider_requests": calls,
    }


if __name__ == "__main__":
    main()
