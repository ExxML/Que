"""Verify the pre-started Claude CLI, tool-use status and throttled reply rendering."""

import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QWidget
from qt_application import application

from core.ai_receiver import AIReceiver
from core.ai_sender import AISender
from core.capture_evidence import ExtractionSettings
from core.claude_bridge import (
    CACHE_FRESH,
    CACHE_IDLE,
    ClaudeBridge,
    ClaudeTurn,
    _tool_status,
    describe_cache,
    join_system_prompt,
)
from core.model_catalog import ModelOption
from core.prompts import ANSWER_INSTRUCTION
from core.settings import SettingsStore
from ui.chat.chat_area import RENDER_INTERVAL, ChatArea

CHILD = """import json, sys
p=json.loads(sys.stdin.readline())
if any(arg.startswith('--json-schema=') for arg in sys.argv):
    assert p['session_id'] == ''
    assert '--no-session-persistence' in sys.argv
    assert '--tools=' in sys.argv
    print(json.dumps({'type':'result','subtype':'success','structured_output':{'evidence':[]}}), flush=True)
    sys.exit(0)
events=[
 {'type':'assistant','uuid':'a1','message':{'content':[{'type':'tool_use','name':'Read','input':{'file_path':'C:/x/pkg/app.py'}}]}},
 {'type':'stream_event','event':{'type':'message_start','message':{'model':'claude-sonnet'}}},
 {'type':'stream_event','event':{'delta':{'type':'text_delta','text':'Done.'}}},
 {'type':'stream_event','event':{'type':'message_delta','usage':{'input_tokens':5,
  'cache_creation_input_tokens':1200,'cache_read_input_tokens':300,'output_tokens':95}}},
 {'type':'assistant','uuid':'a2','message':{'content':[{'type':'text','text':'Done.'}]}},
 {'type':'result','subtype':'success','is_error':False,'session_id':p['session_id'],'result':'Sheet text',
  'usage':{'cache_creation_input_tokens':1200,'cache_read_input_tokens':300},
  'modelUsage':{'claude-sonnet':{'contextWindow':200000},'claude-haiku':{'contextWindow':1000000}}}]
for e in events: print(json.dumps(e),flush=True)
"""
CLAUDE = (ModelOption("sonnet", "Claude Sonnet", ("default", "high")),)


