"""Verify signal inventory comparisons across Python formatting differences."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import FrameType, SimpleNamespace
from typing import cast
from unittest.mock import patch

from run_stealth import full_findings, hosted_offline_result
from stealth import approve
from stealth.catalog import (
    guided_catalog,
    physical_catalog,
    publish_catalog,
    update_catalog,
)
from stealth.coverage import (
    SourceCoverage,
    coverage_results,
    gap_key,
    ratchet_result,
)
from stealth.inventory import compare_inventory
from stealth.results import Result, atomic_json, physical_counts, read_json


class ConnectionInventoryTests(unittest.TestCase):
    """Preserve connection drift detection across Python versions."""

    def setUp(self) -> None:
        """Create a signal connection with the tuple unpacking used by resume settings."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.source = root / "src"
        (self.source / "ui").mkdir(parents=True)
        self.expression = (
            "self.button.clicked.connect(lambda: self.save("
            "[detail for position, detail in enumerate(self.details()) if position != 0]))"
        )
        (self.source / "ui" / "view.py").write_text(
            f"class View:\n    def build(self):\n        {self.expression}\n",
            encoding="utf-8",
        )
        self.prefix = "ui/view.py:View.build/"
        self.baseline = root / "inventory.json"

    def test_tuple_target_parentheses_are_equivalent(self) -> None:
        """Accept the reviewed connection with or without parentheses around the tuple target."""
        for target in ("position, detail", "(position, detail)"):
            with self.subTest(target=target):
                expression = self.expression.replace("position, detail", target)
                atomic_json(
                    self.baseline,
                    {"controls": {}, "connections": [self.prefix + expression]},
                )
                self.assertEqual(
                    compare_inventory(self.source, self.baseline).status, "PASS"
                )

    def test_connection_changes_still_fail(self) -> None:
        """Reject changed handlers, filters, tuple order, locations and removed connections."""
        original = self.prefix + self.expression
        changed = (
            original.replace("self.save", "self.remove"),
            original.replace("!= 0", "== 0"),
            original.replace("position, detail", "detail, position"),
            original.replace("ui/view.py", "ui/other.py"),
            original.replace("View.build", "View.update"),
        )
        for connections in ([], *([item] for item in changed), [original, changed[0]]):
            with self.subTest(connections=connections):
                atomic_json(self.baseline, {"controls": {}, "connections": connections})
                result = compare_inventory(self.source, self.baseline)
                self.assertEqual(result.status, "FAIL")
                self.assertIn("connections", result.reason)


