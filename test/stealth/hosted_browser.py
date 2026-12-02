"""Evaluate three synthetic detector controls through the installed browser and loopback recorder."""

import argparse
import ast
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any

import pywintypes  # type: ignore[import-untyped]
import win32api  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_stealth import ASSETS, REPOSITORY, browser_path

from stealth.analysis import randomized_schedule
from stealth.catalog import guided_catalog, physical_catalog, publish_catalog
from stealth.evidence import (
    frame_comparisons,
    operation_established,
    validate_reference,
)
from stealth.experiments import CONDITIONS
from stealth.isolation import child_environment, digest, stage
from stealth.manifest import Scenario, matrix, statistical_scenarios
from stealth.results import (
    Result,
    assess_trial,
    atomic_json,
    read_json,
    write_reports,
)
from stealth.server import EvidenceStore, ObserverServer

EXPECTED = {"clean": "PASS", "exposed": "FAIL", "interrupted": "INCONCLUSIVE"}


def reply_operation() -> dict[str, Any]:
    """Locate the finalization call reached after committing the reply."""
    file = "core/ai_receiver.py"
    parsed = ast.parse((REPOSITORY / "src" / file).read_text(encoding="utf-8-sig"))
    receiver = next(
        node
        for node in parsed.body
        if isinstance(node, ast.ClassDef) and node.name == "AIReceiver"
    )
    handler = next(
        node
        for node in receiver.body
        if isinstance(node, ast.FunctionDef) and node.name == "_on_response_ready"
    )
    finalization = handler.body[-1]
    return {
        "kind": "source-line",
        "identity": "AIReceiver._on_response_ready",
        "source": file,
        "line": finalization.lineno,
    }


def physical_guide(directory: Path, browser: str) -> tuple[dict[str, int], Result]:
    """Index declared cases from the local runners without counting physical measurements."""
    guided, entries = guided_catalog()
    schedule = {
        f"{browser}-{condition}": randomized_schedule(74001 + index)
        for index, condition in enumerate(CONDITIONS)
    }
    manual = []
    for path in (directory / "browser").glob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if event["type"] == "manual-catalog":
                manual = event["data"]["cases"]
    specifications = physical_catalog(guided + statistical_scenarios(schedule))
    coverage = publish_catalog(directory, specifications, entries)
    if manual != read_json(ASSETS / "manual_site/catalog.json"):
        coverage.status = "FAIL"
        coverage.reason = "The running manual site's cases differ from the offline catalog. Compare the manual-catalog event with test/manual_site/catalog.json."
    return dict(Counter(item["runner"] for item in specifications)), coverage


@contextmanager
def reply_worker(staged: Path, directory: Path) -> Iterator[subprocess.Popen[str]]:
    """Keep Qt and the offline SDK loaded between independently traced actions."""
    with (directory / "fixture.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                str(ASSETS / "stealth/hosted_reply.py"),
                str(staged / "isolated"),
                str(directory),
            ],
            cwd=staged,
            env={**child_environment(staged), "QT_QPA_PLATFORM": "offscreen"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            encoding="utf-8",
        )
        try:
            deadline = time.monotonic() + 30
            while not (staged / "ready").exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise ValueError(
                        "The offline provider fixture did not start. See fixture.log."
                    )
                time.sleep(0.05)
            yield process
        finally:
            process.kill()
            process.communicate(timeout=10)


def render_reply(
    worker: subprocess.Popen[str], directory: Path, trial: dict[str, Any]
) -> str:
    """Bind the rendered widget state to the measured attempt and retain its receipt."""
    identity = trial["attempt"]
    trace = directory / f"trace-{identity}.json"
    assert worker.stdin is not None and worker.stdout is not None
    worker.stdin.write(
        json.dumps(
            {
                "attempt": identity,
                "trial": trial["id"],
                "operation": trial["scenario"]["operation"],
            }
        )
        + "\n"
    )
    worker.stdin.flush()
    data = json.loads(worker.stdout.readline())
    raw, receipt = (
        directory / f"fixture-{identity}.json",
        directory / f"receipt-{identity}.json",
    )
    if (
        data["attempt"] != identity
        or data["before"]
        or data["after"] != f"Synthetic reply QUE-AUDIT-{identity}"
        or not data["finalized"]
        or data["interaction"] != f"offline-{identity}"
        or data["provider_requests"] != ["Synthetic request"]
    ):
        raise ValueError("Staged chat evidence did not match the requested reply.")
    execution = read_json(trace)
    hits = {row[0] for row in execution["hits"]}
    if not {
        "core/ai_receiver.py",
        "core/ai_sender.py",
        "ui/chat/chat_area.py",
    } <= hits or not operation_established(
        execution, {**trial, "end_ms": data["observed_ms"]}
    ):
        raise ValueError("Missing application execution trace for the streamed reply.")
    atomic_json(raw, data)
    atomic_json(
        receipt,
        {
            "schema": 1,
            "attempt": identity,
            "trial": trial["id"],
            "configuration": trial["configuration"],
            "roles": ["completion", "operation_trace"],
            "observed_ms": data["observed_ms"],
            "method": "automated",
            "reviewer": "offscreen chat fixture",
            "before": "pending reply",
            "after": data["after"],
            "artifacts": [
                {"kind": "widget-state", "path": raw.name, "sha256": digest(raw)},
                {
                    "kind": "operation-trace",
                    "path": trace.name,
                    "sha256": digest(trace),
                },
            ],
        },
    )
    return f"receipt:{receipt.name}#{digest(receipt)}"


