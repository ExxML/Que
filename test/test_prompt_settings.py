"""Edit, reset, save, back up and send the prompts listed in Settings > Prompts."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_settings_page import UNWRITABLE, SettingsTestCase

from core.ai_sender import InteractionRequest
from core.capture_evidence import CaptureEvidence
from core.prompts import DEFAULT_PROMPTS, PROMPTS, fill, missing_markers
from core.settings import SettingsStore


class PromptStoreTests(unittest.TestCase):
    """Keep only edited prompts and ignore saved text that lost its markers."""

    def setUp(self) -> None:
        """Use an empty settings file."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SettingsStore(Path(directory.name) / "config.json")

    def test_defaults_edits_and_resets(self) -> None:
        """Start from the defaults, save an edit, and forget it once reset."""
        self.assertEqual(self.store.prompts(), dict(DEFAULT_PROMPTS))
        self.store.save_prompt("transcript", "Heard: {transcript}\n{message}")
        self.assertEqual(
            self.store.prompts()["transcript"], "Heard: {transcript}\n{message}"
        )
        self.store.save_prompt("transcript", PROMPTS["transcript"].default)
        self.assertEqual(self.store.data["prompts"], {})

    def test_broken_saved_prompts_fall_back_to_defaults(self) -> None:
        """Never send saved text that is empty, the wrong type or missing a marker."""
        self.store.data["prompts"] = {
            "transcript": "No markers",
            "instructions": "   ",
            "missing_detail": 3,
            "unknown": "Ignored",
        }
        self.assertEqual(self.store.prompts(), dict(DEFAULT_PROMPTS))
        self.store.data["prompts"] = "not a mapping"
        self.assertEqual(self.store.prompts(), dict(DEFAULT_PROMPTS))

    def test_fill_inserts_values_once(self) -> None:
        """Leave markers inside inserted text and unknown markers alone."""
        self.assertEqual(
            fill("{a} {b} {other}", a="{b}", b="B"),
            "{b} B {other}",
        )
        self.assertEqual(missing_markers("transcript", "{message}"), ["{transcript}"])

    def test_backups_carry_prompts_and_reject_missing_markers(self) -> None:
        """Export every prompt, import an edit, and refuse one without its markers."""
        self.store.save_prompt("interview_code", "Edited coding format")
        values = self.store.config_values()
        self.assertEqual(values["prompts.interview_code"], "Edited coding format")
        self.assertEqual(values["prompts.transcript"], PROMPTS["transcript"].default)
        restored = SettingsStore(self.store.path.with_name("restored.json"))
        restored.import_config(values)
        self.assertEqual(restored.prompts(), self.store.prompts())
        # Imported defaults are not kept as edits, so later default changes still apply
        self.assertEqual(
            restored.data["prompts"], {"interview_code": "Edited coding format"}
        )
        backup = self.store.path.with_name("backup.json")
        for text in ("No markers", ""):
            with self.subTest(text=text):
                backup.write_text(
                    json.dumps(
                        {
                            "format": "que-settings",
                            "version": 1,
                            "settings": {"prompts.transcript": text},
                        }
                    ),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "Audio transcript"):
                    self.store.read_config(backup)

    def test_requests_send_the_edited_prompts(self) -> None:
        """Wrap the transcript and linked items with the prompts snapshotted in the request."""
        prompts = dict(
            DEFAULT_PROMPTS,
            transcript="T[{transcript}] M[{message}]",
            resume_details="R[{details}]",
            missing_detail="Gone",
        )
        request = InteractionRequest(
            "Hi",
            (),
            "m",
            "default",
            None,
            0,
            transcript="Hello",
            resume_details=(("Item", str(self.store.path.with_name("missing"))),),
            prompts=prompts,
        )
        prompt = request.answer_prompt(
            CaptureEvidence(transcript='{"transcript_evidence": []}')
        )
        self.assertTrue(prompt.startswith('R[<detail name="Item"'))
        self.assertIn(">\nGone\n</detail>]", prompt)
        self.assertTrue(prompt.endswith('T[{"transcript_evidence": []}] M[Hi]'))
        self.assertNotIn("Hello", prompt)


