"""Verify local pass history and browser permission control evidence."""

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from capture.audio import microphone_result
from capture.contracts import Cell
from capture.diagnostics import page_result
from stealth.analysis import randomized_schedule
from stealth.desktop import _capture, history
from stealth.hosted_browser import PERMISSION_CONTEXTS, evaluate_permissions
from stealth.isolation import digest
from stealth.network_policy import MARKER
from stealth.network_policy import evaluate as evaluate_network
from stealth.resource_smoke import compare_resources
from stealth.results import Result, atomic_json


class DesktopHistoryTests(unittest.TestCase):
    """Keep verified passes across failures, interruptions, and checkout changes."""

    def test_latest_attempt_and_last_verified_pass(self) -> None:
        """Keep older passes and invalidate altered reports or changed inputs."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fingerprint = {
                "source": {"src/que.py": "first"},
                "browsers": {"chrome": [1, 0]},
                "monitors": [(0, 0)],
            }
            ok = self._record(root, 1, fingerprint, "PASS")
            broken = self._record(root, 3, fingerprint, "PASS")
            (broken / "report.json").write_text("{}", encoding="utf-8")
            self._record(root, 2, fingerprint, "FAIL")
            self._record(root, 4, fingerprint, None)
            current = {**fingerprint, "browsers": {"chrome": [1, 0], "edge": [1, 0]}}
            status = history(root, current)
            self.assertEqual(status["latest"]["status"], "INCOMPLETE")
            self.assertEqual(status["latest"]["time_ms"], 4)
            self.assertEqual(status["last_pass"]["report"], str(ok / "report.json"))
            self.assertFalse(status["last_pass"]["stale"])
            self.assertEqual(status["case_last_pass"]["capture.main"]["time_ms"], 11)
            different = history(root, {**current, "source": {"src/que.py": "changed"}})
            self.assertTrue(different["last_pass"]["stale"])
            self.assertFalse(different["last_pass"]["matches_checkout"])
            self.assertTrue(different["last_pass"]["matches_browsers"])

    def _record(
        self, root: Path, start: int, fingerprint: dict[str, Any], summary: str | None
    ) -> Path:
        """Write a completed report receipt or a checkpoint from an interrupted run."""
        directory = root / f"desktop-{start}"
        directory.mkdir()
        record = {"started_ms": start, "fingerprint": fingerprint}
        if summary:
            report = directory / "report.json"
            atomic_json(
                report,
                {
                    "summary": summary,
                    "results": [
                        {"check": "capture.main", "status": summary, "executed": True}
                    ],
                },
            )
            record.update(finished_ms=start + 10, report_sha256=digest(report))
        atomic_json(directory / "desktop-attempt.json", record)
        return directory


class HostedPermissionTests(unittest.TestCase):
    """Require observed allow and deny controls from the registered browser frames."""

    def test_missing_pixels_and_unexpected_grants_fail(self) -> None:
        """Reject live tracks with empty pixels and grants in the non-delegated frame."""
        events: list[dict[str, Any]] = []
        for context in PERMISSION_CONTEXTS:
            events.append(
                {
                    "type": "permission-control",
                    "data": {
                        "context": context,
                        "origin": "http://localhost:10"
                        if context.endswith("cross-origin")
                        else "http://127.0.0.1:10",
                        "isolated": True,
                        "outcome": "denied"
                        if context == "non-delegated-cross-origin"
                        else "returned",
                        "tracks": [
                            {"kind": kind, "id": kind, "live": True}
                            for kind in (
                                ("audio", "video")
                                if context == "top-camera-and-microphone"
                                else ("audio",)
                            )
                        ],
                        "video": {"width": 16, "height": 16, "painted": True},
                        "stopped": True,
                    },
                }
            )
        self.assertTrue(
            all(
                result.status == "PASS"
                for result in evaluate_permissions({"session": events}, "chrome", True)
            )
        )
        events[-1]["data"]["video"]["painted"] = False
        events[3]["data"]["outcome"] = "returned"
        self.assertEqual(
            [
                result.status
                for result in evaluate_permissions({"session": events}, "chrome", True)
            ],
            ["PASS", "PASS", "PASS", "FAIL", "PASS", "FAIL"],
        )


class DesktopBrowserStateTests(unittest.TestCase):
    """Retain observable losses even if another phase lacks page evidence."""

    def test_page_loss_survives_missing_samples_elsewhere(self) -> None:
        """Require post-action samples, and report a verified transient focus loss."""
        stable = {"focus": True, "visible": True, "width": 100, "height": 200}
        rows = [
            {**stable, "phase": 6, "received_ns": timestamp} for timestamp in (1, 2)
        ]
        rows.extend(
            {**stable, "phase": 10, "received_ns": timestamp} for timestamp in (10, 11)
        )
        self.assertEqual(page_result(rows, {"10": 10}).status, "PASS")
        self.assertEqual(page_result(rows, {"10": 10, "11": 20}).status, "INCONCLUSIVE")
        self.assertEqual(
            page_result(
                [
                    *rows,
                    {**stable, "event": "pointermove", "phase": 10, "received_ns": 12},
                ],
                {"10": 10},
            ).status,
            "FAIL",
        )
        rows.append({**stable, "phase": 10, "received_ns": 12, "focus": False})
        finding = page_result(rows, {"10": 10, "11": 20})
        self.assertEqual(finding.status, "FAIL")
        self.assertEqual(finding.gaps, ["11"])

    def test_real_microphone_requires_signal_and_live_samples(self) -> None:
        """Distinguish acoustic calibration, a measured drop, and unavailable hardware."""
        rows = [
            {
                "phase": phase,
                "time": phase * 1000 + index * 100,
                "rms": 0.05,
                "tone": 0.85,
                "live": True,
            }
            for phase in (80, 81, 82)
            for index in range(12)
        ]
        probe = {"status": "live", "samples": rows}
        states = [{"recording": False}, {"recording": True}, {"recording": False}]
        self.assertEqual(microphone_result(probe, states).status, "PASS")
        rows[18]["live"] = False
        self.assertEqual(microphone_result(probe, states).status, "FAIL")
        self.assertEqual(
            microphone_result(
                {
                    **probe,
                    "samples": rows[:12],
                    "events": [{"phase": 81, "event": "ended"}],
                },
                states,
            ).status,
            "FAIL",
        )
        self.assertEqual(
            microphone_result({**probe, "samples": rows[12:]}, states).status,
            "INCONCLUSIVE",
        )
        self.assertEqual(
            microphone_result({"status": "NotFoundError"}, states).status, "UNSUPPORTED"
        )

    def test_owned_requests_must_match_the_permission_state(self) -> None:
        """Detect a request received while permission was denied or revoked."""
        phases = [
            {"phase": "default", "state": "prompt", "endpoint_receipts": 0},
            {
                "phase": "granted",
                "state": "granted",
                "marker": MARKER,
                "status": 200,
                "endpoint_receipts": 1,
            },
            {
                "phase": "denied",
                "state": "denied",
                "error": "TypeError",
                "endpoint_receipts": 0,
            },
            {
                "phase": "revoked",
                "state": "prompt",
                "error": "TimeoutError",
                "endpoint_receipts": 0,
            },
            {
                "phase": "reacquired",
                "state": "granted",
                "marker": MARKER,
                "status": 200,
                "endpoint_receipts": 1,
            },
        ]
        self.assertEqual(evaluate_network(phases).status, "PASS")
        phases[2]["endpoint_receipts"] = 1
        self.assertEqual(evaluate_network(phases).status, "FAIL")
        self.assertEqual(evaluate_network(phases[:-1]).status, "FAIL")
        self.assertEqual(
            evaluate_network([{"feature": "unsupported"}]).status, "UNSUPPORTED"
        )

    def test_resource_comparison_rejects_missing_and_ineffective_controls(self) -> None:
        """Require samples and an effective load, then retain a reproducible distinction."""
        schedule = randomized_schedule(412)
        pairs: list[list[dict[str, Any]]] = [
            [
                {
                    "order": order,
                    "baseline": {"worker": 10},
                    "sham": {"worker": 10},
                    "action": {"worker": 13},
                    "load": {"worker": 17},
                }
                for order in batch
            ]
            for batch in schedule
        ]
        with patch("stealth.resource_smoke.METRICS", ("worker",)):
            self.assertEqual(compare_resources(pairs, schedule)[0].status, "FAIL")
            for batch in pairs:
                for pair in batch:
                    pair["load"]["worker"] = 10
            self.assertEqual(
                compare_resources(pairs, schedule)[0].status, "INCONCLUSIVE"
            )
            self.assertEqual(
                compare_resources(pairs[:1], schedule)[0].status, "INCONCLUSIVE"
            )

    def test_automatic_capture_preserves_the_picker_gap(self) -> None:
        """Retain automatic capture evidence and require the ordinary chooser separately."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ordinary, automatic = root / "ordinary", root / "automatic"
            ordinary.mkdir()
            atomic_json(ordinary / "attempt.json", {"picker_unavailable": True})
            cell = Cell("chrome-local", "tab", "default", 0, 1)
            with (
                patch("stealth.desktop.unlocked_desktop", return_value=True),
                patch("stealth.desktop.matrix", return_value=[cell]),
                patch("stealth.desktop.preflight", return_value=[]),
                patch("stealth.desktop.stage", return_value={"hashes": {}}),
                patch(
                    "stealth.desktop.run_cell", side_effect=[ordinary, automatic]
                ) as run,
                patch(
                    "stealth.desktop.assess",
                    side_effect=[[], [Result(f"{cell.id}.main", "PASS", "measured")]],
                ),
            ):
                results = {
                    result.check: result
                    for result in _capture(
                        root,
                        root,
                        {
                            "source": {},
                            "browsers": {"chrome": [1, 0]},
                            "monitors": [{}],
                        },
                        ["chrome"],
                        False,
                    )
                }
            self.assertEqual(results[f"{cell.id}.main"].status, "PASS")
            self.assertEqual(results[f"{cell.id}.picker"].status, "INCONCLUSIVE")
            self.assertTrue(results[f"{cell.id}.picker"].required)
            self.assertEqual(run.call_args.args[2].apps, {})

    def test_hosted_share_filter_records_only_that_share_and_never_nothing(
        self,
    ) -> None:
        """Split hosted capture by share type without letting an empty split pass."""
        cells = [
            Cell("chrome-local", source, "default", 0, 1)
            for source in ("monitor", "window", "tab")
        ]
        identity = {"source": {}, "browsers": {"chrome": [1, 0]}, "monitors": [{}]}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            atomic_json(root / "attempt.json", {"state": "complete", "fixture_pid": 1})
            with (
                patch("stealth.desktop.unlocked_desktop", return_value=True),
                patch("stealth.desktop.matrix", return_value=cells),
                patch("stealth.desktop.preflight", return_value=[]),
                patch("stealth.desktop.stage", return_value={"hashes": {}}),
                patch("stealth.desktop.run_cell", return_value=root) as run,
                patch("stealth.desktop.assess", return_value=[]),
            ):
                list(_capture(root, root, identity, ["chrome"], True, "window"))
                self.assertEqual(
                    [call.args[1] for call in run.call_args_list], [cells[1]]
                )
                with self.assertRaisesRegex(ValueError, "No capture cell"):
                    list(_capture(root, root, identity, ["chrome"], True, "region"))

    def test_share_lost_before_the_fixture_is_acquired_again(self) -> None:
        """Retry only shares lost before Que ran, and keep a loss once Que has run."""
        cell = Cell("chrome-local", "window", "default", 0, 1)
        identity = {"source": {}, "browsers": {"chrome": [1, 0]}, "monitors": [{}]}
        lost = {"state": "incomplete", "error": "TargetClosedError during acquisition."}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            attempts = {}
            for name, record in (
                ("lost", lost),
                ("complete", {"state": "complete", "fixture_pid": 1}),
                ("lost-after-fixture", {**lost, "fixture_pid": 1}),
                ("missing", {"state": "incomplete", "error": "playwright"}),
            ):
                attempts[name] = root / name
                attempts[name].mkdir()
                atomic_json(attempts[name] / "attempt.json", record)
            for sequence, expected in (
                (["lost", "complete"], ["lost", "complete"]),
                (["lost", "lost", "lost"], ["lost", "lost", "lost"]),
                (["lost-after-fixture"], ["lost-after-fixture"]),
                (["missing"], ["missing"]),
            ):
                with (
                    patch("stealth.desktop.unlocked_desktop", return_value=True),
                    patch("stealth.desktop.matrix", return_value=[cell]),
                    patch("stealth.desktop.preflight", return_value=[]),
                    patch("stealth.desktop.stage", return_value={"hashes": {}}),
                    patch(
                        "stealth.desktop.run_cell",
                        side_effect=[attempts[name] for name in sequence],
                    ) as run,
                    patch("stealth.desktop.assess", return_value=[]) as assess,
                ):
                    list(_capture(root, root, identity, ["chrome"], True, "window"))
                self.assertEqual(run.call_count, len(expected))
                self.assertEqual(
                    assess.call_args.args[1], attempts[expected[-1]], sequence
                )