def evaluate(store: EvidenceStore, browser: str, isolated: bool) -> list[Result]:
    """Require a healthy observer, independent receipt and specific outcome for each control."""
    outcomes = store.results()
    atomic_json(
        store.directory / "trials.json", [asdict(result) for result in outcomes]
    )
    checks = []
    for condition, expected in EXPECTED.items():
        name = f"detector.{condition}"
        attempts = [
            trial
            for trial in store.state["attempts"].values()
            if trial["scenario"]["id"] == name
        ]
        matched = [result for result in outcomes if result.check.startswith(f"{name}|")]
        problems = []
        if len(attempts) != 1 or len(matched) != 1:
            problems.append("Expected exactly one recorded attempt.")
        else:
            trial, result = attempts[0], matched[0]
            path = store.directory / "browser" / f"{trial['session']}.jsonl"
            events = (
                [
                    json.loads(line)
                    for line in path.read_text(encoding="utf-8").splitlines()
                ]
                if path.is_file()
                else []
            )
            measured = [
                event for event in events if event.get("attempt") == trial["attempt"]
            ]
            types = {event["type"] for event in measured}
            capabilities = [
                event["data"] for event in events if event["type"] == "capabilities"
            ]
            if (
                not capabilities
                or capabilities[-1].get("crossOriginIsolated") is not isolated
            ):
                problems.append("Browser isolation capability does not match this job.")
            if (
                not {"observer-ready", "heartbeat"}
                <= {event["type"] for event in events}
                or any(
                    event["type"] in {"observer-error", "logger-error", "overflow"}
                    for event in events
                )
                or store.state["errors"]
            ):
                problems.append("The observer or evidence transport was unhealthy.")
            if result.status != expected:
                problems.append(
                    f"Expected {expected}, observed {result.status}. {result.reason}"
                )
            if condition == "interrupted":
                frame_ids, comparisons = frame_comparisons(trial, measured)
                if not frame_ids or [
                    row["data"]["frame_seq"] for row in comparisons
                ] != sorted(frame_ids):
                    problems.append(
                        "No complete decoded-frame evidence before the deliberate interruption."
                    )
                if (
                    not {
                        "interval-start",
                        "heartbeat",
                        "fixture-interrupt",
                        "fixture-action",
                    }
                    <= types
                    or "interval-end" in types
                ):
                    problems.append(
                        "Missing evidence of the deliberately interrupted interval."
                    )
                else:
                    try:
                        action = next(
                            event
                            for event in measured
                            if event["type"] == "fixture-action"
                        )
                        for role in ("completion", "operation_trace"):
                            validate_reference(
                                action["data"]["receipt"],
                                role,
                                {**trial, "end_ms": action["wall_ms"]},
                                events,
                                store.directory,
                            )
                    except (KeyError, OSError, ValueError):
                        problems.append(
                            "The interrupted control has no validated application receipt."
                        )
            else:
                integrity = assess_trial(
                    trial, measured, trial["scenario"]["proof"], store.directory, events
                )
                if integrity.status != "PASS":
                    problems.append(integrity.reason)
                if condition == "exposed" and (
                    result.kind != "direct exposure"
                    or f"QUE-AUDIT-{trial['attempt']}" not in result.reason
                    or "Calibrated capture contains changed/occluded pixels."
                    not in result.reason
                ):
                    problems.append(
                        "The detector did not identify both the input marker and the deliberate pixel change."
                    )
                if condition == "clean" and any(
                    event["type"]
                    in (
                        "keydown",
                        "keyup",
                        "keypress",
                        "beforeinput",
                        "input",
                        "compositionstart",
                        "compositionupdate",
                        "compositionend",
                    )
                    for event in measured
                ):
                    problems.append("Unexpected page input during the clean control.")
            if not any(
                event["type"] == "fixture-media"
                and event["data"].get("source") == "generated canvas"
                for event in events
            ):
                problems.append("Generated video source was not recorded.")
        checks.append(
            Result(
                f"{browser}.{condition}",
                "FAIL" if problems else "PASS",
                " ".join(problems)
                or f"Observed the expected {expected} trial verdict.",
                "detector regression",
                evidence=["trials.json"],
                executed=bool(attempts),
            )
        )
    return checks


