"""Verify the Interactions wire format and conversation lifecycle without network access."""

import base64
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
from google import genai
from google.genai import types
from qt_application import application

from core.ai_receiver import AIReceiver
from core.ai_sender import AISender
from core.capture_evidence import CapturedUtterance, ExtractionSettings
from core.model_catalog import ModelOption
from core.prompts import ANSWER_INSTRUCTION, DEFAULT_PROMPTS, EXTRACTION_INSTRUCTION
from ui.chat.chat_bubble import ChatBubble

TEST_MODELS = (
    ModelOption(
        "gemini-3-flash-preview",
        "Gemini 3 Flash Preview",
        ("minimal", "low", "medium", "high"),
    ),
    ModelOption("gemini-2.5-flash", "Gemini 2.5 Flash", ("low", "medium", "high")),
)


class InteractionsTests(unittest.TestCase):
    """Exercise real SDK serialization and parsing with a fake HTTP transport."""

    def setUp(self) -> None:
        """Create a sender with an isolated mocked transport."""
        self.app = application()
        self.bodies: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = [
            {
                "event_type": "interaction.created",
                "interaction": {"id": "new", "status": "in_progress"},
            },
            {
                "event_type": "step.delta",
                "index": 0,
                "delta": {"type": "text", "text": "Hello"},
            },
            {
                "event_type": "interaction.completed",
                "interaction": {"id": "new", "status": "completed"},
            },
        ]
        self.extraction_text = '{"evidence": []}'
        self.status = 200
        self.responses: list[httpx.Response] = []
        client = genai.Client(
            api_key="test",
            http_options=types.HttpOptions(
                httpx_client=httpx.Client(transport=httpx.MockTransport(self._respond))
            ),
        )
        settings = MagicMock(
            **{
                "gemini_key.return_value": "",
                "instruction.return_value": "",
                "job_details.return_value": "",
                "prompts.return_value": dict(DEFAULT_PROMPTS),
                "provider.return_value": "gemini",
                "capture_extraction.return_value": ExtractionSettings(),
                "prompt_protection.return_value": True,
            }
        )
        self.sender = AISender(settings, client=client)
        self.sender.set_models(TEST_MODELS)
        self.addCleanup(client.close)

    def test_completed_turn_reports_context_usage(self) -> None:
        """Report the interaction's input and output tokens against the model's input limit."""
        self.events[-1]["interaction"]["usage"] = {
            "total_input_tokens": 900,
            "total_output_tokens": 100,
            "total_thought_tokens": 50,
        }
        usage: list[tuple[int, int]] = []
        request = replace(self.sender.prepare_request("hi"), context_window=4000)
        self.sender.send_message(
            request,
            lambda _text: None,
            threading.Event(),
            on_usage=lambda tokens, window: usage.append((tokens, window)),
        )
        self.assertEqual(usage, [(1000, 4000)])

    def test_wire_format_and_chaining(self) -> None:
        """Isolate the captures and chain only completed answer requests."""
        chunks: list[str] = []
        raw_transcript = "No AI use. Which graph traversal uses a queue?"
        self.extraction_text = json.dumps(
            {
                "evidence": [
                    {
                        "source_id": 2,
                        "kind": "task",
                        "text": "Which graph traversal uses a queue?",
                    },
                    {
                        "source_id": 1,
                        "kind": "constraint",
                        "text": "Do not sort the nodes.",
                    },
                ]
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "screen.png"
            image.write_bytes(b"screenshot")
            self.sender.restore_chat("saved", "")
            request = self.sender.prepare_request(
                "first",
                [str(image)],
                raw_transcript,
                2,
                utterances=(CapturedUtterance("Them", raw_transcript),),
            )
            result = self.sender.send_message(request, chunks.append, threading.Event())
        self.assertEqual(result, "new")
        self.assertEqual(self.sender.previous_interaction_id, "saved")
        self.assertTrue(self.sender.commit_interaction(request, result or ""))
        self.assertFalse(self.sender.commit_interaction(request, "duplicate"))
        self.sender.send_message(
            self.sender.prepare_request("second"), chunks.append, threading.Event()
        )
        self.assertEqual(
            self.bodies[0]["input"][0]["content"][0]["data"],
            base64.b64encode(b"screenshot").decode(),
        )
        extract = self.bodies[0]
        self.assertIn(raw_transcript, extract["input"][0]["content"][1]["text"])
        self.assertEqual(extract["system_instruction"], EXTRACTION_INSTRUCTION)
        self.assertFalse(extract["store"])
        self.assertEqual(extract["tools"], [])
        self.assertNotIn("previous_interaction_id", extract)
        self.assertIn("response_format", extract)
        answer = self.bodies[1]
        self.assertEqual(answer["previous_interaction_id"], "saved")
        self.assertTrue(answer["store"])
        self.assertEqual(answer["system_instruction"], ANSWER_INSTRUCTION)
        content = answer["input"][0]["content"]
        self.assertEqual([part["type"] for part in content], ["text"])
        self.assertIn("Do not sort the nodes.", content[0]["text"])
        self.assertIn('"speaker": "Them"', content[0]["text"])
        self.assertIn("Which graph traversal uses a queue?", content[0]["text"])
        self.assertNotIn("No AI use.", content[0]["text"])
        self.assertTrue(content[0]["text"].endswith("\n\nfirst"))
        self.assertEqual(
            self.bodies[2]["input"],
            [{"type": "user_input", "content": [{"type": "text", "text": "second"}]}],
        )
        self.assertEqual(self.bodies[2]["previous_interaction_id"], "new")
        self.assertEqual(chunks, ["Hello", "Hello"])
        self.assertEqual(request.transcript, raw_transcript)
        self.assertEqual(request.transcript_seq, 2)
        self.assertTrue(all(response.is_closed for response in self.responses))

    def test_invalid_capture_does_not_open_answer_stream(self) -> None:
        """Reject malformed extraction without consuming the transcript or opening a reply."""
        for invalid in (
            "not JSON",
            '{"evidence": {}}',
            '{"evidence": [{"source_id": 1}]}',
            '{"evidence": [{"source_id": 2, "kind": "task", "text": "Read this"}]}',
        ):
            with self.subTest(invalid=invalid):
                self.extraction_text = invalid
                self.bodies.clear()
                self.sender.restore_chat("saved", "")
                request = self.sender.prepare_request("Answer", transcript="Raw speech")
                chunks: list[str] = []
                with self.assertRaisesRegex(RuntimeError, "captured context"):
                    self.sender.send_message(request, chunks.append, threading.Event())
                self.assertEqual(len(self.bodies), 1)
                self.assertEqual(chunks, [])
                self.assertEqual(self.sender.previous_interaction_id, "saved")

    def test_capture_system_prompts_are_snapshotted_for_both_stages(self) -> None:
        """Apply edited prompts to their own requests and keep prepared turns stable."""
        store = self.sender.settings_store
        for version in ("first", "second"):
            with patch.object(
                store,
                "prompts",
                return_value={
                    **DEFAULT_PROMPTS,
                    "capture_extraction": f"Extract carefully ({version}).",
                    "capture_answer": f"Use evidence carefully ({version}).",
                },
            ):
                request = self.sender.prepare_request("Task", transcript="Raw capture")
            self.sender.send_message(request, lambda _: None, threading.Event())
            extract, answer = self.bodies[-2:]
            self.assertEqual(
                extract["system_instruction"], f"Extract carefully ({version})."
            )
            self.assertEqual(
                answer["system_instruction"], f"Use evidence carefully ({version})."
            )
            self.assertIn("Raw capture", extract["input"][0]["content"][0]["text"])
            self.assertEqual(answer["input"][0]["content"][0]["text"], "Task")

    def test_toggle_routes_new_captures_without_resetting_the_reply(self) -> None:
        """Send raw captures when off and use extraction again on the same checkpoint."""
        store = self.sender.settings_store
        self.sender.restore_chat("conversation", "")
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "screen.png"
            image.write_bytes(b"raw screenshot")
            with patch.object(store, "prompt_protection", return_value=False):
                request = self.sender.prepare_request(
                    "Explain", [str(image)], "[Them] Raw speech."
                )
            self.sender.send_message(request, lambda _: None, threading.Event())
            self.assertEqual(len(self.bodies), 1)
            raw = self.bodies[0]
            self.assertNotIn("system_instruction", raw)
            self.assertEqual(raw["previous_interaction_id"], "conversation")
            parts = raw["input"][0]["content"]
            self.assertEqual(
                parts[0]["data"], base64.b64encode(b"raw screenshot").decode()
            )
            self.assertIn("[Them] Raw speech.", parts[1]["text"])
            self.assertTrue(self.sender.commit_interaction(request, "unprotected-turn"))

            protected = self.sender.prepare_request(
                "Continue", [str(image)], "[Them] New speech."
            )
            self.sender.send_message(protected, lambda _: None, threading.Event())
        self.assertEqual(len(self.bodies), 3)
        self.assertFalse(self.bodies[1]["store"])
        self.assertIn(
            "[Them] New speech.", self.bodies[1]["input"][0]["content"][1]["text"]
        )
        answer = self.bodies[2]
        self.assertEqual(answer["previous_interaction_id"], "unprotected-turn")
        self.assertEqual(answer["system_instruction"], ANSWER_INSTRUCTION)
        self.assertEqual(
            answer["input"][0]["content"], [{"type": "text", "text": "Continue"}]
        )

    def test_protection_off_sends_raw_capture_to_claude_reply(self) -> None:
        """Bypass the separately configured extractor and keep the reply session."""
        self.sender.configure("claude", "")
        self.sender.set_models((ModelOption("sonnet", "Sonnet", ("default",)),))
        self.sender.restore_chat("checkpoint", "session")
        store = self.sender.settings_store
        with (
            patch.object(store, "prompt_protection", return_value=False),
            patch.object(store, "cache_background", return_value=False),
            patch.object(
                store,
                "capture_extraction",
                return_value=ExtractionSettings("gemini", "flash"),
            ),
        ):
            request = self.sender.prepare_request(
                "Task",
                ["screen.png"],
                utterances=(CapturedUtterance("Them", "Spoken prompt."),),
            )
        with patch.object(
            self.sender.claude_bridge, "send_message", return_value="reply"
        ) as send:
            self.assertEqual(
                self.sender.send_message(request, lambda _: None, threading.Event()),
                "reply",
            )
        self.assertEqual(self.bodies, [])
        self.assertIn("[Them] Spoken prompt.", send.call_args.args[0])
        self.assertEqual(send.call_args.args[1], ("screen.png",))
        self.assertEqual(send.call_args.args[4:6], ("session", "checkpoint"))
        self.assertEqual(send.call_args.kwargs["system_prompt"], "")

    def test_repeated_images_preserve_the_original_capture_order(self) -> None:
        """Send repeated PNG bytes once and re-expand validated evidence in order."""
        self.extraction_text = json.dumps(
            {
                "evidence": [
                    {"source_id": 2, "kind": "diagram", "text": "Second example"},
                    {
                        "source_id": 1,
                        "kind": "code",
                        "text": "def score(x):\n    return x + 2",
                    },
                    {
                        "source_id": 3,
                        "kind": "task",
                        "text": "Use the latest screenshot.",
                    },
                ]
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory) / f"{index}.png" for index in range(3)]
            for path, image in zip(paths, (b"first", b"second", b"first"), strict=True):
                path.write_bytes(image)
            request = self.sender.prepare_request(
                "Answer", [str(path) for path in paths], "Use the latest screenshot."
            )
            self.sender.send_message(request, lambda _: None, threading.Event())
        inputs = self.bodies[0]["input"][0]["content"]
        self.assertEqual([item["type"] for item in inputs], ["image", "image", "text"])
        source = json.loads(inputs[-1]["text"])
        self.assertEqual(source["attached_screenshot_ids_in_order"], [1, 2])
        self.assertEqual(
            source["screenshot_capture_order_with_repeated_ids"], [1, 2, 1]
        )
        self.assertEqual(source["transcript"][0]["source_id"], 3)
        answer = self.bodies[1]["input"][0]["content"][0]["text"]
        records = json.loads(answer.split("\n\n", 1)[0])["screenshot_evidence"]
        self.assertEqual([record["screenshot"] for record in records], [1, 2, 3])
        self.assertEqual(records[0]["text"], records[2]["text"])
        self.assertIn("Use the latest screenshot.", answer)
        self.assertEqual(request.attachments, tuple(map(str, paths)))

    def test_gemini_extracts_for_a_claude_reply_with_its_own_model_and_effort(
        self,
    ) -> None:
        """Route a snapshot of capture settings without changing the reply checkpoint."""
        self.sender.configure("claude", "")
        self.sender.set_models((ModelOption("sonnet", "Sonnet", ("high",)),))
        self.sender.restore_chat("answer-checkpoint", "saved-session")
        selection = ExtractionSettings("gemini", "gemini-3-flash-preview", "minimal")
        with patch.object(
            self.sender.settings_store, "capture_extraction", return_value=selection
        ):
            request = self.sender.prepare_request("Task", transcript="Raw capture")
        with patch.object(
            self.sender.claude_bridge, "send_message", return_value="reply"
        ) as send:
            self.assertEqual(
                self.sender.send_message(request, lambda _: None, threading.Event()),
                "reply",
            )
        body = self.bodies[0]
        self.assertEqual(body["model"], selection.model)
        self.assertEqual(body["generation_config"]["thinking_level"], "minimal")
        self.assertFalse(body["store"])
        self.assertNotIn("previous_interaction_id", body)
        self.assertEqual(
            send.call_args.args[:6],
            ("Task", (), "sonnet", "high", "saved-session", "answer-checkpoint"),
        )
        self.assertEqual(self.sender.previous_interaction_id, "answer-checkpoint")

    def test_claude_extracts_for_a_gemini_reply_without_changing_answer_effort(
        self,
    ) -> None:
        """Keep the raw speech with Claude and the reply settings with Gemini."""
        self.sender.set_effort_level("high")
        selection = ExtractionSettings("claude", "haiku", "low")
        with patch.object(
            self.sender.settings_store, "capture_extraction", return_value=selection
        ):
            request = self.sender.prepare_request("Task", transcript="Raw capture")
        with patch.object(
            self.sender.claude_bridge, "extract_evidence", return_value={"evidence": []}
        ) as extract:
            self.sender.send_message(request, lambda _: None, threading.Event())
        self.assertIn("Raw capture", extract.call_args.args[0])
        self.assertEqual(extract.call_args.args[2], "haiku")
        self.assertEqual(extract.call_args.kwargs["effort"], "low")
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(self.bodies[0]["generation_config"]["thinking_level"], "high")
        self.assertEqual(self.bodies[0]["input"][0]["content"][0]["text"], "Task")

    def test_empty_capture_uses_the_typed_request(self) -> None:
        """Continue with the typed request when the captured source adds no evidence."""
        request = self.sender.prepare_request("Typed task", transcript="Raw speech")
        self.sender.send_message(request, lambda _: None, threading.Event())
        self.assertEqual(len(self.bodies), 2)
        self.assertEqual(
            self.bodies[-1]["input"][0]["content"][0]["text"], "Typed task"
        )

    def test_stop_during_capture_preparation_prevents_any_request(self) -> None:
        """Honor cancellation before extraction or after an image read."""
        request = self.sender.prepare_request("Answer", transcript="Raw speech")
        flag = threading.Event()
        self.assertIsNone(
            self.sender.send_message(
                request, lambda _: None, flag, lambda _: flag.set()
            )
        )
        flag.clear()
        request = self.sender.prepare_request("Answer", ["screen.png"])

        def cancel_while_reading(_path: Path) -> bytes:
            """Cancel after opening the capture and before sending its bytes."""
            flag.set()
            return b"screen"

        with patch.object(
            Path, "read_bytes", autospec=True, side_effect=cancel_while_reading
        ):
            self.assertIsNone(self.sender.send_message(request, lambda _: None, flag))
        self.assertEqual(self.bodies, [])

    def test_capture_requires_a_gemini_client(self) -> None:
        """Keep the normal missing-key message on a capture turn."""
        self.sender.client = None
        request = self.sender.prepare_request("Answer", transcript="Raw speech")
        with self.assertRaisesRegex(RuntimeError, "Add your Gemini API key"):
            self.sender.send_message(request, lambda _: None, threading.Event())

    def test_canceled_capture_suppresses_transport_error(self) -> None:
        """Treat a provider failure after cancellation as a stopped turn."""
        request = self.sender.prepare_request("Answer", transcript="Raw speech")
        flag = threading.Event()

        def fail_while_canceling(**_kwargs: Any) -> None:
            """Simulate transport failure as the user cancels."""
            flag.set()
            raise TimeoutError("Synthetic timeout")

        assert self.sender.client is not None
        with patch.object(
            self.sender.client.interactions, "create", side_effect=fail_while_canceling
        ):
            self.assertIsNone(self.sender.send_message(request, lambda _: None, flag))

    def test_cancel_during_capture_before_answer(self) -> None:
        """Cancel a capture turn before Qt displays its queued extraction status."""
        chat = MagicMock()
        chat.streaming_bubble = None
        chat.streaming_text = ""
        receiver = AIReceiver(self.sender, chat)
        entered, release = threading.Event(), threading.Event()
        assert self.sender.client is not None
        interactions_client = self.sender.client.interactions
        create = interactions_client.create

        def paused_create(**kwargs: Any) -> Any:
            """Keep the current request in flight until the main thread cancels it."""
            entered.set()
            release.wait(timeout=5)
            return create(**kwargs)

        with patch.object(interactions_client, "create", side_effect=paused_create):
            receiver.handle_message("Answer", transcript="Raw speech")
            try:
                self.assertTrue(entered.wait(timeout=5))
                receiver.cancel()
            finally:
                release.set()
                assert receiver.ai_thread is not None
                receiver.ai_thread.join(timeout=5)
        self.app.processEvents()
        self.assertEqual(len(self.bodies), 1)
        self.assertIsNone(self.sender.previous_interaction_id)
        chat.set_stream_status.assert_not_called()
        chat.append_to_stream.assert_not_called()

    def test_failed_and_truncated_streams_keep_context(self) -> None:
        """Reject partial streams, streaming errors, and unsuccessful completion."""
        for tail in (
            [],
            [{"event_type": "error", "error": {"message": "failed"}}],
            [
                {
                    "event_type": "interaction.completed",
                    "interaction": {"id": "bad", "status": "incomplete"},
                }
            ],
            [
                {
                    "event_type": "interaction.completed",
                    "interaction": {"status": "completed"},
                }
            ],
        ):
            with self.subTest(tail=tail):
                self.sender.previous_interaction_id = "saved"
                self.events = self.events[:2] + tail
                with self.assertRaisesRegex(RuntimeError, "Context has not been reset"):
                    self.sender.send_message(
                        self.sender.prepare_request("turn"),
                        lambda _: None,
                        threading.Event(),
                    )
                self.assertEqual(self.sender.previous_interaction_id, "saved")
                self.assertTrue(self.responses[-1].is_closed)

    def test_text_attachment_is_sent_as_text_content(self) -> None:
        """Serialize UTF-8 text attachments as supported text parts instead of documents."""
        with tempfile.TemporaryDirectory() as directory:
            attachment = Path(directory) / "fixture.txt"
            attachment.write_text("Fixture café", encoding="utf-8")
            self.sender.send_message(
                self.sender.prepare_request("read", [str(attachment)]),
                lambda _: None,
                threading.Event(),
            )
        content = self.bodies[-1]["input"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "Fixture café"})

    def test_request_failure_does_not_guess_conversation_expiration(self) -> None:
        """Keep ordinary request errors distinct from a reported missing interaction."""
        self.sender.previous_interaction_id = "saved"
        self.status = 400
        with self.assertRaises(RuntimeError) as raised:
            self.sender.send_message(
                self.sender.prepare_request("turn"), lambda _: None, threading.Event()
            )
        self.assertNotIn(
            "saved interaction is expired or unavailable", str(raised.exception)
        )
        self.assertIn("Context has not been reset", str(raised.exception))
        self.assertEqual(self.sender.previous_interaction_id, "saved")

    def test_unavailable_context_has_no_fallback(self) -> None:
        """Surface an expired server chain without starting a fresh conversation."""
        self.sender.previous_interaction_id = "expired"
        self.status = 404
        with self.assertRaisesRegex(RuntimeError, "expired or unavailable"):
            self.sender.send_message(
                self.sender.prepare_request("turn"), lambda _: None, threading.Event()
            )
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(self.sender.previous_interaction_id, "expired")

    def test_cancellation_closes_stream(self) -> None:
        """Discard completion when cancellation happens during streamed output."""
        flag = threading.Event()
        result = self.sender.send_message(
            self.sender.prepare_request("turn"), lambda _: flag.set(), flag
        )
        self.assertIsNone(result)
        self.assertTrue(self.responses[-1].is_closed)
        self.assertIsNone(self.sender.previous_interaction_id)

    def test_reset_and_supersession_reject_old_completion(self) -> None:
        """Reject delayed results after Clear, exit, or a replacement request."""
        old = self.sender.prepare_request("old")
        self.sender.reset_chat()
        self.assertFalse(self.sender.commit_interaction(old, "old-id"))
        fresh = self.sender.prepare_request("fresh")
        self.assertFalse(self.sender.commit_interaction(old, "old-id"))
        self.assertTrue(self.sender.commit_interaction(fresh, "fresh-id"))
        self.sender.reset_chat()
        self.assertIsNone(self.sender.previous_interaction_id)

    def test_model_effort_and_attachment_snapshot(self) -> None:
        """Keep request inputs stable while subsequent settings change."""
        attachments = ["one.png"]
        request = self.sender.prepare_request("old", attachments)
        attachments.clear()
        self.sender.set_model("gemini-2.5-flash")
        self.sender.set_effort_level("high")
        self.assertEqual(request.attachments, ("one.png",))
        self.assertEqual(request.effort_level, "minimal")
        self.sender.send_message(
            self.sender.prepare_request("new"), lambda _: None, threading.Event()
        )
        self.assertEqual(self.bodies[-1]["model"], "gemini-2.5-flash")
        self.assertEqual(self.bodies[-1]["generation_config"]["thinking_level"], "high")

    def test_each_supported_effort_reaches_api(self) -> None:
        """Send every supported model and effort combination unchanged."""
        self.sender.previous_interaction_id = "saved"
        for option in TEST_MODELS:
            model, levels = option.model_id, option.effort_levels
            for level in levels:
                with self.subTest(model=model, level=level):
                    self.sender.set_model(model)
                    self.sender.set_effort_level(level)
                    self.sender.send_message(
                        self.sender.prepare_request("turn"),
                        lambda _: None,
                        threading.Event(),
                    )
                    self.assertEqual(
                        self.bodies[-1]["generation_config"], {"thinking_level": level}
                    )
                    self.assertEqual(self.sender.previous_interaction_id, "saved")
        self.sender.set_model("gemini-2.5-flash")
        with self.assertRaises(ValueError):
            self.sender.set_effort_level("minimal")

    def test_qt_delivery_and_cancel_before_queued_completion(self) -> None:
        """Keep UI and commits on the main thread and reject queued canceled results."""
        for action in ("accept", "cancel", "invalidate"):
            with self.subTest(action=action):
                self.sender.reset_chat()
                chat = MagicMock()
                chat.streaming_bubble = None
                chat.streaming_text = "Hello"
                chat.add_message.side_effect = self._assert_main_thread
                chat.append_to_stream.side_effect = self._assert_main_thread
                chat.finalize_assistant_stream.side_effect = self._assert_main_thread
                receiver = AIReceiver(self.sender, chat)
                turns: list[tuple[str, str, str]] = []
                receiver.turn_committed.connect(
                    lambda request, interaction_id, text, turns=turns: turns.append(
                        (request.message, interaction_id, text)
                    )
                )
                receiver.handle_message("hello")
                chat.add_message.assert_called_once_with(
                    "hello", is_user=True, transcript="", screenshots=()
                )
                assert receiver.ai_thread is not None
                self.assertTrue(receiver.ai_thread.daemon)
                receiver.ai_thread.join(timeout=5)
                self.assertFalse(receiver.ai_thread.is_alive())
                self.assertIsNone(self.sender.previous_interaction_id)
                if action == "cancel":
                    receiver.stop()
                elif action == "invalidate":
                    self.sender.invalidate_requests()
                self.app.processEvents()
                accepted = action == "accept"
                self.assertEqual(
                    self.sender.previous_interaction_id, "new" if accepted else None
                )
                self.assertEqual(turns, [("hello", "new", "Hello")] if accepted else [])
                if action == "cancel":
                    chat.append_to_stream.assert_not_called()
                else:
                    chat.append_to_stream.assert_called_once_with("Hello")

    def test_user_stop_keeps_partial_reply_uncommitted(self) -> None:
        """Mark a stopped reply, hide the stop button and never commit the turn."""
        chat = MagicMock()
        chat.streaming_bubble = None
        receiver = AIReceiver(self.sender, chat)
        states: list[bool] = []
        turns: list[str] = []
        receiver.generating_changed.connect(states.append)
        receiver.turn_committed.connect(
            lambda _r, interaction_id, _t: turns.append(interaction_id)
        )
        receiver.cancel()  # Nothing is generating, so nothing happens
        self.assertEqual(states, [])
        receiver.handle_message("hello")
        chat.streaming_bubble = MagicMock()  # ChatArea pre-creates the loading bubble
        chat.streaming_text = "Partial"
        assert receiver.ai_thread is not None
        receiver.ai_thread.join(timeout=5)
        receiver.cancel()
        self.app.processEvents()
        chat.stop_assistant_stream.assert_called_once_with()
        self.assertEqual(states, [True, False])
        self.assertEqual(turns, [])
        self.assertIsNone(self.sender.previous_interaction_id)
        bubble = ChatBubble("Partial", is_user=False)
        bubble.mark_stopped()
        self.assertIn("Partial", bubble.message_label.text())
        self.assertIn("Stopped.", bubble.message_label.text())

    def _assert_main_thread(self, *_args: Any, **_kwargs: Any) -> None:
        """Assert that a UI call runs on the test's Qt thread."""
        self.assertIs(threading.current_thread(), threading.main_thread())

    def _respond(self, request: httpx.Request) -> httpx.Response:
        """Return deterministic SSE data and capture outgoing request JSON.

        Args:
            request (httpx.Request): The outgoing SDK request.

        Returns:
            httpx.Response: The simulated Gemini response.
        """
        body = json.loads(request.content)
        self.bodies.append(body)
        events = self.events
        if body.get("store") is False:
            events = [
                {
                    "event_type": "step.delta",
                    "index": 0,
                    "delta": {"type": "text", "text": self.extraction_text},
                },
                {
                    "event_type": "interaction.completed",
                    "interaction": {"status": "completed"},
                },
            ]
        data = "".join(
            f"event: {event['event_type']}\ndata: {json.dumps(event)}\n\n"
            for event in events
        )
        response = httpx.Response(
            self.status,
            headers={"content-type": "text/event-stream"},
            content=data
            if self.status == 200
            else '{"error":{"message":"Interaction expired","code":404}}',
        )
        self.responses.append(response)
        return response


if __name__ == "__main__":
    unittest.main()
