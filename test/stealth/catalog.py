"""Publish coverage contracts from the reviewed audit inventories."""

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path
from typing import Any

from capture.contracts import APPLICATIONS, diagnostic_cases
from capture.contracts import SURFACES as RECORDED_SURFACES
from capture.contracts import matrix as capture_matrix

from stealth.manifest import DESKTOP_PROOF, HOTKEYS, SURFACES, Scenario, scenarios
from stealth.results import Result, atomic_json, read_json, write_guide

ASSETS = Path(__file__).resolve().parents[1]
GUIDED_RUNNER = "test/run_stealth.py --mode full"
MANUAL_RUNNER = "test/manual_site/serve.py"
CAPTURE_RUNNER = "test/run_capture_audit.py"


def guided_catalog(
    assets: Path = ASSETS,
) -> tuple[list[Scenario], dict[str, tuple[str, ...]]]:
    """Map each reviewed inventory entry to the scenario that exercises it."""
    snapshots = assets / "stealth"
    inventory = read_json(snapshots / "inventory.json")
    entries = {
        **{
            f"hotkey:{name}": tuple(
                f"key.{name}.{variant}"
                for variant in ("normal", "release-modifier-first", "hidden", "stress")
            )
            for _, _, name, _, _ in HOTKEYS
        },
        **{
            f"control:{key}": tuple(
                f"control.{key}.stage-{index}" for index in range(1, 7)
            )
            for key in inventory["controls"]
        },
        **{
            f"surface:{name}": tuple(
                f"capture.{name}.stage-{index}" for index in range(1, 7)
            )
            for name in SURFACES
        },
        **{
            f"operation:{key}": (f"operation.{key}",)
            for key, row in read_json(snapshots / "operations.json").items()
            if row["category"] in {"background", "failure"}
        },
    }
    specs = scenarios(inventory)
    groups = Counter(
        json.dumps(row, sort_keys=True)
        for row in read_json(snapshots / "qt-controls.json")
    )
    additions = [
        (
            "connection",
            entry,
            f"Trigger the reviewed signal connection {entry}.",
            "Retain the triggering input, signal emission and resulting handler state.",
        )
        for entry in inventory["connections"]
    ] + [
        (
            "instantiated",
            entry,
            f"Locate all {count} matching instantiated controls: {entry}.",
            "Retain each control's identity, enabled state and outcome when operated or disabled.",
        )
        for entry, count in groups.items()
    ]
    for kind, entry, action, completion in additions:
        case = f"{kind}.{hashlib.sha256(entry.encode()).hexdigest()[:16]}"
        entries[f"{kind}:{entry}"] = (case,)
        if kind == "connection":
            source, _, connection = entry.partition(":")
            owner, _, expression = connection.partition("/")
            signal, handler = expression.split(".connect(", 1)
            operation = {
                "kind": kind,
                "identity": entry,
                "signal": signal,
                "handler": handler.removesuffix(")"),
                "owner": f"{source}:{owner}",
            }
        else:
            operation = {
                "kind": kind,
                "identity": entry,
                "control": json.loads(entry),
                "count": groups[entry],
            }
        specs.append(
            Scenario(
                case,
                action,
                completion,
                "Page event order, focus, visible state and native action evidence.",
                "Record observable effects and retain independent evidence of the action.",
                proof=(
                    "physical_action",
                    "state_transition",
                    "operation_trace",
                    *DESKTOP_PROOF,
                ),
                operation=operation,
            )
        )
    return specs, entries