def exercise(executable: Path, browser: str, server: ObserverServer) -> None:
    """Run the real observer in a disposable browser profile until the deliberate interruption."""
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(
            prefix="que-detector-", ignore_cleanup_errors=True
        ) as scratch:
            staged = Path(scratch)
            stage(REPOSITORY, staged, "source")
            profile = str(staged / "profile")
            Path(profile).mkdir()
            if browser == "firefox":
                # Headless Firefox reports page focus only in test mode once the page raises itself
                (Path(profile) / "user.js").write_text(
                    'user_pref("focusmanager.testmode", true);\n'
                    'user_pref("dom.disable_window_flip", false);\n',
                    encoding="utf-8",
                )
            flags = (
                ["-headless", "-no-remote", "-profile", profile]
                if browser == "firefox"
                else [
                    "--headless",
                    "--no-first-run",
                    "--disable-background-timer-throttling",
                    f"--user-data-dir={profile}",
                ]
            )
            with (
                reply_worker(staged, server.store.directory) as worker,
                (server.store.directory / "browser.log").open(
                    "w", encoding="utf-8"
                ) as log,
            ):
                server.fixture_action = partial(
                    render_reply, worker, server.store.directory
                )
                process = subprocess.Popen(
                    [
                        str(executable),
                        *flags,
                        f"{server.origin}/?browser={browser}#{server.token}",
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                )
                try:
                    deadline = time.monotonic() + 150
                    while time.monotonic() < deadline and process.poll() is None:
                        with server.store.lock:
                            interrupted = next(
                                (
                                    item
                                    for item in server.store.state["attempts"].values()
                                    if item["scenario"]["id"] == "detector.interrupted"
                                ),
                                None,
                            )
                            if interrupted:
                                path = (
                                    server.store.directory
                                    / "browser"
                                    / f"{interrupted['session']}.jsonl"
                                )
                                if (
                                    path.is_file()
                                    and '"type": "fixture-interrupt"'
                                    in path.read_text(encoding="utf-8")
                                ):
                                    break
                            if any(
                                '"type": "logger-error"'
                                in timeline.read_text(encoding="utf-8")
                                for timeline in (
                                    server.store.directory / "browser"
                                ).glob("*.jsonl")
                            ):
                                break
                        time.sleep(0.25)
                    if process.poll() is not None:
                        raise RuntimeError(
                            f"{browser} exited on its own with code {process.returncode} "
                            f"{150 - (deadline - time.monotonic()):.1f}s after launch"
                        )
                finally:
                    if process.poll() is None:
                        process.terminate()
                    process.wait(timeout=10)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def main() -> int:
    """Publish actual trial findings separately from the hosted detector verdict."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--browser", required=True, choices=("chrome", "edge", "firefox")
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cross-origin-isolated", action="store_true")
    args = parser.parse_args()
    browser, directory, isolated = (
        args.browser,
        args.output.resolve(),
        args.cross_origin_isolated,
    )
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "browser").mkdir()
    controls = [
        Scenario(
            f"detector.{name}",
            "Request the local fixture.",
            "Retain the server receipt.",
            "Observe page input and evidence transport.",
            "Evaluate the synthetic detector control.",
            proof=("frames", "baseline", "positive_control", "operation_trace"),
            family="hosted",
            operation=reply_operation(),
        )
        for name in EXPECTED
    ]
    trials = [
        cell
        for cell in matrix(controls, [browser], isolated)
        if cell["id"].endswith("|single-100|same-monitor|normal|none|True|1")
    ]
    store = EvidenceStore(directory, trials)
    metadata: dict[str, Any] = {
        "scope": "Synthetic page input, generated video from a canvas, and a staged offscreen chat widget streaming an offline provider response",
        "browser": browser,
        "runner": platform.platform(),
        "python": platform.python_version(),
        "runner_image": os.getenv("ImageVersion"),
        "cross_origin_isolated": isolated,
    }
    executable = browser_path(browser)
    problems: list[Result] = []
    if executable is None:
        problems.append(
            Result(
                "browser.installed", "FAIL", f"{browser} executable was unavailable."
            )
        )
    else:
        try:
            version = win32api.GetFileVersionInfo(str(executable), "\\")
            metadata["browser_version"] = ".".join(
                str(part)
                for key in ("FileVersionMS", "FileVersionLS")
                for part in (version[key] >> 16, version[key] & 65535)
            )
            exercise(
                executable,
                browser,
                ObserverServer(
                    store,
                    ASSETS,
                    {
                        "hosted_controls": True,
                        "scenarios": [asdict(item) for item in controls],
                    },
                    isolated,
                ),
            )
        except (
            OSError,
            RuntimeError,
            ValueError,
            pywintypes.error,
            subprocess.SubprocessError,
        ) as error:
            problems.append(Result("browser.execution", "FAIL", str(error)))
    results = problems + evaluate(EvidenceStore(directory, trials), browser, isolated)
    physical_cases, catalog = physical_guide(directory, browser)
    results.append(catalog)
    metadata["outstanding_physical_cases"] = sum(physical_cases.values())
    metadata["physical_cases_by_runner"] = physical_cases
    metadata["hosted_verdict"] = (
        "PASS" if all(result.status == "PASS" for result in results) else "FAIL"
    )
    return write_reports(directory, metadata, results)


if __name__ == "__main__":
    raise SystemExit(main())
