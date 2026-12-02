"""Persist auditable results and reject incomplete negative observations."""

import html
import itertools
import json
import os
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from stealth.evidence import observation_errors, review_proof

Status = Literal["PASS", "FAIL", "INCONCLUSIVE", "UNSUPPORTED"]


@dataclass
class Result:
    """Describe one measured check and its exact scope."""

    check: str
    status: Status
    reason: str
    kind: str = "native diagnostic"
    configuration: dict[str, Any] = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)
    required: bool = True
    executed: bool = True
    gaps: list[str] = field(default_factory=list)


def atomic_json(path: Path, value: Any) -> None:
    """Replace a JSON checkpoint after flushing its complete contents."""
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    # Windows background scanners briefly lock freshly written files (~1 in 4,000 replaces).
    for remaining in range(40, -1, -1):
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(value, handle, indent=2, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(path)
            return
        except PermissionError:
            if not remaining:
                raise
            time.sleep(0.025)


def read_json(path: Path) -> Any:
    """Read a UTF-8 JSON evidence file."""
    return json.loads(path.read_text(encoding="utf-8"))


def verdict(results: list[Result]) -> tuple[str, int]:
    """Return a failure-first summary without converting missing coverage to success."""
    if any(result.status == "FAIL" for result in results):
        return "FAIL", 1
    if not results or any(
        result.required and result.status != "PASS" for result in results
    ):
        return "INCOMPLETE", 2
    return "PASS", 0


def assess_trial(
    trial: dict[str, Any],
    events: list[dict[str, Any]],
    requirements: list[str],
    directory: Path | None = None,
    session_events: list[dict[str, Any]] | None = None,
) -> Result:
    """Require action, observer health, calibration, and reviewed evidence for a pass."""
    configuration = trial.get("configuration", {})
    result = Result(
        trial["id"], "INCONCLUSIVE", "Unfinished trial.", "browser", configuration
    )
    result.configuration = {
        **configuration,
        "observed_event_types": sorted({event["type"] for event in events}),
    }
    missing, verified_paths = review_proof(
        trial, session_events or events, requirements, directory
    )
    result.evidence = list(dict.fromkeys([*trial.get("evidence", []), *verified_paths]))
    missing.extend(trial.get("gaps", []))
    missing.extend(
        observation_errors(trial, events, session_events or events, directory)
    )
    if not trial.get("completion"):
        missing.append("action completion evidence")
    if not trial.get("review"):
        missing.append("evidence review")
    if not trial.get("end_ms") or not trial.get("start_ms"):
        missing.append("complete measurement interval")
    elif trial["end_ms"] - trial["start_ms"] < 2000:
        missing.append("measurement interval of at least two seconds")
    if not events or not any(event["type"] == "heartbeat" for event in events):
        missing.append("observer heartbeat")
    if any(
        event["type"]
        in (
            "logger-error",
            "overflow",
            "pagehide",
            "observer-error",
            "probe-error",
            "rtc-error",
        )
        for event in events
    ):
        missing.append("healthy observer")
    times = (
        [trial.get("start_ms", 0)]
        + [event["wall_ms"] for event in events if event["type"] == "heartbeat"]
        + [trial.get("end_ms", 0)]
    )
    if any(b - a > 3500 or b < a for a, b in itertools.pairwise(times)):
        missing.append("continuous heartbeat (maximum gap 3.5 seconds)")
    if trial.get("transport_error"):
        missing.append("lossless evidence transport")
    if any(
        event["type"] in ("blur", "pagehide")
        or event.get("data", {}).get("hasFocus") is False
        for event in events
    ):
        missing.append("focused observer throughout the interval")
    starts = [event for event in events if event["type"] == "interval-start"]
    ends = [event for event in events if event["type"] == "interval-end"]
    if len(starts) != 1 or len(ends) != 1:
        missing.append("exactly one durable start/end marker")
    elif (
        starts[0]["wall_ms"] != trial.get("start_ms")
        or ends[0]["wall_ms"] != trial.get("end_ms")
        or not starts[0].get("data", {}).get("hasFocus")
        or starts[0].get("data", {}).get("visibility") != "visible"
        or starts[0]["seq"] >= ends[0]["seq"]
    ):
        missing.append("focused, visible, fully bounded observer interval")
    if ends and ends[0].get("data", {}).get("transportFailed"):
        missing.append("uninterrupted transport during measurement")
    result.gaps = list(dict.fromkeys(missing))
    if trial.get("leaks"):
        result.status, result.reason = "FAIL", "; ".join(trial["leaks"])
        if result.gaps:
            result.reason += " Coverage gaps: " + ", ".join(result.gaps)
    elif trial.get("unsupported"):
        result.status, result.reason = "UNSUPPORTED", str(trial["unsupported"])
    elif missing:
        result.reason = "Missing: " + ", ".join(missing)
    else:
        result.status = "PASS"
        result.reason = f"Reviewed bounded observation: {trial['review']}"
    return result


def case_counts(results: list[Result]) -> dict[str, int]:
    """Count distinct cases and keep retries from inflating execution totals."""
    groups: dict[str, list[Result]] = {}
    for result in results:
        groups.setdefault(result.check.partition("|attempt=")[0], []).append(result)
    counts = dict.fromkeys(
        (
            "declared",
            "executed",
            "passed",
            "failed",
            "unsupported",
            "unmeasured",
            "inconclusive",
        ),
        0,
    )
    counts["declared"] = len(groups)
    for history in groups.values():
        counts[
            "executed" if any(item.executed for item in history) else "unmeasured"
        ] += 1
        statuses = {
            item.status for item in history if item.required or item.status == "FAIL"
        }
        if not statuses:
            statuses = {item.status for item in history}
        for status, key in (
            ("FAIL", "failed"),
            ("INCONCLUSIVE", "inconclusive"),
            ("UNSUPPORTED", "unsupported"),
            ("PASS", "passed"),
        ):
            if status in statuses:
                counts[key] += 1
                break
    return counts


def physical_counts(directory: Path, results: list[Result]) -> dict[str, int]:
    """Count logical local cases across their configurations and retained retries."""
    cases: dict[str, set[str]] = {
        item["id"]: set() for item in read_json(directory / "manifest.json")
    }
    executed: set[str] = set()
    for result in results:
        case, separator, _ = result.check.partition("|")
        if not separator or case not in cases:
            continue
        if result.executed:
            executed.add(case)
        if result.required or result.status == "FAIL":
            cases[case].add(result.status)
    counts = dict.fromkeys(("passed", "failed", "unsupported", "inconclusive"), 0)
    for case in executed:
        states = cases[case]
        if "FAIL" in states:
            counts["failed"] += 1
        elif "INCONCLUSIVE" in states or not states:
            counts["inconclusive"] += 1
        elif "UNSUPPORTED" in states:
            counts["unsupported"] += 1
        else:
            counts["passed"] += 1
    return {
        **counts,
        "declared": len(cases),
        "executed": len(executed),
        "unmeasured": len(cases) - len(executed),
    }


def write_reports(
    directory: Path, metadata: dict[str, Any], results: list[Result]
) -> int:
    """Write JSON, JUnit, and a self-contained HTML index with evidence links."""
    if (
        metadata.get("mode") == "full"
        and metadata.get("package_layout") == "onefile"
        and not any(result.check == "packaged.runtime-paths" for result in results)
    ):
        results = [
            *results,
            Result(
                "packaged.runtime-paths",
                "INCONCLUSIVE",
                "Custom/single-file runtime data paths have not been verified; use the project's standalone distribution for release validation.",
            ),
        ]
    summary, code = verdict(results)
    payload = {
        "schema": 1,
        "updated_ms": time.time_ns() // 1_000_000,
        "summary": summary,
        "counts": case_counts(results),
        "metadata": metadata,
        "results": [asdict(result) for result in results],
    }
    if "physical_cases_by_runner" in metadata:
        counts = physical_counts(
            directory, [] if metadata.get("hosted_verdict") else results
        )
        metadata["physical_counts"] = counts
        metadata["outstanding_physical_cases"] = (
            counts["unmeasured"] + counts["inconclusive"] + counts["unsupported"]
        )
        metadata["physical_verdict"] = (
            "FAIL"
            if counts["failed"]
            else "INCOMPLETE"
            if metadata["outstanding_physical_cases"]
            else "PASS"
        )
    if (directory / "coverage-map.json").is_file():
        declared = {
            row["scenario"]
            for rows in read_json(directory / "coverage-map.json").values()
            for row in rows
        }
        mapped: dict[str, list[dict[str, Any]]] = {
            case: [] for case in sorted(declared)
        }
        for result in results:
            case_id = result.check.partition("|")[0]
            if case_id in mapped and "|attempt=" in result.check:
                mapped[case_id].append(
                    {
                        "result": result.check,
                        "status": result.status,
                        "executed": result.executed,
                    }
                )
        payload["mapped_case_attempts"] = mapped
    if metadata.get("hosted_verdict"):
        hosted = metadata.get("hosted_verdict", summary)
        payload["hosted_verdict"] = hosted
        step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if step_summary:
            with Path(step_summary).open("a", encoding="utf-8") as handle:
                handle.write(
                    f"\n### Hosted {metadata.get('browser', 'offline')} verdict — {hosted}\n\n"
                )
                if "browser_version" in metadata:
                    handle.write(
                        f"Browser {metadata['browser_version']}, isolated = {metadata['cross_origin_isolated']}.\n\n"
                    )
                handle.write(f"Cases: {json.dumps(payload['counts'])}.\n\n")
                if "outstanding_physical_cases" in metadata:
                    handle.write(
                        f"Outstanding local cases: {metadata['outstanding_physical_cases']}.\n\n"
                    )
                handle.writelines(
                    f"- `{runner}` — {count} listed cases\n"
                    for runner, count in metadata.get(
                        "physical_cases_by_runner", {}
                    ).items()
                )
                handle.write("\n")
                handle.write(
                    "The uploaded guide lists the outstanding physical evidence.\n\n"
                )
    atomic_json(directory / "report.json", payload)
    suite = ET.Element(
        "testsuite",
        name="Que browser observability",
        tests=str(len(results)),
        failures=str(sum(r.status == "FAIL" for r in results)),
        skipped=str(sum(r.status in ("INCONCLUSIVE", "UNSUPPORTED") for r in results)),
    )
    rows = []
    for result in results:
        case = ET.SubElement(
            suite, "testcase", name=result.check, classname=result.kind
        )
        if result.status != "PASS":
            ET.SubElement(
                case,
                "failure" if result.status == "FAIL" else "skipped",
                message=result.reason,
                type=result.status,
            ).text = result.reason
        ET.SubElement(case, "system-out").text = json.dumps(asdict(result))
        links = " ".join(
            f'<a href="{html.escape(path, quote=True)}">evidence</a>'
            for path in result.evidence
        )
        rows.append(
            f"<tr><td>{html.escape(result.check)}</td><td>{result.status}</td><td>{html.escape(result.kind)}</td>"
            f"<td>{html.escape(result.reason)}</td><td><pre>{html.escape(json.dumps(result.configuration, indent=2))}</pre>{links}</td></tr>"
        )
    ET.ElementTree(suite).write(
        directory / "junit.xml", encoding="utf-8", xml_declaration=True
    )
    (directory / "report.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>Que observability audit</title>'
        "<style>body{font:16px system-ui;margin:2rem}table{border-collapse:collapse}td,th{border:1px solid #888;padding:.5rem;text-align:left}pre{white-space:pre-wrap}</style>"
        f"<h1>Que observability audit: {summary}</h1>"
        f"<p>Case counts: {html.escape(json.dumps(payload['counts']))}</p>"
        + (
            f"<p>Hosted verdict: {html.escape(str(payload['hosted_verdict']))}</p>"
            if "hosted_verdict" in payload
            else ""
        )
        + "<p>Measured protections, exposures, and coverage gaps. This is not a certificate of universal invisibility. "
        "Native diagnostics are not website capabilities. Required unsupported checks leave validation incomplete.</p>"
        + (
            '<p><a href="guide.html">Action reproduction and cleanup guide</a></p>'
            if (directory / "guide.html").exists()
            else ""
        )
        + f"<details><summary>Configuration</summary><pre>{html.escape(json.dumps(metadata, indent=2))}</pre></details>"
        "<table><tr><th>Check</th><th>Result</th><th>Observation scope</th><th>Finding</th><th>Configuration / evidence</th></tr>"
        + "".join(rows)
        + "</table>",
        encoding="utf-8",
    )
    return code


def write_guide(directory: Path, specifications: list[dict[str, Any]]) -> None:
    """Write reproduction and cleanup contracts once alongside the full matrix report."""
    specifications = [
        {"runner": "test/run_stealth.py --mode full", **item} for item in specifications
    ]
    atomic_json(directory / "manifest.json", specifications)
    rows = []
    for item in specifications:
        rows.append(
            f"<h2>{html.escape(item['id'])}</h2><p>{html.escape(item['action'])}</p>"
            f"<p>Primary runner: <code>{html.escape(item['runner'])}</code></p>"
            f"<p>Prerequisites: {html.escape(', '.join(item.get('prerequisites', ['local desktop and synthetic fixture'])))}</p>"
            f"<p>Completion evidence: {html.escape(item['completion'])}</p>"
            f"<p>Observe: {html.escape(item['observations'])}</p>"
            + (
                f"<p>Recorder result: <code>{html.escape(item['result_pattern'])}</code></p>"
                if "result_pattern" in item
                else ""
            )
            + (
                f"<p>{html.escape(item['protection'])}</p>"
                if "protection" in item
                else ""
            )
            + (
                f"<p>Required proof: {html.escape(', '.join(item['proof']))}</p>"
                if "proof" in item
                else ""
            )
            + (
                f"<p>Cleanup: {html.escape(item['cleanup'])}</p>"
                if "cleanup" in item
                else ""
            )
        )
    (directory / "guide.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>Audit reproduction guide</title><h1>Reproduction guide</h1>'
        "<p>Each declared case lists its primary runner and the local evidence it requires.</p>"
        + "".join(rows),
        encoding="utf-8",
    )