def physical_catalog(
    guided: list[Scenario],
) -> list[dict[str, Any]]:
    """Combine local runner contracts under stable logical case IDs."""
    specs = [{**asdict(item), "runner": GUIDED_RUNNER} for item in guided]
    for row in read_json(ASSETS / "manual_site/catalog.json"):
        specs.append(
            {
                "id": row["id"],
                "action": row["title"],
                "observations": " ".join(row.get("steps") or []) or row["title"],
                "completion": row.get("evidence")
                or "Retain the manual site's observations and case result.",
                "runner": MANUAL_RUNNER,
            }
        )
    for context in (
        "top",
        "same-origin",
        "delegated-cross-origin",
        "non-delegated-cross-origin",
    ):
        for isolation in ("ordinary", "isolated"):
            for probe in (
                "clipboard",
                "file",
                "microphone",
                "camera",
                "display",
                "display-audio",
                "worker",
                "storage",
                "owned-network",
                "combined",
            ):
                specs.append(
                    {
                        "id": f"permission.{isolation}.{context}.{probe}",
                        "action": f"Exercise {probe} in the {context} {isolation} page.",
                        "completion": "Retain matched baseline and action samples with simultaneous camera, microphone, display-audio, file and clipboard access. Review the retained media for exposure."
                        if probe == "combined"
                        else "Export the recorded grant, denial, revocation and reacquisition outcomes, including unsupported API results.",
                        "observations": "Actual API response, permission transitions and effective frame policy.",
                        "runner": f"{MANUAL_RUNNER} (permissions.html)",
                    }
                )
    for cell in capture_matrix(list(APPLICATIONS), (0,), 1):
        automatic = cell.app in {"edge-local", "chrome-local"}
        for name in (
            *RECORDED_SURFACES,
            *diagnostic_cases(cell, multiple_displays=True, ordinary_picker=automatic),
            *(
                ("page-state", "pointer-state", "microphone", "idle-hidden")
                if automatic
                else ()
            ),
        ):
            specs.append(
                {
                    "id": f"recording.{cell.app}.{cell.source}.{cell.mode}.{name}",
                    "action": f"Exercise {name} while recording {cell.source} in {cell.app} ({cell.mode}).",
                    "completion": "Retain decoded recorder or receiver media and control frames for each configured display and repeat, or record the unsupported combination.",
                    "observations": "Decoded frames, calibrated differences and receiver diagnostics.",
                    "runner": "test/run_stealth.py --mode desktop"
                    if automatic
                    else CAPTURE_RUNNER,
                    "result_pattern": f"{cell.app}.{cell.source}.{cell.mode}.display-<index>.<repeat>.{name}",
                }
            )
    return specs


def publish_catalog(
    directory: Path,
    specifications: list[dict[str, Any]],
    entries: dict[str, tuple[str, ...]],
) -> Result:
    """Require unique cases and resolve every reviewed inventory reference."""
    cases = {item["id"]: item for item in specifications}
    missing = sorted(
        {case for references in entries.values() for case in references} - cases.keys()
    )
    unmapped = sorted(entry for entry, references in entries.items() if not references)
    duplicates = sorted(
        case
        for case, count in Counter(item["id"] for item in specifications).items()
        if count > 1
    )
    unobserved = sorted(
        case
        for references in entries.values()
        for case in references
        if case in cases
        and (
            cases[case]["runner"] != GUIDED_RUNNER
            or not set(DESKTOP_PROOF).issubset(cases[case].get("proof", ()))
        )
    )
    atomic_json(
        directory / "coverage-map.json",
        {
            entry: [
                {
                    "scenario": case,
                    "status": "requires-guided-browser-evidence",
                    "operation": cases[case].get("operation"),
                    "proof": cases[case].get("proof", ()),
                    "prerequisites": cases[case].get("prerequisites", ()),
                    "browser_evidence": [],
                    **{
                        field: cases[case][field]
                        for field in ("observations", "completion", "runner")
                    },
                }
                for case in references
                if case in cases
            ]
            for entry, references in entries.items()
        },
    )
    write_guide(directory, specifications)
    return Result(
        "inventory.coverage-map",
        "FAIL"
        if missing or unmapped or duplicates or unobserved or not entries
        else "PASS",
        f"Unknown cases: {missing}; unmapped entries: {unmapped}; duplicate cases: {duplicates}; cases missing desktop evidence: {unobserved}."
        if missing or unmapped or duplicates or unobserved or not entries
        else f"Mapped {len(entries)} reviewed inventory entries to declared scenarios.",
        evidence=["coverage-map.json", "manifest.json"],
    )


def update_catalog(directory: Path, results: list[Result]) -> list[Result]:
    """Bind evaluated browser outcomes to each reviewed action in the guided map."""
    browser_results: dict[str, list[Result]] = defaultdict(list)
    for result in results:
        identity, separator, _ = result.check.partition("|")
        if separator and result.kind != "browser input control":
            browser_results[identity].append(result)
    path = directory / "coverage-map.json"
    mapping = read_json(path)
    for rows in mapping.values():
        for row in rows:
            observations = browser_results.get(row["scenario"], [])
            row["status"] = _measurement_status(observations)
            row["browser_evidence"] = [
                {
                    "result": result.check,
                    "status": result.status,
                    "configuration": result.configuration,
                    "artifacts": result.evidence,
                }
                for result in observations
                if result.executed or result.status == "FAIL"
            ]
    atomic_json(path, mapping)
    return results


def _measurement_status(results: list[Result]) -> str:
    """Keep outstanding configurations and previous failures visible per reviewed action."""
    if any(result.status == "FAIL" for result in results):
        return "failed"
    if not any(result.executed for result in results):
        return "requires-guided-browser-evidence"
    if any(result.required and result.status != "PASS" for result in results):
        return "incomplete"
    return "observed"
