"""Verify local pass history and browser permission control evidence."""

import tempfile
import unittest
from pathlib import Path
from typing import Any

from capture.diagnostics import page_result
from stealth.desktop import history
from stealth.hosted_browser import PERMISSION_CONTEXTS, evaluate_permissions
from stealth.isolation import digest
from stealth.results import atomic_json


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
        rows.append({**stable, "phase": 10, "received_ns": 12, "focus": False})
        finding = page_result(rows, {"10": 10, "11": 20})
        self.assertEqual(finding.status, "FAIL")
        self.assertEqual(finding.gaps, ["11"])
