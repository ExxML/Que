"""Evaluate detector controls and staged application actions in an installed browser."""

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
    verified_timeline,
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

EXPECTED = {
    "clean": "PASS",
    "cancel": "PASS",
    "provider-error": "PASS",
    "attachment": "PASS",
    "settings": "PASS",
    "history": "PASS",
    "provider-switch": "PASS",
    "recording": "PASS",
    "playback": "PASS",
    "lifecycle": "PASS",
    "exposed": "FAIL",
    "interrupted": "INCONCLUSIVE",
}
APP_ACTIONS = frozenset(EXPECTED) - {"clean", "exposed", "interrupted"}
PERMISSION_CONTEXTS = (
    "top",
    "same-origin",
    "delegated-cross-origin",
    "non-delegated-cross-origin",
    "top-reacquire",
    "top-camera-and-microphone",
)


def action_operation(action: str) -> dict[str, Any]:
    """Locate the production method that completes the registered fixture action."""
    file, owner, method = {
        "reply": ("core/ai_receiver.py", "AIReceiver", "_on_response_ready"),
        "cancel": ("core/ai_receiver.py", "AIReceiver", "cancel"),
        "provider-error": ("core/ai_receiver.py", "AIReceiver", "_on_response_error"),
        "attachment": (
            "ui/window/screenshot_tray.py",
            "ScreenshotTray",
            "_on_thumbnail_removed",
        ),
        "settings": ("core/settings.py", "SettingsStore", "save"),
        "history": ("core/chat_history.py", "ChatHistory", "save"),
        "provider-switch": ("core/ai_sender.py", "AISender", "configure"),
        "recording": ("core/transcriber.py", "Transcriber", "stop"),
        "playback": ("core/speaker.py", "Speaker", "stop"),
        "lifecycle": ("ui/window/main_window.py", "MainWindow", "finish_quit"),
    }[action]
    parsed = ast.parse((REPOSITORY / "src" / file).read_text(encoding="utf-8-sig"))
    receiver = next(
        node
        for node in parsed.body
        if isinstance(node, ast.ClassDef) and node.name == owner
    )
    handler = next(
        node
        for node in receiver.body
        if isinstance(node, ast.FunctionDef) and node.name == method
    )
    finalization = handler.body[-1]
    return {
        "kind": "source-line",
        "identity": f"{owner}.{method}",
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


def render_action(
    worker: subprocess.Popen[str], directory: Path, trial: dict[str, Any]
) -> str:
    """Bind the staged action state and code trace to the measured attempt."""
    identity = trial["attempt"]
    condition = trial["scenario"]["id"].split(".", 1)[1]
    action = condition if condition in APP_ACTIONS else "reply"
    trace = directory / f"trace-{identity}.json"
    assert worker.stdin is not None and worker.stdout is not None
    worker.stdin.write(
        json.dumps(
            {
                "attempt": identity,
                "trial": trial["id"],
                "operation": trial["scenario"]["operation"],
                "action": action,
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
        or data["action"] != action
        or data["before"]
        or not data["after"]
        or not data["finalized"]
    ):
        raise ValueError(
            f"Staged evidence did not match the requested {action} action."
        )
    execution = read_json(trace)
    hits = {row[0] for row in execution["hits"]}
    required_sources = {trial["scenario"]["operation"]["source"]}
    if action == "attachment":
        required_sources.add("core/screenshot_manager.py")
    elif action in {"reply", "cancel", "provider-error"}:
        required_sources.update(
            {
                "core/ai_receiver.py",
                "core/ai_sender.py",
                "ui/chat/chat_area.py",
            }
        )
    if not required_sources <= hits or not operation_established(
        execution, {**trial, "end_ms": data["observed_ms"]}
    ):
        raise ValueError(f"Missing application execution trace for {action}.")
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
            "reviewer": "offscreen Que fixture",
            "before": f"before {action}",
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
    timelines: dict[str, list[dict[str, Any]]] = {}
    for session in store.state["sessions"]:
        try:
            timelines[session] = verified_timeline(
                store.directory, session, store.state["sessions"][session]
            )
        except (OSError, ValueError, KeyError, TypeError):
            continue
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
            events = timelines.get(trial["session"], [])
            if not events:
                problems.append("The browser timeline is missing or corrupt.")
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
                if expected == "PASS" and any(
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
                    problems.append("Unexpected page input during the staged action.")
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
    checks.extend(evaluate_permissions(timelines, browser, isolated))
    return checks


def evaluate_permissions(
    timelines: dict[str, list[dict[str, Any]]], browser: str, isolated: bool
) -> list[Result]:
    """Require real permission API outcomes and positive media fixture samples."""
    results = []
    for context in PERMISSION_CONTEXTS:
        events = [
            event["data"]
            for timeline in timelines.values()
            for event in timeline
            if event["type"] == "permission-control"
            and event["data"].get("context") == context
        ]
        sample = events[0] if len(events) == 1 else {}
        tracks = sample.get("tracks", [])
        video = sample.get("video", {})
        allowed = context != "non-delegated-cross-origin"
        camera = context == "top-camera-and-microphone"
        origin = sample.get("origin", "")
        expected_origin = (
            "http://localhost:"
            if context.endswith("cross-origin")
            else "http://127.0.0.1:"
        )
        healthy = (
            origin.startswith(expected_origin)
            and sample.get("isolated") is isolated
            and (
                sample.get("outcome") == "returned"
                and len(tracks) == (2 if camera else 1)
                and {track["kind"] for track in tracks}
                == ({"video", "audio"} if camera else {"audio"})
                and all(track.get("id") and track.get("live") for track in tracks)
                and (
                    not camera
                    or (
                        video.get("width", 0) > 0
                        and video.get("height", 0) > 0
                        and video.get("painted") is True
                    )
                )
                and sample.get("stopped") is True
                if allowed
                else sample.get("outcome") == "denied"
            )
        )
        results.append(
            Result(
                f"{browser}.permission-control.{context}",
                "PASS" if healthy else "FAIL",
                "Synthetic browser-device permission control returned the expected result."
                if healthy
                else f"Missing or unexpected API observation: {sample}",
                "browser permission control",
                executed=bool(events),
            )
        )
    return results


def exercise(executable: Path, browser: str, server: ObserverServer) -> None:
    """Run staged action trials and detector controls in separate disposable profiles."""
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(
            prefix="que-detector-", ignore_cleanup_errors=True
        ) as scratch:
            staged = Path(scratch)
            stage(REPOSITORY, staged, "source")
            with reply_worker(staged, server.store.directory) as worker:
                server.fixture_action = partial(
                    render_action, worker, server.store.directory
                )
                failures = []
                for group, marker in (
                    ("actions", "fixture-complete"),
                    ("controls", "fixture-interrupt"),
                ):
                    server.manifest["hosted_controls"] = [
                        condition
                        for condition in EXPECTED
                        if (condition in APP_ACTIONS) == (group == "actions")
                    ]
                    try:
                        run_browser_group(
                            executable,
                            browser,
                            staged / f"profile-{group}",
                            server,
                            marker,
                        )
                    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                        failures.append(f"{group}: {error}")
                if failures:
                    raise RuntimeError(" ".join(failures))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def run_browser_group(
    executable: Path, browser: str, profile: Path, server: ObserverServer, marker: str
) -> None:
    """Observe the current profile until its durable completion or interruption marker."""
    profile.mkdir()
    permission_controls = marker == "fixture-interrupt"
    if browser == "firefox":
        # Headless Firefox reports page focus in test mode once the page raises itself.
        (profile / "user.js").write_text(
            'user_pref("focusmanager.testmode", true);\n'
            'user_pref("dom.disable_window_flip", false);\n'
            + (
                'user_pref("media.navigator.streams.fake", true);\n'
                'user_pref("media.navigator.permission.disabled", true);\n'
                if permission_controls
                else ""
            ),
            encoding="utf-8",
        )
    flags = (
        # Firefox's Windows launcher process can relaunch the browser and exit at once.
        ["-headless", "-no-remote", "-wait-for-browser", "-profile", str(profile)]
        if browser == "firefox"
        else [
            "--headless",
            "--no-first-run",
            # Edge signs fresh profiles into the Windows account; synced extensions open tabs.
            "--disable-sync",
            "--disable-background-timer-throttling",
            *(
                ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
                if permission_controls
                else []
            ),
            f"--user-data-dir={profile}",
        ]
    )
    paths = server.store.directory / "browser"
    existing = set(paths.glob("*.jsonl"))
    with (server.store.directory / "browser.log").open("a", encoding="utf-8") as log:
        log.write(f"\nProfile: {profile.name}\n")
        log.flush()
        process = subprocess.Popen(
            [
                str(executable),
                *flags,
                f"{server.origin}/?browser={browser}#{server.token}",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            # Firefox can restart itself at startup without -headless; the environment survives the restart.
            env={**os.environ, "MOZ_HEADLESS": "1"} if browser == "firefox" else None,
        )
        try:
            started = time.monotonic()
            # A clean Firefox exit can be that restart, which keeps the URL and still reaches the marker.
            while time.monotonic() - started < 125 and process.poll() in (
                None,
                *((0,) if browser == "firefox" else ()),
            ):
                with server.store.lock:
                    for path in set(paths.glob("*.jsonl")) - existing:
                        timeline = path.read_text(encoding="utf-8")
                        if '"type": "logger-error"' in timeline:
                            raise RuntimeError(
                                "The browser observer stopped with a logged error."
                            )
                        if f'"type": "{marker}"' in timeline:
                            return
                time.sleep(0.25)
            raise RuntimeError(
                f"{browser} did not reach {marker} after {time.monotonic() - started:.1f}s (process exit code {process.poll()})."
            )
        finally:
            if process.poll() is None:
                # End the browser's child processes too, so none outlives its profile.
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            process.wait(timeout=10)
            if browser == "firefox":
                # The restarted browser is not in the launcher's process tree; find it by its profile.
                subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        (
                            "Get-CimInstance Win32_Process -Filter \"Name='firefox.exe'\" | "
                            "Where-Object { $_.CommandLine -and $_.CommandLine.Contains($env:QUE_PROFILE) } | "
                            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
                        ),
                    ],
                    env={**os.environ, "QUE_PROFILE": str(profile)},
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )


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
            f"Request the local fixture for {name}.",
            "Retain the server receipt.",
            "Observe page input and evidence transport.",
            "Evaluate the synthetic detector control.",
            proof=("frames", "baseline", "positive_control", "operation_trace"),
            family="hosted",
            operation=action_operation(name if name in APP_ACTIONS else "reply"),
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
        "scope": "Headless browser with generated video and synthetic input controls. Staged Que runs offscreen with synthetic provider and capture inputs.",
        "mode": "hosted-browser",
        "browser": browser,
        "runner": platform.platform(),
        "python": platform.python_version(),
        "runner_image": os.getenv("ImageVersion"),
        "cross_origin_isolated": isolated,
        "staged_actions": {
            condition: action_operation(
                condition if condition in APP_ACTIONS else "reply"
            )
            for condition, expected in EXPECTED.items()
            if expected == "PASS"
        },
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
                        "hosted_controls": list(EXPECTED),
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