class PromptTabTests(SettingsTestCase):
    """Edit prompts in Settings with markers enforced and a reset for each one."""

    def test_every_prompt_has_an_editor_with_its_default(self) -> None:
        """List each prompt with its saved text and a reset that starts disabled."""
        self.assertIn(
            "Prompts",
            [
                self.page.tab_bar.tabText(index)
                for index in range(self.page.tab_bar.count())
            ],
        )
        self.assertEqual(self.page.prompt_inputs.keys(), PROMPTS.keys())
        for key, editor in self.page.prompt_inputs.items():
            self.assertEqual(editor.toPlainText(), PROMPTS[key].default)
            self.assertFalse(self.page.prompt_resets[key].isEnabled())

    def test_edits_save_and_reset_restores_the_default(self) -> None:
        """Save a typed edit, then reset it to the default at once."""
        editor = self.page.prompt_inputs["instructions"]
        editor.setPlainText("Rules: {instruction}")
        self.assertTrue(self.page.prompts_timer.isActive())
        self.assertTrue(self.page.prompt_resets["instructions"].isEnabled())
        self.page.hide()  # Saves pending edits
        self.assertEqual(self.store.prompts()["instructions"], "Rules: {instruction}")
        editor.setPlainText("Rules: {instruction}")
        with patch.object(self.store, "save_prompt") as save:
            self.assertTrue(self.page._save_prompts())
        save.assert_not_called()  # Unchanged text is not written again
        self.page.prompt_resets["instructions"].click()
        self.assertEqual(editor.toPlainText(), PROMPTS["instructions"].default)
        self.assertEqual(
            self.store.prompts()["instructions"], PROMPTS["instructions"].default
        )
        self.assertFalse(self.page.prompt_resets["instructions"].isEnabled())

    def test_capture_edits_resets_and_imports_refresh_waiting_processes(self) -> None:
        """Apply both capture prompt edits through the shared editor lifecycle."""
        observed: list[dict[str, str]] = []
        self.page.extraction_saved.connect(
            lambda: observed.append(self.store.prompts())
        )
        self.page.prompt_inputs["capture_extraction"].setPlainText("Keep the code.")
        self.page.prompt_inputs["capture_answer"].setPlainText(
            "Use the code as evidence."
        )
        self.assertTrue(self.page._save_prompts())
        self.assertEqual(observed[-1]["capture_extraction"], "Keep the code.")
        self.assertEqual(observed[-1]["capture_answer"], "Use the code as evidence.")
        self.assertEqual(len(observed), 1)

        self.page.prompt_resets["capture_extraction"].click()
        self.assertEqual(
            observed[-1]["capture_extraction"], PROMPTS["capture_extraction"].default
        )
        self.store.import_config({"prompts.capture_answer": "Use evidence in order."})
        self.page._apply_imported_config({"prompts.capture_answer"})
        self.assertEqual(observed[-1]["capture_answer"], "Use evidence in order.")
        self.assertEqual(
            self.page.prompt_inputs["capture_answer"].toPlainText(),
            "Use evidence in order.",
        )

    def test_prompts_without_markers_or_text_are_not_saved(self) -> None:
        """Mark a refused edit and keep the last saved prompt."""
        for key, text, message in (
            ("transcript", "{message} only", "Put back {transcript} so"),
            ("missing_detail", "  ", "because it's empty"),
        ):
            with self.subTest(key=key):
                editor = self.page.prompt_inputs[key]
                editor.setPlainText(text)
                self.assertTrue(self.page._save_prompts())
                self.assertIn(message, self.status())
                self.assertTrue(editor.property("missing"))
                self.assertEqual(self.store.prompts()[key], PROMPTS[key].default)
        editor = self.page.prompt_inputs["transcript"]
        editor.setPlainText("{transcript} then {message}")
        self.assertTrue(self.page._save_prompts())
        self.assertFalse(editor.property("missing"))
        self.assertEqual(
            self.store.prompts()["transcript"], "{transcript} then {message}"
        )

    def test_unwritable_prompt_is_reported_and_retried(self) -> None:
        """Explain a failed write and save the edit on the next attempt."""
        self.page.prompt_inputs["interview_code"].setPlainText("Short code answers")
        with patch.object(self.store, "save_prompt", side_effect=OSError):
            self.assertFalse(self.page._save_prompts())
        self.assertIn(UNWRITABLE, self.status())
        self.assertTrue(self.page._save_prompts())
        self.assertEqual(self.store.prompts()["interview_code"], "Short code answers")

    def test_reopening_and_importing_show_saved_prompts(self) -> None:
        """Replace unsaved edits with the saved prompts on reopen and after an import."""
        editor = self.page.prompt_inputs["documents"]
        editor.setPlainText("Unsaved, no marker")
        self.page.open_settings()
        self.assertEqual(editor.toPlainText(), PROMPTS["documents"].default)
        self.assertFalse(editor.property("missing"))
        self.store.import_config({"prompts.documents": "Docs: {documents}"})
        self.page._apply_imported_config({"prompts.documents"})
        self.assertEqual(editor.toPlainText(), "Docs: {documents}")
        self.assertTrue(self.page.prompt_resets["documents"].isEnabled())
