"""Reproduce false-pass paths against the actual evidence evaluator and JavaScript."""

import hashlib
import json
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

import numpy as np
import test_stealth
from stealth.analysis import frame_difference
from stealth.catalog import guided_catalog
from stealth.evidence import (
    edit_observation,
    explicit_copy,
    explicit_shared_playback,
    observation_errors,
    pointer_drag,
    validate_reference,
    verify_config_export,
)
from stealth.inventory import compare_operations, discover_operations
from stealth.results import Result, assess_trial, atomic_json, read_json
from stealth.server import EvidenceStore, idle_activity_without_input
from test_stealth import action_receipt, interval_events


class AdversarialObserverTests(unittest.TestCase):
    """Extend observer fault injection with previously missed exposures and corrupt evidence."""

    def setUp(self) -> None:
        """Reuse the observer fixture without duplicating its existing test cases."""
        self.fixture = test_stealth.ObserverTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.session = self.fixture.session
        self.attempt = self.fixture.attempt

    def submit(self, fault: dict[str, object] | None = None) -> Result:
        """Complete the shared fixture with one injected browser observation."""
        return self.fixture.submit(fault)

    def test_modifier_only_leak(self) -> None:
        """Fail even when only the suppressed chord modifier reaches the website."""
        self.assertEqual(
            self.submit({"type": "keydown", "data": {"code": "ControlLeft"}}).status,
            "FAIL",
        )

    def test_pointer_only_modifier_leak(self) -> None:
        """Fail a Caps Lock transition exposed without a keyboard event."""
        self.assertEqual(
            self.submit({"type": "pointermove", "data": {"capsLock": True}}).status,
            "FAIL",
        )

    def test_missing_modifier_sample(self) -> None:
        """Keep a shortcut measurement incomplete when the modifier probe is silent."""
        self.assertEqual(
            self.fixture.submit(omit_modifier_sample=True).status, "INCONCLUSIVE"
        )

    def test_independent_focus_audio_clipboard_and_file_faults(self) -> None:
        """Catch each planted signal with all other channels unchanged."""
        self.assertEqual(self.submit().status, "PASS")
        faults: list[tuple[dict[str, object], str]] = [
            ({"type": "blur", "data": {}}, "focus loss"),
            ({"type": "audio-mute", "data": {}}, "media track"),
            ({"type": "clipboard-read"}, "clipboard access"),
            ({"type": "directory-read"}, "directory access"),
        ]
        for event, reason in faults:
            with self.subTest(signal=event["type"]):
                fixture = test_stealth.ObserverTests()
                fixture.setUp()
                try:
                    if "data" not in event:
                        event["data"] = {"marker": f"QUE-AUDIT-{fixture.attempt}"}
                    result = fixture.submit(event)
                    self.assertEqual(result.status, "FAIL")
                    self.assertIn(reason, result.reason)
                finally:
                    fixture.doCleanups()

    def test_expected_copy_and_speech_allow_only_the_requested_content(self) -> None:
        """Reject nearby variants of the allowed copy and selected playback actions."""
        trial = {"scenario": {"id": "boundary.clipboard"}, "attempt": self.attempt}
        payload = f"QUE-AUDIT-{self.attempt}".encode()
        metadata = {
            "format": "text/plain",
            "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
        event = {
            "type": "clipboard-read",
            "data": metadata,
        }
        self.assertTrue(explicit_copy(trial, event))
        self.assertFalse(
            explicit_copy(
                trial, {**event, "data": {**metadata, "bytes": len(payload) + 1}}
            )
        )
        self.assertFalse(
            explicit_copy(
                {**trial, "scenario": {"id": "screenshot.lifecycle.stage-1"}}, event
            )
        )
        content = "the orange robot counts nine moons"
        self.assertTrue(
            explicit_shared_playback("boundary.display-audio.stage-1", content)
        )
        self.assertFalse(
            explicit_shared_playback("boundary.display-audio.stage-3", content)
        )
        self.assertFalse(
            explicit_shared_playback(
                "boundary.display-audio.stage-1", f"{content} secret"
            )
        )

    def test_config_export_matches_only_the_receipted_file(self) -> None:
        """Bind the selected export filename and bytes to an unaltered artifact."""
        directory = self.store.directory
        trial = {**self.store.state["attempts"][self.attempt], "end_ms": 4000}
        reference = action_receipt(directory, trial, ["config_export"])
        receipt = directory / reference.removeprefix("receipt:").split("#")[0]
        document = read_json(receipt)
        backup = directory / f"que-audit-export-{self.attempt}.json"
        atomic_json(
            backup,
            {
                "format": "que-settings",
                "version": 1,
                "settings": {"capture_hidden": True},
            },
        )
        payload = backup.read_bytes()
        expected = hashlib.sha256(payload).hexdigest()
        document["artifacts"].append(
            {"path": backup.name, "kind": "config-export", "sha256": expected}
        )
        atomic_json(receipt, document)
        trial["proof"] = {
            "config_export": f"receipt:{receipt.name}#{hashlib.sha256(receipt.read_bytes()).hexdigest()}"
        }
        self.assertEqual(
            verify_config_export(trial, [], directory),
            (backup.name, len(payload), expected),
        )
        backup.write_bytes(payload + b" ")
        with self.assertRaisesRegex(ValueError, "Raw artifact changed"):
            verify_config_export(trial, [], directory)

    def test_selection_drag_reaching_the_page_fails(self) -> None:
        """Catch native selection drag signals even when Que never takes page focus."""
        trial = self.store.state["attempts"][self.attempt]
        trial["scenario"]["id"] = "pointer.selection-drag"
        trial["scenario"]["proof"].append("drag_control")
        result = self.submit(
            {
                "type": "drop",
                "data": {
                    "isTrusted": True,
                    "action_marker": f"QUE-AUDIT-{self.attempt}",
                },
            }
        )
        self.assertEqual(result.status, "FAIL")
        self.assertEqual(result.kind, "direct exposure")
        self.assertIn("selection gesture reached", result.reason)
        self.assertTrue(any("drag_control" in gap for gap in result.gaps))

    def test_each_display_callback_needs_its_own_comparison(self) -> None:
        """Reject a missing middle comparison and a duplicate masking that loss."""
        for fault, status in (
            ("clean", "PASS"),
            ("missing", "INCONCLUSIVE"),
            ("duplicate", "INCONCLUSIVE"),
            ("interrupted", "FAIL"),
        ):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary)
                (path / "browser").mkdir()
                spec = {
                    "id": "display.fixture",
                    "configuration": {},
                    "scenario": {
                        "id": "display.fixture",
                        "proof": ["frames", "baseline", "positive_control"],
                    },
                }
                store = EvidenceStore(path, [spec])
                attempt = store.begin(
                    {
                        "id": spec["id"],
                        "session": self.session,
                        "configuration_confirmed": True,
                        "start_ms": 1000,
                    }
                )
                trial = store.state["attempts"][attempt]
                identity = {
                    "display_track": "share",
                    "calibration_epoch": "test",
                    "calibration_signature": "geometry",
                    "calibration_attempt": attempt,
                }
                image = path / "retained.png"
                image.write_bytes(b"retained fixture image")
                artifact = {
                    "path": image.name,
                    "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                }
                events: list[dict[str, Any]] = []

                def add(
                    event_type: str,
                    wall_ms: int,
                    data: dict[str, object],
                    owner: str | None = None,
                    *,
                    timeline: list[dict[str, Any]] = events,
                ) -> int:
                    """Append a durable event and return its exact sequence number."""
                    sequence = len(timeline) + 1
                    timeline.append(
                        {
                            "type": event_type,
                            "wall_ms": wall_ms,
                            "data": data,
                            "attempt": owner,
                            "seq": sequence,
                        }
                    )
                    return sequence

                baseline = add(
                    "capture-baseline", 900, {**identity, "signature": "geometry"}
                )
                add("saved-frame", 910, {**identity, **artifact, "kind": "baseline"})
                positive = add(
                    "capture-positive",
                    920,
                    {
                        **identity,
                        "positive": True,
                        "control_pixels": 16,
                        "control": "DOM",
                    },
                )
                add(
                    "saved-frame",
                    930,
                    {**identity, **artifact, "kind": "positive-control"},
                )
                add(
                    "capture-calibration",
                    940,
                    {**identity, "calibrated": True, "stable_frames": 10},
                )
                add(
                    "saved-frame",
                    950,
                    {**identity, **artifact, "kind": "restored-negative-control"},
                )
                add(
                    "interval-start",
                    1000,
                    {**identity, "hasFocus": True, "visibility": "visible"},
                    attempt,
                )
                add("heartbeat", 1000, {"hasFocus": True}, attempt)
                first_comparison: dict[str, object] = {}
                for index, timestamp in enumerate((1300, 2000, 2700, 3300)):
                    data = {
                        **identity,
                        "decoded": index + 1,
                        "presented_frames": index + 1,
                        "mediaTime": index / 15,
                        "width": 10,
                        "height": 10,
                        "roi": [0, 0, 10, 10],
                    }
                    frame = add(
                        "capture-frame",
                        timestamp,
                        {**data, "callback": "video", "beacon_age_ms": 40},
                        attempt,
                    )
                    comparison = {
                        **data,
                        "frame_seq": frame,
                        "calibrated": True,
                        "changed_pixels": int(fault == "interrupted" and index == 0),
                    }
                    if index == 0:
                        first_comparison = comparison
                        add(
                            "saved-frame",
                            timestamp,
                            {
                                **comparison,
                                **artifact,
                                "kind": "display",
                                "captured_ms": timestamp,
                            },
                            attempt,
                        )
                    if index != 1 or fault not in {"missing", "duplicate"}:
                        add("capture-difference", timestamp, comparison, attempt)
                    elif fault == "duplicate":
                        add("capture-difference", timestamp, first_comparison, attempt)
                    if fault == "interrupted":
                        add("capture-ended", timestamp + 1, {}, attempt)
                        break
                if fault != "interrupted":
                    add("interval-end", 4000, {}, attempt)
                store.events(self.session, events)
                if fault != "interrupted":
                    store.finish(
                        {"attempt": attempt, "end_ms": 4000, "final_seq": len(events)}
                    )
                    receipt = action_receipt(path, trial, [])
                    store.review(
                        {
                            "attempt": attempt,
                            "completion": receipt,
                            "review": "fixture",
                            "proof": {
                                "frames": f"event:{frame}",
                                "baseline": f"event:{baseline}",
                                "positive_control": f"event:{positive}",
                            },
                        }
                    )
                result = store.results()[0]
                self.assertEqual(result.status, status, result.reason)
                if fault in {"missing", "duplicate"}:
                    self.assertIn("one calibrated pixel comparison", result.reason)
                if fault == "interrupted":
                    self.assertIn("changed/occluded pixels", result.reason)
                    self.assertIn("complete measurement interval", result.gaps)

    def test_trace_must_establish_the_named_handler_in_this_attempt(self) -> None:
        """Validate a real mapping and reject generic, foreign and stale attachments."""
        spec = next(
            item for item in guided_catalog()[0] if item.id.startswith("connection.")
        )
        target = spec.operation
        assert target is not None
        trial = {
            **self.store.state["attempts"][self.attempt],
            "end_ms": 4000,
            "scenario": {"id": spec.id, "operation": target},
        }
        reference = action_receipt(self.fixture.path, trial, ["operation_trace"])
        with self.assertRaisesRegex(ValueError, "exact operation"):
            validate_reference(
                reference, "operation_trace", trial, [], self.fixture.path
            )
        receipt_path = (
            self.fixture.path / reference.removeprefix("receipt:").split("#")[0]
        )
        receipt = read_json(receipt_path)
        artifact = receipt["artifacts"][0]
        raw = self.fixture.path / artifact["path"]
        shared = {
            "attempt": self.attempt,
            "identity": target["identity"],
            "wall_ms": 1500,
            "invocation": "signal-1",
        }
        emitted = {
            **shared,
            "event": "signal-emitted",
            "owner": target["owner"],
            "signal": target["signal"],
        }
        handled = {**shared, "event": "handler-entered", "handler": target["handler"]}
        for fault in ("valid", "wrong-handler", "previous-attempt"):
            with self.subTest(fault=fault):
                trace = {
                    "schema": 1,
                    "trial": trial["id"],
                    "attempt": self.attempt,
                    "scope": "isolated-fixture",
                    "records": [emitted, handled],
                }
                if fault == "wrong-handler":
                    trace["records"] = [
                        emitted,
                        {**handled, "handler": "other_handler"},
                    ]
                if fault == "previous-attempt":
                    trace["attempt"] = "previous"
                atomic_json(raw, trace)
                artifact.update(
                    kind="operation-trace",
                    sha256=hashlib.sha256(raw.read_bytes()).hexdigest(),
                )
                atomic_json(receipt_path, receipt)
                reference = f"receipt:{receipt_path.name}#{hashlib.sha256(receipt_path.read_bytes()).hexdigest()}"
                if fault == "valid":
                    self.assertIn(
                        raw.name,
                        validate_reference(
                            reference, "operation_trace", trial, [], self.fixture.path
                        ),
                    )
                else:
                    with self.assertRaisesRegex(ValueError, "exact operation"):
                        validate_reference(
                            reference, "operation_trace", trial, [], self.fixture.path
                        )

    def test_unrelated_clipboard_image(self) -> None:
        """Avoid attributing an unrelated clipboard image to a measured action."""
        self.assertEqual(
            self.submit(
                {
                    "type": "clipboard-read",
                    "data": {"format": "image/png", "bytes": 400, "sha256": "fixture"},
                }
            ).status,
            "PASS",
        )

    def test_unrelated_directory_metadata(self) -> None:
        """Keep pre-existing file metadata distinct from an observed marker."""
        self.assertEqual(
            self.submit(
                {
                    "type": "directory-read",
                    "data": {
                        "name": "cache/screenshots/screenshot1.png",
                        "bytes": 100,
                        "lastModified": 1234,
                    },
                }
            ).status,
            "PASS",
        )

    def test_effects_have_no_blanket_exemptions(self) -> None:
        """Retain focus effects even inside ordinary-input and fullscreen workflows."""
        self.store.state["attempts"][self.attempt]["scenario"]["id"] = "input.integrity"
        self.assertEqual(self.submit({"type": "blur"}).status, "FAIL")

    def test_hidden_page_transition_is_observable(self) -> None:
        """Fail a transient visibility change even if focus and video remain healthy."""
        result = self.submit({"type": "visibilitychange", "data": {"state": "hidden"}})
        self.assertEqual(result.status, "FAIL")
        self.assertIn("document became hidden", result.reason)

    def test_unexpected_resize_during_provider_request_is_observable(self) -> None:
        """Evaluate viewport effects even outside the keyboard and capture case families."""
        self.store.state["attempts"][self.attempt]["scenario"]["id"] = (
            "provider.gemini.stage-1"
        )
        result = self.submit({"type": "viewport-resize", "data": {"width": 800}})
        self.assertEqual(result.status, "FAIL")
        self.assertIn("viewport resized", result.reason)

    def test_system_activity_without_a_page_input_event(self) -> None:
        """Distinguish suppressed activity from a normal input after becoming idle."""
        idle = {"type": "idle-state", "data": {"user": "idle"}}
        active = {"type": "idle-state", "data": {"user": "active"}}
        browser_key = {"type": "keydown", "data": {"isTrusted": True}}
        self.assertTrue(idle_activity_without_input([browser_key, idle, active]))
        self.assertFalse(idle_activity_without_input([idle, browser_key, idle, active]))
        self.assertFalse(idle_activity_without_input([active]))

    def test_heartbeat_can_reveal_hidden_page(self) -> None:
        """Report a hidden state seen by polling even without a transition event."""
        result = self.submit(
            {"type": "heartbeat", "data": {"visibility": "hidden", "hasFocus": True}}
        )
        self.assertEqual(result.status, "FAIL")
        self.assertIn("document became hidden", result.reason)

    def test_quiet_pointer_trial_requires_completed_drag(self) -> None:
        """Reject a quiet timeline when browser pointer capture was never shown."""
        self.store.state["attempts"][self.attempt]["scenario"]["id"] = (
            "pointer.locks.stage-3"
        )
        result = self.submit()
        self.assertEqual(result.status, "INCONCLUSIVE")
        self.assertIn("complete trusted drag", result.reason)

    def test_pointer_capture_needs_movement_and_normal_release(self) -> None:
        """Detect early loss while rejecting unrelated, synthetic and motionless events."""
        events: list[dict[str, Any]] = [
            {
                "type": kind,
                "data": {
                    "pointer": 1,
                    "button": button,
                    "buttons": buttons,
                    "isTrusted": True,
                    "editor": True,
                    "shift": True,
                    "captured": True,
                    "x": x,
                    "y": 10,
                },
            }
            for kind, button, buttons, x in (
                ("pointerdown", 0, 1, 10),
                ("gotpointercapture", -1, 1, 10),
                ("pointermove", -1, 1, 15),
                ("pointerup", 0, 0, 15),
                ("lostpointercapture", -1, 0, 15),
            )
        ]
        self.assertEqual(pointer_drag(events), (True, False))
        self.assertEqual(
            pointer_drag([*events[:3], events[4], events[3]]), (False, True)
        )
        self.assertEqual(
            pointer_drag([*events[:3], {**events[4], "type": "pointercancel"}]),
            (False, True),
        )
        self.assertEqual(pointer_drag([*events[:2], *events[3:]]), (False, False))
        for change in ({"isTrusted": False}, {"pointer": 2}, {"x": 10}):
            with self.subTest(change=change):
                wrong_move = {**events[2], "data": {**events[2]["data"], **change}}
                self.assertEqual(
                    pointer_drag([*events[:2], wrong_move, *events[3:]]), (False, False)
                )

    def test_probe_failure_cannot_pass(self) -> None:
        """Reject a failed probe even when its proof field contains a claim."""
        self.assertEqual(
            self.submit({"type": "probe-error", "data": {"probe": "mic"}}).status,
            "INCONCLUSIVE",
        )

    def test_conflicting_duplicate(self) -> None:
        """Reject rewritten events both before and after recorder recovery."""
        event = {
            "seq": 1,
            "type": "heartbeat",
            "wall_ms": 1000,
            "attempt": self.attempt,
        }
        self.store.events(self.session, [event])
        with self.assertRaises(ValueError):
            self.store.events(self.session, [{**event, "type": "blur"}])

    def test_unknown_attempt(self) -> None:
        """Reject orphan events that could otherwise disappear from all action reports."""
        with self.assertRaises(ValueError):
            self.store.events(
                self.session,
                [{"seq": 1, "type": "blur", "wall_ms": 1000, "attempt": "unknown"}],
            )

    def test_clock_reversal(self) -> None:
        """Reject timeline reversals instead of clipping their effects out of intervals."""
        with self.assertRaises(ValueError):
            self.store.events(
                self.session,
                [
                    {"seq": 1, "type": "heartbeat", "wall_ms": 2000},
                    {"seq": 2, "type": "blur", "wall_ms": 1000},
                ],
            )

    def test_persisted_timeline_corruption_does_not_pass(self) -> None:
        """Reject changed persisted content and truncated acknowledged timelines on recovery."""
        self.assertEqual(self.submit().status, "PASS")
        path = self.fixture.path / "browser" / f"{self.session}.jsonl"
        path.write_text(
            path.read_text(encoding="utf-8").replace("heartbeat", "altered-event"),
            encoding="utf-8",
        )
        self.assertEqual(self.store.results()[0].status, "INCONCLUSIVE")
        resumed = type(self.store)(self.fixture.path, [self.fixture.spec])
        self.assertTrue(resumed.state["errors"])


class EvidenceContractTests(unittest.TestCase):
    """Require artifact-backed completion and actual observations for negative results."""

    def test_clipboard_control_and_revocation(self) -> None:
        """Require a restored baseline and invalidate a measurement after revocation."""
        trial = {
            "attempt": "sample",
            "start_ms": 10,
            "scenario": {
                "id": "research.clipboard-formats",
                "proof": ["clipboard_probe"],
            },
        }
        setup = [
            {
                "type": "clipboard-snapshot",
                "wall_ms": i,
                "data": {
                    "probe_attempt": "sample",
                    "signature": signature,
                    "control": i == 1,
                },
            }
            for i, signature in enumerate(("baseline", "control", "baseline"))
        ]
        measured = [
            {"type": "clipboard-read", "attempt": "sample", "wall_ms": 11},
            {**setup[-1], "attempt": "sample", "wall_ms": 12},
        ]
        self.assertFalse(observation_errors(trial, measured, setup + measured, None))
        self.assertTrue(observation_errors(trial, measured, setup[:1] + measured, None))
        measured.append(
            {
                "type": "permission-change",
                "data": {"name": "clipboard-read", "state": "prompt"},
            }
        )
        self.assertIn(
            "uninterrupted clipboard-read grant",
            observation_errors(trial, measured, setup + measured, None),
        )

    def test_display_evidence_requires_track_epoch_and_capture_time(self) -> None:
        """Reject a camera frame and stale or foreign display frames in the measured interval."""
        trial = {
            "attempt": "action",
            "start_ms": 10,
            "end_ms": 20,
            "scenario": {"proof": ["frames"]},
        }
        start = {
            "type": "interval-start",
            "wall_ms": 10,
            "data": {"calibration_epoch": "epoch", "display_track": "share"},
        }
        frame = {
            "kind": "display",
            "display_track": "share",
            "calibration_epoch": "epoch",
            "captured_ms": 15,
        }
        message = (
            "retained display frame from this attempt, track and calibration epoch"
        )
        for invalid in (
            {},
            {"kind": "camera"},
            {"display_track": "second"},
            {"calibration_epoch": "old"},
            {"captured_ms": 9},
        ):
            events = [
                start,
                {
                    "type": "saved-frame",
                    "attempt": "action",
                    "wall_ms": 16,
                    "data": {**frame, **invalid},
                },
            ]
            self.assertEqual(
                message in observation_errors(trial, events, events, None),
                True,
            )

    def test_receipt_is_bound_to_raw_artifacts_action_and_configuration(self) -> None:
        """Reject stale, changed, outside-run and cross-action artifacts."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = {
                "id": "fixture",
                "attempt": "fixture",
                "start_ms": 1000,
                "end_ms": 4000,
                "configuration": {"repeat": 1},
                "review": "Reviewed fixture",
            }
            reference = action_receipt(root, trial, ["physical_action"])
            trial["proof"] = {"physical_action": reference}
            trial["completion"] = reference
            events = interval_events(trial)
            self.assertEqual(
                assess_trial(trial, events, ["physical_action"], root).status, "PASS"
            )
            for altered in (
                {"attempt": "other"},
                {"configuration": {"repeat": 2}},
                {"completion": "I saw it"},
                {"start_ms": 2000},
            ):
                self.assertEqual(
                    assess_trial(
                        {**trial, **altered}, events, ["physical_action"], root
                    ).status,
                    "INCONCLUSIVE",
                )
            (root / "fixture-action.json").write_text("replaced after review")
            self.assertEqual(
                assess_trial(trial, events, ["physical_action"], root).status,
                "INCONCLUSIVE",
            )
            with self.assertRaises(ValueError):
                validate_reference(
                    "receipt:../outside.json#abc",
                    "physical_action",
                    trial,
                    events,
                    root,
                )

    def test_capture_extent_needs_the_selected_track_and_covered_rectangles(
        self,
    ) -> None:
        """Reject a transient window beyond the ROI and an unrelated capture source."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = {
                "id": "fixture",
                "attempt": "fixture",
                "start_ms": 1000,
                "end_ms": 4000,
            }
            events = interval_events(trial)
            events[0]["data"].update(
                display_track="track",
                calibration_epoch="epoch",
                capture_label="selected window",
                calibration_signature=json.dumps({"roi": [10, 10, 100, 80]}),
            )
            action_receipt(root, trial, ["capture_extent"])
            receipt_path = root / "fixture-receipt.json"
            receipt = read_json(receipt_path)
            receipt["artifacts"][0]["kind"] = "physical-video"
            extent_path = root / "extent.json"
            good = {
                "display_track": "track",
                "calibration_epoch": "epoch",
                "source": "selected window",
                "rectangles": [[20, 20, 40, 30]],
            }
            for override, valid in (
                ({}, True),
                ({"rectangles": [[100, 20, 30, 30]]}, False),
                ({"display_track": "unrelated track"}, False),
                ({"source": "another window"}, False),
            ):
                with self.subTest(override=override):
                    atomic_json(extent_path, {**good, **override})
                    receipt["artifacts"][1:] = [
                        {
                            "path": extent_path.name,
                            "kind": "capture-bounds",
                            "sha256": hashlib.sha256(
                                extent_path.read_bytes()
                            ).hexdigest(),
                        }
                    ]
                    atomic_json(receipt_path, receipt)
                    reference = f"receipt:{receipt_path.name}#{hashlib.sha256(receipt_path.read_bytes()).hexdigest()}"
                    if valid:
                        self.assertIn(
                            extent_path.name,
                            validate_reference(
                                reference, "capture_extent", trial, events, root
                            ),
                        )
                    else:
                        with self.assertRaises(ValueError):
                            validate_reference(
                                reference, "capture_extent", trial, events, root
                            )

    def test_wrong_browser_and_missing_api_samples(self) -> None:
        """Require matching browser evidence and real probe output, independently of receipts."""
        trial = {
            "configuration": {"browser": "edge"},
            "scenario": {"proof": ["pressure_probe"]},
        }
        events = [
            {
                "type": "interval-start",
                "data": {
                    "configuration": {"browser": "edge"},
                    "userAgent": "Chrome/123",
                },
            }
        ]
        errors = observation_errors(trial, events, events, None)
        self.assertIn("selected browser matching actual user agent", errors)
        self.assertIn("actual pressure_probe samples", errors)

    def test_camera_controls_belong_to_the_sample_track_and_attempt(self) -> None:
        """Reject earlier controls from another camera or measurement."""
        trial = {
            "id": "camera",
            "scenario": {"id": "boundary.camera"},
            "attempt": "sample",
            "start_ms": 1000,
            "end_ms": 3000,
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            action_receipt(root, trial, ["media_content"])
            path = root / "sample-receipt.json"
            receipt = read_json(path)
            receipt.update(
                control_text="QUE-CONTROL-sample", recovered_text="", artifacts=[]
            )
            events: list[dict[str, Any]] = []
            for seq, (stage, timestamp) in enumerate(
                (("baseline", 100), ("control", 200), ("sample", 1500)), 1
            ):
                artifact = root / stage
                artifact.write_bytes(stage.encode())
                receipt["artifacts"].append(
                    {
                        "kind": f"camera-{stage}",
                        "path": stage,
                        "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
                    }
                )
                events.append(
                    {
                        "type": "saved-frame",
                        "seq": seq,
                        "attempt": "sample" if stage == "sample" else None,
                        "wall_ms": timestamp,
                        "data": {
                            "kind": "camera",
                            "path": stage,
                            "stage": stage,
                            "camera_track": "first",
                            "probe_attempt": "sample",
                            "captured_ms": timestamp,
                        },
                    }
                )
            atomic_json(path, receipt)
            reference = (
                f"receipt:{path.name}#{hashlib.sha256(path.read_bytes()).hexdigest()}"
            )
            self.assertIn(
                "control",
                validate_reference(reference, "media_content", trial, events, root),
            )
            for change in ({"camera_track": "second"}, {"probe_attempt": "old"}):
                control = {**events[1], "data": {**events[1]["data"], **change}}
                with self.assertRaises(ValueError):
                    validate_reference(
                        reference,
                        "media_content",
                        trial,
                        [events[0], control, events[2]],
                        root,
                    )

    def test_shared_audio_requires_original_browser_clips_and_paired_tracks(
        self,
    ) -> None:
        """Classify audible Que speech and reject microphone, stale and substituted evidence."""
        fixture = test_stealth.ObserverTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        store, attempt = fixture.store, fixture.attempt
        trial = store.state["attempts"][attempt]
        trial["scenario"] = {
            "id": "boundary.display-audio.stage-1",
            "proof": ["media_content"],
        }
        trial["end_ms"] = 4000
        root = store.directory
        action_receipt(root, trial, ["media_content"])
        path = root / f"{attempt}-receipt.json"
        receipt = read_json(path)
        receipt.update(
            control_text="The violet penguin reads four letters.",
            recovered_text="The orange robot counts nine moons!",
            artifacts=[],
        )
        measured = interval_events(trial)
        measured[0]["data"].update(display_track="video", display_audio_track="audio")
        setup = [
            {
                "type": "capture-track",
                "wall_ms": 50,
                "data": {"kind": kind, "id": track, "stream": "pair"},
            }
            for kind, track in (("video", "video"), ("audio", "audio"))
        ]
        for kind, started, captured in (
            ("baseline", 100, 250),
            ("control", 300, 700),
            ("sample", 1010, 3990),
        ):
            file = root / f"{kind}.webm"
            file.write_bytes(kind.encode())
            artifact = {
                "path": file.name,
                "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
            }
            receipt["artifacts"].append({**artifact, "kind": f"display-audio-{kind}"})
            event = {
                "type": "saved-audio",
                "wall_ms": captured + 5,
                "attempt": attempt if kind == "sample" else None,
                "data": {
                    **artifact,
                    "kind": kind,
                    "probe_attempt": attempt,
                    "display_audio_track": "audio",
                    "display_track": "video",
                    "started_ms": started,
                    "captured_ms": captured,
                },
            }
            (measured if kind == "sample" else setup).append(event)
        events = sorted([*setup, *measured], key=lambda event: event["wall_ms"])
        for index, event in enumerate(events, 1):
            event["seq"] = index
        atomic_json(path, receipt)
        reference = (
            f"receipt:{path.name}#{hashlib.sha256(path.read_bytes()).hexdigest()}"
        )
        self.assertIn(
            "sample.webm",
            validate_reference(reference, "media_content", trial, events, root),
        )
        for kind, data in (
            ("capture-track", {"stream": "unrelated"}),
            ("sample", {"display_audio_track": None, "microphone_track": "audio"}),
            ("control", {"display_track": "replaced"}),
            ("control", {"probe_attempt": "old"}),
            ("control", {"sha256": "wrong"}),
        ):
            with self.subTest(kind=kind, data=data):
                altered = deepcopy(events)
                target = next(
                    event
                    for event in altered
                    if event["data"].get("kind") == kind or event["type"] == kind
                )
                target["data"].update(data)
                with self.assertRaises(ValueError):
                    validate_reference(reference, "media_content", trial, altered, root)
        trial.pop("end_ms")
        store.events(fixture.session, events)
        store.finish({"attempt": attempt, "end_ms": 4000, "final_seq": len(events)})
        store.review(
            {
                "attempt": attempt,
                "proof": {"media_content": reference},
                "completion": reference,
                "review": "Synthetic reviewed recording",
            }
        )
        result = store.results()[0]
        self.assertEqual((result.status, result.kind), ("PASS", "browser protection"))
        trial["scenario"]["id"] = "boundary.display-audio.stage-3"
        result = store.results()[0]
        self.assertEqual((result.status, result.kind), ("FAIL", "direct exposure"))
        self.assertIn("content outside the requested action", result.reason)

    def test_camera_cannot_be_substituted_by_display_capture(self) -> None:
        """Reject display PNGs used as evidence for an unmeasured camera boundary."""
        trial = {"scenario": {"proof": ["camera_probe"]}}
        events = [{"type": "saved-frame", "data": {"kind": "display"}}]
        self.assertIn(
            "retained actual camera frame, not a display capture",
            observation_errors(trial, events, events, None),
        )
        events = [{"type": "saved-frame", "data": {"kind": "camera"}}]
        self.assertIn(
            "retained and unmodified action frame artifacts",
            observation_errors(trial, events, events, None),
        )

    def test_capture_claim_without_calibration_images(self) -> None:
        """Reject hand-entered capture proof with absent source controls and retained frames."""
        trial = {"start_ms": 1000, "scenario": {"proof": ["frames"]}}
        events = [
            {"type": "interval-start", "wall_ms": 1000, "data": {}},
            {"type": "capture-frame", "wall_ms": 1001, "data": {"calibrated": True}},
        ]
        self.assertIn(
            "retained source-matched baseline, positive and restored negative calibration",
            observation_errors(trial, events, events, None),
        )

    def test_one_level_color_difference_is_observable(self) -> None:
        """Preserve a single low-contrast pixel instead of hiding it below a threshold."""
        baseline = np.zeros((100, 100, 3), dtype=np.uint8)
        changed = baseline.copy()
        changed[50, 50, 1] = 1
        result = frame_difference(baseline, changed)
        self.assertEqual(result["changed_pixels"], 1)
        self.assertEqual(result["max_channel_delta"], 1)

    def test_new_failure_handler_requires_inventory_decision(self) -> None:
        """Detect a background/failure path addition even when no UI control changes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "src"
            source.mkdir()
            path = source / "backend.py"
            path.write_text("def run():\n    return 1\n")
            baseline = root / "operations.json"
            atomic_json(baseline, discover_operations(source))
            self.assertEqual(compare_operations(source, baseline).status, "PASS")
            path.write_text(
                "def run():\n    try:\n        return 1\n    except OSError:\n        return 0\n"
            )
            self.assertEqual(compare_operations(source, baseline).status, "FAIL")

    def test_javascript_single_pixel_and_unthrottled_frames(self) -> None:
        """Run the actual JavaScript detector against tiny leaks and pending frame uploads."""
        script = Path(__file__).parent / "stealth" / "detector_test.js"
        process = subprocess.run(
            ["node", str(script)],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,  # Busy CI runners have stalled this CPU-bound check past 15 seconds
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

    def test_composition_requires_a_complete_ordered_edit_sequence(self) -> None:
        """Keep stale or missing composition events distinguishable from a baseline."""
        identity = "input.integrity.stage-7"
        start = {
            "type": "interval-start",
            "data": {"text": "", "editor_selection": [0, 0, ""]},
        }
        end = {
            "type": "interval-end",
            "data": {"text": "é", "editor_selection": [1, 1, ""]},
        }
        edits = [
            {"type": kind, "data": {"editor": True, "isTrusted": True, "data": "é"}}
            for kind in (
                "compositionstart",
                "compositionupdate",
                "compositionend",
                "beforeinput",
                "input",
            )
        ]
        baseline = edit_observation(identity, [start, *edits, end])
        assert baseline is not None
        self.assertTrue(baseline[0])
        self.assertNotEqual(
            baseline, edit_observation(identity, [start, *edits[1:], end])
        )
        self.assertNotEqual(
            baseline, edit_observation(identity, [start, *reversed(edits), end])
        )

    def test_caps_lock_cases_accept_withheld_taps_and_reject_leaks(self) -> None:
        """Match Que's withheld Caps Lock against its baseline and catch a Caps Lock leak."""
        caps = "CapsLock"
        for stage, baseline_keys, action_keys, leaked_keys in (
            # Each key list holds (code, Caps Lock state) pairs and ends with the final text.
            (
                8,
                [("KeyA", False), ("KeyA", False), ("KeyA", False), "aaa"],
                [("KeyA", False), ("KeyA", False), ("KeyA", False), "aaa"],
                [("KeyA", False), (caps, False), ("KeyA", True), "aAa"],
            ),
            (
                9,
                [("KeyA", True), (caps, True), ("KeyA", False), "Aa"],
                [("KeyA", True), (caps, True), ("KeyA", False), "Aa"],
                [("KeyA", True), ("KeyA", True), "AA"],
            ),
        ):
            with self.subTest(stage=stage):
                identity = f"input.integrity.stage-{stage}"

                def observe(keys: list[Any], identity: str = identity) -> Any:
                    """Return the edit observation for one interval of trusted key-downs."""
                    events = interval_events(
                        {"attempt": "fixture", "start_ms": 1000, "end_ms": 4000}
                    )
                    for event in (events[0], events[-1]):
                        event["data"].update(text="", editor_selection=None)
                    events[-1]["data"]["text"] = keys[-1]
                    events[-1:-1] = [
                        {
                            "type": "keydown",
                            "data": {
                                "code": code,
                                "capsLock": lock,
                                "isTrusted": True,
                                "editor": True,
                            },
                        }
                        for code, lock in keys[:-1]
                    ]
                    return edit_observation(identity, events)

                baseline = observe(baseline_keys)
                assert baseline is not None
                self.assertTrue(baseline[0])
                self.assertEqual(observe(action_keys), baseline)
                leaked = observe(leaked_keys)
                assert leaked is not None
                self.assertEqual(leaked[1:3], baseline[1:3])
                self.assertNotEqual(leaked[3:], baseline[3:])

    def test_owned_requests_need_matching_worker_delivery_and_timing(self) -> None:
        """Reject unrelated resource or worker events in a live network measurement."""
        trial = {
            "scenario": {
                "proof": [
                    "service_worker_probe",
                    "resource_timing_probe",
                    "owned_endpoint_probe",
                ]
            }
        }
        url = "http://127.0.0.1:8765/api/ping?observation=sample"
        measured: list[dict[str, Any]] = [
            {
                "type": "owned-endpoint",
                "data": {"url": url, "control": "owned reachable endpoint"},
            },
            {"type": "resource", "data": {"name": url, "initiatorType": "fetch"}},
            {"type": "service-worker", "data": {"url": url, "type": "owned-fetch"}},
        ]
        self.assertFalse(observation_errors(trial, measured, measured, None))
        measured[2]["data"]["url"] = url + "-other"
        self.assertTrue(observation_errors(trial, measured, measured, None))


if __name__ == "__main__":
    unittest.main()