class ExecutionGapRatchetTests(unittest.TestCase):
    """Check that the known execution gaps can only shrink."""

    def test_hosted_audit_rejects_missing_results(self) -> None:
        """Keep a passing ratchet from excusing an absent required result."""
        with tempfile.TemporaryDirectory() as temporary:
            result = hosted_offline_result(
                Path(temporary), [Result("coverage.ratchet", "PASS", "fixture")]
            )
            self.assertEqual(result.status, "FAIL")
            self.assertIn("regressions.offline", result.reason)

    def test_full_prerequisites_survive_report_only(self) -> None:
        """Load an older prerequisite and prefer the durable checkpoint once present."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            missing = {
                "check": "prerequisite.audio",
                "status": "INCONCLUSIVE",
                "reason": "missing device",
            }
            atomic_json(
                root / "report.json",
                {"results": [missing, {**missing, "check": "coverage.execution"}]},
            )
            self.assertEqual(
                [item.check for item in full_findings(root)], ["prerequisite.audio"]
            )
            atomic_json(root / "full-findings.json", [missing])
            atomic_json(root / "report.json", {"results": []})
            self.assertEqual(full_findings(root)[0].reason, "missing device")

    def test_missing_subprocess_trace_fails_even_when_other_traces_cover_every_line(
        self,
    ) -> None:
        """Require independent evidence from every traced runner."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            native = root / "native"
            native.mkdir()
            for name in (
                "source-execution.json",
                "hook-execution.json",
                "source-execution-qt_inventory-1.json",
            ):
                atomic_json(native / name, {"hits": [["file.py", 1]]})
            result = coverage_results(root, root)[0]
            self.assertEqual(result.status, "FAIL")
            self.assertIn("surface_probe", result.reason)

    def test_traced_empty_module_passes_validation(self) -> None:
        """Record no line 0 for an empty module, so its trace stays valid evidence."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()  # Match SourceCoverage's long-name paths
            native = root / "native"
            native.mkdir()
            (root / "__init__.py").write_text("", encoding="utf-8")
            (root / "module.py").write_text("value = 1\n", encoding="utf-8")
            coverage = SourceCoverage(root)
            # Call the tracer directly; sys.settrace would replace the audit's own tracer
            for name, line in (("__init__.py", 0), ("module.py", 1)):
                frame = SimpleNamespace(
                    f_code=SimpleNamespace(co_filename=str(root / name)),
                    f_lineno=line,
                )
                coverage._trace(cast(FrameType, frame), "line", None)
            self.assertEqual(coverage.hits, {("module.py", 1)})
            for name in (
                "source-execution.json",
                "hook-execution.json",
                "source-execution-qt_inventory-1.json",
                "source-execution-surface_probe-1.json",
            ):
                atomic_json(native / name, {"hits": sorted(coverage.hits)})
            self.assertEqual(coverage_results(root, root)[0].status, "PASS")

    def test_new_and_covered_gaps_fail(self) -> None:
        """Fail on new unexecuted code and on known gaps that tests now execute."""
        gap = {"source": "a.py", "kind": "If", "trigger": "if x:"}
        known = [gap_key(gap)]
        self.assertEqual(ratchet_result([gap], known).status, "PASS")
        self.assertEqual(
            ratchet_result([gap, {**gap, "trigger": "if y:"}], known).status, "FAIL"
        )
        self.assertEqual(ratchet_result([], known).status, "FAIL")


class CoverageCatalogTests(unittest.TestCase):
    """Resolve the checked-in inventories against the exact scenario IDs."""

    def test_every_reviewed_entry_points_to_a_local_runner(self) -> None:
        """Publish observed effects and proof, and reject dangling inventory additions."""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            guided, entries = guided_catalog()
            cases = physical_catalog(guided)
            self.assertEqual(publish_catalog(directory, cases, entries).status, "PASS")
            mapping = read_json(directory / "coverage-map.json")
            self.assertEqual(len(mapping["surface:main overlay"]), 6)
            self.assertEqual(len(mapping["hotkey:toggle_history"]), 4)
            self.assertTrue(any(key.startswith("connection:") for key in mapping))
            self.assertTrue(any(key.startswith("instantiated:") for key in mapping))
            self.assertTrue(any(key.startswith("operation:") for key in mapping))
            self.assertTrue(
                all(
                    {"frames", "physical_configuration", "capture_extent"}
                    <= set(row["proof"])
                    for rows in mapping.values()
                    for row in rows
                )
            )
            self.assertIn("kbd.caps-challenge", {item["id"] for item in cases})
            counts = physical_counts(
                directory,
                [
                    Result("kbd.caps-challenge|first", "FAIL", "marker recovered"),
                    Result("kbd.caps-challenge|second", "PASS", "clean retry"),
                ],
            )
            self.assertEqual(counts["failed"], 1)
            self.assertEqual(counts["unmeasured"], len(cases) - 1)
            first, second, third, _ = entries["hotkey:toggle_history"]
            update_catalog(
                directory,
                [
                    Result(
                        f"{first}|fixture",
                        "PASS",
                        "observed",
                        evidence=["receipt.json"],
                    ),
                    Result(f"{second}|original", "FAIL", "unexpected effect"),
                    Result(f"{second}|retry", "PASS", "clean retry"),
                    Result(
                        f"{third}|missing",
                        "INCONCLUSIVE",
                        "no action receipt",
                        executed=False,
                    ),
                ],
            )
            rows = read_json(directory / "coverage-map.json")["hotkey:toggle_history"]
            self.assertEqual(
                [row["status"] for row in rows],
                [
                    "observed",
                    "failed",
                    "requires-guided-browser-evidence",
                    "requires-guided-browser-evidence",
                ],
            )
            self.assertEqual(
                rows[0]["browser_evidence"][0]["artifacts"], ["receipt.json"]
            )
            invalid = publish_catalog(
                directory, cases, {**entries, "addition": (), "stale": ("missing",)}
            )
            self.assertEqual(invalid.status, "FAIL")
            self.assertIn("addition", invalid.reason)
            self.assertIn("missing", invalid.reason)
            stripped = [
                {**case, "proof": []}
                if case["id"] == "capture.main overlay.stage-1"
                else case
                for case in cases
            ]
            self.assertEqual(
                publish_catalog(directory, stripped, entries).status, "FAIL"
            )


class OperationApprovalTests(unittest.TestCase):
    """Approve only reviewed operation changes, and code that merely moved lines."""

    def test_moved_code_is_approved_but_real_changes_are_not(self) -> None:
        """Let --moved approve shifted operations while a real change stays unapproved."""
        moved = {
            "category": "routine",
            "source": "a.py",
            "expression": "def f():",
            "sha256": "1",
        }
        changed = {
            "category": "branch",
            "source": "a.py",
            "expression": "if x:",
            "sha256": "2",
        }
        baseline = {
            "a.py:1:routine": {**moved, "line": 1},
            "a.py:5:branch": {**changed, "line": 5},
        }
        current = {
            "a.py:3:routine": {**moved, "line": 3},
            "a.py:7:branch": {**changed, "line": 7, "sha256": "3"},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operations.json"
            atomic_json(path, baseline)
            with (
                patch.object(approve, "APPROVED", path),
                patch.object(approve, "discover_operations", return_value=current),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(approve._approve_operations([], moved=True), 0)
                result = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(result["a.py:3:routine"], current["a.py:3:routine"])
                self.assertNotIn("a.py:1:routine", result)
                self.assertNotIn(
                    "a.py:7:branch", result
                )  # A real change still needs review
                self.assertEqual(
                    approve._approve_operations(["a.py:7:branch", "a.py:5:branch"]), 0
                )
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), current)


if __name__ == "__main__":
    unittest.main()