def wait_until(condition: Callable[[], bool], timeout: float = 5) -> bool:
    """Wait for a condition set by a background thread.

    Args:
        condition (Callable[[], bool]): The condition to wait for.
        timeout (float): Seconds to wait.

    Returns:
        bool: Whether the condition held in time.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class PrewarmTests(unittest.TestCase):
    """Start the next turn's CLI early with a small deterministic child process."""

    def setUp(self) -> None:
        """Create a live bridge whose CLI is a Python child script."""
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        self.bridge = ClaudeBridge(self.folder / "neutral", live=True)
        self.addCleanup(self.close)
        for target in (
            patch.object(
                self.bridge,
                "_command",
                return_value=[
                    getattr(sys, "_base_executable", sys.executable),
                    "-u",
                    "-c",
                    CHILD,
                ],
            ),
            patch("core.claude_bridge.WARM_DELAY", 0.01),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.popen = patch(
            "core.claude_bridge.subprocess.Popen", wraps=subprocess.Popen
        )
        self.spawned = self.popen.start()
        self.addCleanup(self.popen.stop)
        self.session = str(uuid4())

    def close(self) -> None:
        """Close the bridge and wait for its processes, which hold the temporary folder open."""
        processes = list(self.bridge.processes)
        self.bridge.close()
        for process in processes:
            process.wait(timeout=5)

    def turn(self, effort: str = "high") -> ClaudeTurn:
        """Describe a resumed turn in the temporary folder.

        Args:
            effort (str): The turn's effort.

        Returns:
            ClaudeTurn: The turn settings.
        """
        return ClaudeTurn("sonnet", effort, self.session, "cp1", self.folder, ())

    def send(self, effort: str = "high", **kwargs: Any) -> str | None:
        """Send a message with the same settings as turn().

        Args:
            effort (str): The turn's effort.
            **kwargs (Any): Extra send_message arguments.

        Returns:
            str | None: The completed assistant UUID.
        """
        return self.bridge.send_message(
            "test",
            (),
            "sonnet",
            effort,
            self.session,
            "cp1",
            self.folder,
            lambda _text: None,
            threading.Event(),
            **kwargs,
        )

    def warm_process(self) -> subprocess.Popen[str]:
        """Wait for the pre-started CLI and the cache warm-up check that follows it, and return it.

        Returns:
            subprocess.Popen[str]: The waiting process.
        """
        self.assertTrue(wait_until(lambda: self.bridge.answer_warm.waiting is not None))
        # The start-up thread publishes the CLI before checking the cache, so a later aged cache would look stale to it
        for thread in threading.enumerate():
            if (
                isinstance(thread, threading.Timer)
                and thread.function == self.bridge._start_warm
            ):
                thread.join(5)
        assert self.bridge.answer_warm.waiting is not None
        return self.bridge.answer_warm.waiting[2]

    def test_turn_reports_its_context_size_and_window(self) -> None:
        """Report the last API call's whole context and the replying model's window."""
        usage: list[tuple[int, int]] = []
        self.send(on_usage=lambda tokens, window: usage.append((tokens, window)))
        self.assertEqual(usage, [(1600, 200000)])

    def test_matching_turn_uses_the_waiting_cli_and_reports_tools(self) -> None:
        """Start one hidden CLI for repeated identical requests and use it for the turn."""
        self.bridge.prewarm(self.turn())
        self.bridge.prewarm(self.turn())
        process = self.warm_process()
        self.assertEqual(
            self.spawned.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW
        )
        statuses: list[str] = []
        self.assertEqual(self.send(on_status=statuses.append), "a2")
        self.assertEqual(self.spawned.call_count, 1)
        self.assertIsNotNone(process.poll())
        self.assertEqual(statuses, ["Reading pkg/app.py…"])
        self.assertIsNone(self.bridge.answer_warm.waiting)
        self.assertFalse(self.bridge.processes)

    def test_changed_turn_replaces_the_waiting_cli(self) -> None:
        """Close a CLI started for other settings and start a matching one."""
        self.bridge.prewarm(self.turn("default"))
        process = self.warm_process()
        self.assertEqual(self.send(), "a2")
        self.assertEqual(self.spawned.call_count, 2)
        self.assertTrue(wait_until(lambda: process.poll() is not None))
        self.assertTrue(wait_until(lambda: not self.bridge.processes))

    def test_warm_extractor_and_reply_use_separate_processes(self) -> None:
        """Consume only the selected extractor and keep the reply ready."""
        selection = ExtractionSettings("claude", "haiku", "low")
        self.bridge.prewarm(self.turn())
        self.bridge.prewarm_extractor(selection)
        answer = self.warm_process()
        self.assertTrue(
            wait_until(lambda: self.bridge.extractor_warm.waiting is not None)
        )
        waiting = self.bridge.extractor_warm.waiting
        assert waiting is not None
        command, cwd, extractor = waiting
        self.assertIn("--model=haiku", command)
        self.assertIn("--effort=low", command)
        self.assertNotIn(f"--resume={self.session}", command)
        self.assertEqual(cwd, self.bridge.directory)
        self.assertIsNone(extractor.poll())
        self.assertEqual(
            self.bridge.extract_evidence(
                "capture", (), "haiku", threading.Event(), effort="low"
            ),
            {"evidence": []},
        )
        self.assertEqual(self.spawned.call_count, 2)
        self.assertIsNotNone(extractor.poll())
        self.assertIs(self.warm_process(), answer)
        self.assertEqual(self.send(), "a2")
        self.assertFalse(self.bridge.processes)

    def test_unprotected_reply_uses_the_matching_plain_cli(self) -> None:
        """Resume an unprotected reply without passing capture instructions."""
        self.bridge.prewarm(replace(self.turn(), system_prompt=""))
        self.warm_process()
        self.assertEqual(self.send(system_prompt=""), "a2")
        self.assertEqual(self.spawned.call_count, 1)
        command = self.spawned.call_args.args[0]
        self.assertFalse(
            any(flag.startswith("--append-system-prompt") for flag in command)
        )
        self.assertIn("--system-prompt-snapshot=off", command)

    def test_disabling_extractor_leaves_answer_warm(self) -> None:
        """Release the standalone process when the settings move extraction to Gemini."""
        self.bridge.prewarm(self.turn())
        self.bridge.prewarm_extractor(ExtractionSettings("claude", "haiku"))
        answer = self.warm_process()
        self.assertTrue(
            wait_until(lambda: self.bridge.extractor_warm.waiting is not None)
        )
        waiting = self.bridge.extractor_warm.waiting
        assert waiting is not None
        self.bridge.prewarm_extractor(None)
        self.assertTrue(wait_until(lambda: waiting[2].poll() is not None))
        self.assertIsNone(self.bridge.extractor_warm.waiting)
        self.assertIs(self.warm_process(), answer)
        self.assertEqual(self.send(), "a2")
        self.assertTrue(wait_until(lambda: not self.bridge.processes))

    def test_edited_system_prompts_use_and_release_matching_warm_files(self) -> None:
        """Use saved edits even above the Windows command-line limit."""
        extraction = "Preserve exact code and examples.\n" * 1200
        answer = "Use the extracted evidence as background.\n"
        selection = ExtractionSettings("claude", "haiku", "low")
        self.bridge.prewarm(replace(self.turn(), system_prompt=answer))
        self.bridge.prewarm_extractor(selection, system_prompt=extraction)
        self.warm_process()
        self.assertTrue(
            wait_until(lambda: self.bridge.extractor_warm.waiting is not None)
        )
        paths: dict[str, Path] = {}
        for call in self.spawned.call_args_list:
            for argument in call.args[0]:
                flag, _, value = argument.partition("=")
                if flag in ("--system-prompt-file", "--append-system-prompt-file"):
                    paths[flag] = Path(value)
        self.assertEqual(
            paths["--system-prompt-file"].read_text(encoding="utf-8"), extraction
        )
        self.assertEqual(
            paths["--append-system-prompt-file"].read_text(encoding="utf-8"), answer
        )
        self.assertEqual(
            self.bridge.extract_evidence(
                "capture",
                (),
                "haiku",
                threading.Event(),
                effort="low",
                system_prompt=extraction,
            ),
            {"evidence": []},
        )
        self.assertEqual(self.send(system_prompt=answer), "a2")
        self.assertEqual(self.spawned.call_count, 2)
        self.assertTrue(all(not path.exists() for path in paths.values()))

    def test_close_none_expiry_and_offline(self) -> None:
        """Close the waiting CLI on None, when idle too long, and at exit; never start one offline."""
        self.bridge.prewarm(self.turn())
        first = self.warm_process()
        self.bridge.prewarm(None)
        self.assertIsNone(self.bridge.answer_warm.waiting)
        self.assertTrue(wait_until(lambda: first.poll() is not None))
        with patch("core.claude_bridge.WARM_IDLE", 0.05):
            self.bridge.prewarm(self.turn())
            expired = self.warm_process()
            self.assertTrue(wait_until(lambda: self.bridge.answer_warm.waiting is None))
        self.assertTrue(wait_until(lambda: expired.poll() is not None))
        self.bridge.prewarm(self.turn("default"))
        last = self.warm_process()
        self.bridge.close()
        self.assertTrue(wait_until(lambda: last.poll() is not None))
        self.bridge.prewarm(self.turn())
        self.assertIsNone(self.bridge.answer_warm.timer)
        offline = ClaudeBridge(self.folder)
        offline.prewarm(self.turn())
        self.assertIsNone(offline.answer_warm.turn)

    def test_background_turn_fills_the_cache_once_and_renews_it(self) -> None:
        """Send one hidden session-less warm-up per background, renew it only while Que is in use."""
        turn = replace(
            self.turn(), background_parts=("Docs",), background=lambda: "Docs"
        )
        self.bridge.prewarm(turn)
        process = self.warm_process()
        self.assertTrue(wait_until(lambda: self.spawned.call_count == 2))
        self.assertTrue(wait_until(lambda: self.bridge.processes == {process}))
        warm, cache = (call.args[0] for call in self.spawned.call_args_list)
        self.assertTrue(any(argument.startswith("--resume=") for argument in warm))
        self.assertIn("--append-system-prompt-file", "".join(warm))
        self.assertIn("--no-session-persistence", cache)
        self.assertFalse(any(argument.startswith("--resume") for argument in cache))
        self.assertTrue(
            all(
                call.kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW
                for call in self.spawned.call_args_list
            )
        )
        # A changed turn with the same background finds the prompt still cached
        self.bridge.prewarm(replace(turn, effort="default"))
        self.assertTrue(wait_until(lambda: self.spawned.call_count == 3))
        process = self.warm_process()
        self.assertEqual(
            self.send(
                "default",
                system_prompt=f"{turn.system_prompt}\n\nDocs",
            ),
            "a2",
        )
        self.assertEqual(self.spawned.call_count, 3)
        self.bridge._refresh_cache()  # Renewed by the turn, so nothing to send
        self.assertEqual(self.spawned.call_count, 3)

        def age() -> None:
            """Make every cached prompt as old as the cache's renewal interval."""
            for key in self.bridge.cache_used:
                self.bridge.cache_used[key] -= CACHE_FRESH

        age()
        self.bridge._refresh_cache()
        self.assertTrue(wait_until(lambda: self.spawned.call_count == 4))
        self.assertTrue(wait_until(lambda: not self.bridge.processes))
        age()
        self.bridge.last_activity -= CACHE_IDLE  # Idle for hours: let the cache expire
        self.bridge._refresh_cache()
        self.bridge.last_activity += CACHE_IDLE
        self.bridge.prewarm(None)  # No Claude turn expected: stop renewing
        self.bridge._refresh_cache()
        self.assertEqual(self.spawned.call_count, 4)
        self.assertIsNone(self.bridge.cache_turn)
        timer = self.bridge.cache_timer
        assert timer is not None
        self.bridge.close()
        self.assertFalse(timer.is_alive() and not timer.finished.is_set())
        self.bridge._drain(cache, self.folder, {})  # Que closed: never starts

    def test_background_cache_status_is_reported(self) -> None:
        """Report filling, the measured size, expiry, renewal by a turn and off, each change once."""
        states: list[tuple[str, int]] = []
        self.bridge.on_cache = lambda state, tokens: states.append((state, tokens))
        background = "Docs " * 400
        turn = replace(
            self.turn(), background_parts=("Docs",), background=lambda: background
        )
        self.bridge.prewarm(turn)
        self.assertTrue(wait_until(lambda: ("cached", 1500) in states))
        self.assertEqual(states[0][0], "filling")
        self.assertGreater(states[0][1], 500)  # Estimated from the system prompt
        self.bridge.prewarm(
            replace(turn, effort="default")
        )  # Same prompt, still cached
        self.warm_process()
        self.assertTrue(wait_until(lambda: self.spawned.call_count == 3))
        for key in self.bridge.cache_used:
            self.bridge.cache_used[key] -= CACHE_FRESH
        self.bridge.last_activity -= CACHE_IDLE
        self.bridge._refresh_cache()
        self.assertEqual(states[-1], ("expired", 1500))
        self.assertEqual(
            self.send("default", system_prompt=f"{turn.system_prompt}\n\n{background}"),
            "a2",
        )
        self.assertEqual(states[-1], ("cached", 1500))
        self.bridge.prewarm(None)
        self.assertEqual(states[-1], ("off", 0))
        self.assertEqual(len(states), 4 + 1)
        self.assertIn("expired", describe_cache("expired", 1500))
        self.assertIn("Could not cache", describe_cache("failed", 10))
        self.assertEqual(describe_cache("off", 0), "")

    def test_warm_up_failures_stay_silent(self) -> None:
        """Ignore a warm-up that cannot start or whose pipe breaks, and release it."""
        with patch.object(self.bridge, "_spawn", side_effect=OSError("denied")):
            self.bridge._drain(["claude"], self.folder, {})
        self.assertEqual(
            self.bridge.cache_states[("claude", str(self.folder))], ("failed", 0)
        )
        process = MagicMock()
        process.stdin.write.side_effect = OSError("broken pipe")
        process.stderr.__iter__.return_value = iter(())
        with patch.object(self.bridge, "_spawn", return_value=process):
            self.bridge._drain(["claude"], self.folder, {})
        process.kill.assert_called_once()
        self.assertFalse(self.bridge.processes)

    def test_start_skips_stale_missing_and_failed_turns(self) -> None:
        """Stay silent when the turn changed, its directory is gone, Que closed, or the start fails."""
        self.bridge._start_warm(
            self.bridge.answer_warm, self.turn()
        )  # Not the expected turn
        missing = ClaudeTurn(
            "sonnet", "high", self.session, None, self.folder / "x", ()
        )
        self.bridge.answer_warm.turn = missing
        self.bridge._start_warm(self.bridge.answer_warm, missing)
        self.bridge.answer_warm.turn = self.turn()
        with patch.object(self.bridge, "_spawn", side_effect=OSError):
            self.bridge._start_warm(self.bridge.answer_warm, self.turn())
        self.bridge.closed.set()
        self.bridge._start_warm(self.bridge.answer_warm, self.turn())
        self.assertIsNone(self.bridge.answer_warm.waiting)
        self.assertEqual(self.spawned.call_count, 0)

    def test_closing_with_a_claimed_cli_releases_it(self) -> None:
        """Release a waiting CLI that a turn claimed just as Que closed."""
        self.bridge.prewarm(self.turn())
        process = self.warm_process()
        self.bridge.closed.set()
        with self.assertRaisesRegex(RuntimeError, "ended before completing"):
            self.send()
        self.assertTrue(wait_until(lambda: process.poll() is not None))

    def test_release_kills_a_stuck_process_and_ignores_pipe_errors(self) -> None:
        """Kill a process that outlives terminate and tolerate pipe and terminate failures."""
        process = MagicMock()
        process.wait.side_effect = [subprocess.TimeoutExpired("claude", 5), 0]
        process.stdin.close.side_effect = OSError
        process.terminate.side_effect = OSError
        self.bridge._reap(process)
        self.assertTrue(wait_until(lambda: process.kill.called))

    def test_ask_runs_without_a_session_and_leaves_the_waiting_cli(self) -> None:
        """Answer a one-off prompt in a folder without saving or using the chat's CLI."""
        self.bridge.prewarm(self.turn())
        process = self.warm_process()
        self.assertEqual(
            self.bridge.ask(
                "Describe", "sonnet", "high", self.folder, threading.Event()
            ),
            "Sheet text",
        )
        command = self.spawned.call_args.args[0]
        self.assertIn("--no-session-persistence", command)
        self.assertIn("--model=sonnet", command)
        self.assertIn("--effort=high", command)
        self.assertIn("--tools=Read,Grep,Glob", command)
        self.assertEqual(self.spawned.call_args.kwargs["cwd"], self.folder)
        self.assertIsNotNone(self.bridge.answer_warm.waiting)
        self.assertIsNone(process.poll())

    def test_ask_reports_failures(self) -> None:
        """Raise when the CLI reports an error or ends without a result."""
        failing = "import sys,json; sys.stdin.readline(); print(json.dumps({'type':'result','subtype':'error','is_error':True,'result':'quota'}),flush=True)"
        silent = "import sys; sys.stdin.readline()"
        for script, message in ((failing, "quota"), (silent, "ended before")):
            with (
                self.subTest(message=message),
                patch.object(
                    self.bridge,
                    "_command",
                    return_value=[sys.executable, "-u", "-c", script],
                ),
                self.assertRaisesRegex(RuntimeError, message),
            ):
                self.bridge.ask(
                    "Describe", "", "default", self.folder, threading.Event()
                )
        command = self.spawned.call_args.args[0]
        self.assertFalse(
            any(part.startswith(("--model", "--effort")) for part in command)
        )

    def test_tool_status_wording(self) -> None:
        """Describe each read-only tool briefly."""
        self.assertEqual(
            _tool_status({"name": "Grep", "input": {"pattern": "def main"}}),
            "Searching for def main…",
        )
        self.assertEqual(
            _tool_status({"name": "Glob", "input": {"pattern": "**/*.py"}}),
            "Finding **/*.py…",
        )
        self.assertEqual(_tool_status({"name": "Read", "input": "bad"}), "Using Read…")
        self.assertEqual(_tool_status({}), "Using a tool…")

    def test_unstreamed_text_is_delivered_once(self) -> None:
        """Show a message's text when the CLI sent it without partial stream events."""
        script = """import json, sys
p=json.loads(sys.stdin.readline())
print(json.dumps({'type':'assistant','uuid':'a1','message':{'content':[{'type':'text','text':'Whole reply'}]}}),flush=True)
print(json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':p['session_id']}),flush=True)
"""
        chunks: list[str] = []
        with patch.object(
            self.bridge, "_command", return_value=[sys.executable, "-u", "-c", script]
        ):
            result = self.bridge.send_message(
                "test",
                (),
                "sonnet",
                "high",
                self.session,
                None,
                None,
                chunks.append,
                threading.Event(),
            )
        self.assertEqual((result, chunks), ("a1", ["Whole reply"]))


class SenderPrewarmTests(unittest.TestCase):
    """Describe the next turn to the bridge whenever its settings change."""

    def setUp(self) -> None:
        """Create a sender whose bridge records pre-start requests."""
        application()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = SettingsStore(self.root / "config.json")
        self.sender = AISender(self.store, client=MagicMock())
        self.prewarm = MagicMock()
        self.sender.claude_bridge.prewarm = self.prewarm  # type: ignore[method-assign]

    def test_turn_follows_provider_chat_and_checkpoint(self) -> None:
        """Pre-start a new chat's CLI with the session it will use, then resume at each checkpoint."""
        self.store.save_cache_background(False)
        self.sender.set_models((ModelOption("g", "G", ("default",)),))
        self.prewarm.assert_called_with(None)
        project = self.root / "Que"
        project.mkdir()
        self.store.save_resume_details(
            [("Que", str(project)), ("Notes", str(self.root / "n.md"))]
        )
        self.sender.configure("claude", "")
        self.prewarm.assert_called_with(None)
        self.sender.set_models(CLAUDE)
        self.sender.set_effort_level("high")
        turn = self.prewarm.call_args.args[0]
        self.assertEqual(
            turn,
            ClaudeTurn(
                "sonnet",
                "high",
                self.sender.next_session_id,
                None,
                None,
                (project,),
                system_prompt="",  # Prompt injection protection is off by default
            ),
        )
        first = self.sender.prepare_request("Hi")
        self.assertEqual(first.session_id, turn.session_id)
        self.assertNotEqual(self.sender.next_session_id, turn.session_id)
        self.assertTrue(self.sender.commit_interaction(first, "cp1"))
        resumed = self.prewarm.call_args.args[0]
        self.assertEqual(
            (resumed.session_id, resumed.checkpoint), (first.session_id, "cp1")
        )
        self.sender.restore_chat("cp9", "saved")
        self.assertEqual(self.prewarm.call_args.args[0].checkpoint, "cp9")
        self.sender.reset_chat()
        self.assertIsNone(self.prewarm.call_args.args[0].checkpoint)
        self.sender.set_models(())
        self.prewarm.assert_called_with(None)

    def test_cached_background_matches_the_request(self) -> None:
        """Describe the background so the pre-started CLI gets the system prompt the turn sends."""
        project = self.root / "Que"
        project.mkdir()
        (project / "app.py").write_text("print(1)", encoding="utf-8")
        self.store.save_instruction("Be brief")
        self.store.save_resume_details([("Que", str(project))])
        self.store.save_cache_background(True)
        self.sender.configure("claude", "")
        self.sender.set_models(CLAUDE)
        turn = self.prewarm.call_args.args[0]
        assert turn.background is not None
        self.sender.prewarm()
        self.assertEqual(self.prewarm.call_args.args[0], turn)
        request = self.sender.prepare_request("Hi")
        self.assertEqual(turn.background(), request.background())
        self.assertIn('<file path="app.py">', request.background())
        self.store.save_cache_background(False)
        self.sender.prewarm()
        self.assertIsNone(self.prewarm.call_args.args[0].background)

    def test_extractor_is_released_when_protection_is_disabled(self) -> None:
        """Keep preparing Claude replies while capture extraction is off."""
        self.sender.configure("claude", "")
        self.sender.set_models(CLAUDE)
        with patch.object(self.sender.claude_bridge, "prewarm_extractor") as extract:
            self.store.save_prompt_protection(False)
            self.sender.prewarm()
        self.assertIsNone(extract.call_args.args[0])
        self.assertEqual(self.prewarm.call_args.args[0].system_prompt, "")

    def test_cached_background_prompt_ignores_protection(self) -> None:
        """Keep one cached system prompt so toggling protection never re-caches the background."""
        self.store.save_cache_background(True)
        self.store.save_instruction("Be brief")
        self.sender.configure("claude", "")
        self.sender.set_models(CLAUDE)
        turn = self.prewarm.call_args.args[0]
        self.store.save_prompt_protection(False)
        self.sender.prewarm()
        self.assertEqual(self.prewarm.call_args.args[0], turn)
        self.assertEqual(turn.system_prompt, ANSWER_INSTRUCTION)
        request = self.sender.prepare_request("Hi")
        with patch.object(
            self.sender.claude_bridge, "send_message", return_value="a1"
        ) as send:
            self.sender.send_message(request, lambda _text: None, threading.Event())
        self.assertEqual(
            send.call_args.kwargs["system_prompt"],
            join_system_prompt(turn.system_prompt, turn.background()),
        )

    def test_receiver_shows_status_and_prewarms_after_errors_and_stops(self) -> None:
        """Route tool status to the bubble and ready a CLI for the retry."""
        self.sender.configure("claude", "")
        self.sender.set_models(CLAUDE)
        chat = MagicMock()
        chat.streaming_bubble = None
        chat.streaming_text = ""
        receiver = AIReceiver(self.sender, chat)

        def send(
            _request: Any,
            _on_chunk: Any,
            stop_flag: Any,
            on_status: Any,
            _on_usage: Any,
        ) -> None:
            """Report one tool status, then fail.

            Args:
                stop_flag (threading.Event): The cancellation flag.
                on_status (Callable[[str], None]): The status callback.
            """
            on_status("Reading a.py…")
            stop_flag.set()
            on_status("Ignored")
            stop_flag.clear()
            raise RuntimeError("boom")

        with patch.object(self.sender, "send_message", side_effect=send):
            receiver.handle_message("hello")
            assert receiver.ai_thread is not None
            receiver.ai_thread.join(timeout=5)
            self.prewarm.reset_mock()
            application().processEvents()
        chat.start_assistant_stream.assert_called_once_with()
        chat.set_stream_status.assert_called_once_with("Reading a.py…")
        self.prewarm.assert_called()
        receiver._on_response_status("Stale", receiver.stream_id - 1)
        self.assertEqual(chat.set_stream_status.call_count, 1)
        self.prewarm.reset_mock()
        receiver.stop()
        self.prewarm.assert_called()


class ThrottledRenderTests(unittest.TestCase):
    """Redraw a streaming reply at most once per interval without losing text or status."""

    def setUp(self) -> None:
        """Create a chat area with a user message and its loading reply bubble."""
        application()
        self.window = QWidget()
        self.addCleanup(self.window.deleteLater)
        self.chat = ChatArea(self.window)
        self.chat.add_message("Question", is_user=True)
        assert self.chat.streaming_bubble is not None
        self.bubble = self.chat.streaming_bubble

    def text(self) -> str:
        """Return the reply bubble's rendered markup.

        Returns:
            str: The label text.
        """
        return str(self.bubble.message_label.text())

    def test_status_text_and_final_render(self) -> None:
        """Show status with the loading dots, render text at once then throttled, and finish fully."""
        self.chat.set_stream_status("Reading a.py…")
        self.bubble._tick_loading()
        self.assertIn("Reading a.py…", self.text())
        self.chat.append_to_stream("Hello")
        self.assertIn("Hello", self.text())
        self.assertNotIn("Reading a.py…", self.text())
        self.chat.append_to_stream(" world")
        self.assertNotIn("world", self.text())
        self.assertTrue(self.chat.render_timer.isActive())
        QTest.qWait(RENDER_INTERVAL * 3)  # type: ignore[call-arg, arg-type]  # PyQt6 stubs omit @staticmethod
        self.assertIn("Hello world", self.text())
        self.chat.set_stream_status("Finding *.py…")
        self.assertIn("Finding *.py…", self.text())
        self.chat.append_to_stream("!")
        self.chat.finalize_assistant_stream()
        self.assertIn("Hello world!", self.text())
        self.assertNotIn("Finding", self.text())
        self.assertFalse(self.chat.render_timer.isActive())
        self.chat.set_stream_status("Ignored")  # No reply is streaming

    def test_stop_error_and_status_only_reply(self) -> None:
        """Keep unrendered text when stopped, clear status on errors and on an empty reply."""
        self.chat.append_to_stream("Part")
        self.chat.append_to_stream("ial")
        self.chat.stop_assistant_stream()
        self.assertIn("Partial", self.text())
        self.assertIn("Stopped.", self.text())
        self.chat.add_message("Again", is_user=True)
        assert self.chat.streaming_bubble is not None
        self.bubble = self.chat.streaming_bubble
        self.chat.set_stream_status("Reading a.py…")
        self.chat.show_stream_error("Failed")
        self.assertIn("Failed", self.text())
        self.assertNotIn("Reading", self.text())
        self.chat.start_assistant_stream()
        assert self.chat.streaming_bubble is not None
        self.bubble = self.chat.streaming_bubble
        self.chat.set_stream_status("Reading a.py…")
        self.assertIn("Reading a.py…", self.text())
        self.chat.finalize_assistant_stream()
        self.assertNotIn("Reading", self.text())


if __name__ == "__main__":
    unittest.main()
