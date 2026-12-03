"""Orchestrate resumable capture sessions and derive results from retained media."""

from __future__ import annotations

import ctypes
import importlib
import json
import os
import secrets
import subprocess
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any

from stealth.isolation import digest
from stealth.results import Result, Status, atomic_json, write_reports

from capture.adapters import (
    FIXTURE_TITLE,
    LocalShareAdapter,
    MeetingAdapter,
    PickerUnavailable,
    create_adapter,
)
from capture.audio import audio_result, microphone_result
from capture.automation import native_steps, shell_inventory
from capture.backdrop import Backdrop
from capture.contracts import APPLICATIONS, SURFACES, Cell, Config, diagnostic_cases
from capture.detector import Detector
from capture.diagnostics import (
    focus_result,
    inventory_result,
    page_result,
    pointer_result,
)
from capture.media import frames, media_metadata, save_frame
from capture.process import FixtureProcess


class BrowserStage:
    """Keep a standalone fixture window behind Que on the selected real monitor."""

    def __init__(self, directory: Path, url: str, monitor: dict[str, Any]) -> None:
        from run_stealth import browser_path

        browser = browser_path("chrome") or browser_path("edge")
        if browser is None:
            raise RuntimeError("Install Chrome or Edge to display the shared backdrop.")
        left, top, right, bottom = monitor["Monitor"]
        # Park the cursor in the fixture header, outside the measured region and markers.
        self.cursor = (left + (right - left) * 3 // 4, top + (bottom - top) // 20)
        self.process = subprocess.Popen(
            [
                str(browser),
                f"--app={url}",
                "--kiosk",
                "--no-first-run",
                # Edge signs fresh profiles into the Windows account; synced extensions open tabs.
                "--disable-sync",
                "--autoplay-policy=no-user-gesture-required",
                f"--user-data-dir={directory / 'private' / 'backdrop'}",
                f"--window-position={left},{top}",
                f"--window-size={right - left},{bottom - top}",
            ],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def focus(self) -> None:
        """Bring the real shared fixture forward before the measured action interval."""
        desktop = importlib.import_module("pywinauto").Desktop(backend="uia")
        window = desktop.window(
            title="Que capture audit fixture", process=self.process.pid
        )
        window.wait("visible", timeout=20)
        # Re-activating a window that is already being shared can crash or freeze the share.
        if window.handle != importlib.import_module("win32gui").GetForegroundWindow():
            window.set_focus()
        ctypes.windll.user32.SetCursorPos(*self.cursor)

    def close(self) -> None:
        """Close only the browser instance started for this fixture."""
        if self.process.poll() is None:
            try:
                importlib.import_module("pywinauto").Desktop(backend="uia").window(
                    title="Que capture audit fixture", process=self.process.pid
                ).close()
                self.process.wait(timeout=5)
            finally:
                if self.process.poll() is None:
                    self.process.terminate()
                    self.process.wait(timeout=10)


def source_hashes(repository: Path) -> dict[str, str]:
    """Bind reports and resume to the harness implementation."""
    paths = [
        repository / "test" / "run_capture_audit.py",
        *sorted((repository / "test" / "capture").glob("*")),
    ]
    return {
        str(path.relative_to(repository)): digest(path)
        for path in paths
        if path.is_file()
    }


def preflight(config: Config, apps: list[str]) -> list[Result]:
    """Report prerequisites without joining a call or changing application settings."""
    from capture.media import executable

    results = []
    try:
        decoder = executable(config.ffmpeg)
        result = subprocess.run(
            [decoder, "-version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        results.append(
            Result(
                "decoder", "PASS", result.stdout.splitlines()[0], kind="prerequisite"
            )
        )
    except (OSError, ImportError, subprocess.SubprocessError) as error:
        results.append(
            Result("decoder", "INCONCLUSIVE", str(error), kind="prerequisite")
        )
    for app in apps:
        missing = create_adapter(app, config.apps.get(app, {})).probe()
        results.append(
            Result(
                f"setup.{app}",
                "INCONCLUSIVE" if missing else "PASS",
                " ".join(missing)
                if missing
                else "Static prerequisites configured; live authentication and source identity still require measurement.",
                kind="prerequisite",
            )
        )
    if config.target != "source":
        results.append(
            Result(
                "target",
                "UNSUPPORTED",
                "Source fixtures cannot certify a packaged executable. Use the existing packaged audit separately.",
                kind="prerequisite",
            )
        )
    return results


def run_cell(
    root: Path,
    cell: Cell,
    config: Config,
    environment: dict[str, Any],
    *,
    observe_page: bool = False,
) -> Path:
    """Acquire one complete source session with immutable evidence and cleanup reporting."""
    directory = root / "attempts" / f"{cell.id}-{uuid.uuid4().hex[:8]}"
    directory.mkdir(parents=True)
    nonce = secrets.randbits(32)
    record: dict[str, Any] = {
        "schema": 1,
        "cell": asdict(cell),
        "nonce": nonce,
        "duration": config.duration,
        "state": "started",
        "artifacts": {},
        "actions": {},
        "diagnostics": [],
    }
    atomic_json(directory / "attempt.json", record)
    adapter = create_adapter(cell.app, config.apps.get(cell.app, {}))
    ordinary_picker = isinstance(adapter, LocalShareAdapter) and bool(
        adapter.settings.get("ordinary_picker")
    )
    record["ordinary_picker"] = ordinary_picker
    missing = adapter.probe()
    if missing:
        record.update(state="incomplete", error=" ".join(missing))
        atomic_json(directory / "attempt.json", record)
        return directory
    backdrop = Backdrop(nonce, observe_page=observe_page)
    page_starts = {}
    fixture: FixtureProcess | None = None
    inspection_fixture: FixtureProcess | None = None
    stage: BrowserStage | None = None
    cleanup_errors = []
    try:
        backdrop.start()
        backdrop.phase(7)
        stage = BrowserStage(
            directory, backdrop.url, environment["monitors"][cell.monitor]
        )
        # Window sources are auto-selected by the fixture's title, so it must exist first.
        stage.focus()
        adapter.start(cell, directory, backdrop.url)
        settings = config.apps.get(cell.app, {})
        inspections = _inspections(adapter, settings, ordinary_picker)
        baseline_inventories = {
            name: _inspect(observe) for name, observe in inspections.items()
        }
        stage.focus()
        baseline = _action_state()
        observations = []
        adapter.pump(3)
        # Allow completed setup frames to enter the receiver before freezing calibration.
        for phase in (0, 1, 2, 3, 4, 5, 6):
            backdrop.phase(phase)
            adapter.pump(config.duration + 0.5)
        # Keep capture and its absent baseline live before the first Que process starts.
        startup_phase = 10 + SURFACES.index("startup")
        backdrop.phase(startup_phase)
        backdrop.wait_presented(cell.source)
        page_starts[str(startup_phase)] = time.monotonic_ns()
        fixture = FixtureProcess(root)
        observations.append(fixture.command("state"))
        for index, surface in enumerate(SURFACES, 10):
            if surface == "shutdown":
                continue
            # Pair each visible surface with its intentional-exposure control. Tab/window
            # paths use the in-source controls above because unrelated windows are isolated.
            fixture.command("capture", hidden=True)
            if surface != "startup":
                backdrop.phase(index)
                backdrop.wait_presented(cell.source)
                page_starts[str(index)] = time.monotonic_ns()
            response = fixture.command("surface", surface=surface, monitor=cell.monitor)
            record["actions"][str(index)] = response
            adapter.pump(config.duration + 0.5)
            observations.extend([response, fixture.command("state")])
            fixture.command("hide")
            adapter.pump(0.5)
            if cell.source == "monitor" and surface != "shutdown":
                fixture.command("surface", surface=surface, monitor=cell.monitor)
                adapter.pump(0.5)
                backdrop.phase(index + 100)
                backdrop.wait_presented(cell.source)
                fixture.command("capture", hidden=False)
                adapter.pump(config.duration + 0.5)
                fixture.command("capture", hidden=True)
            backdrop.phase(7)
            fixture.command("hide")
            # VP8 re-encodes only changed blocks, so a codec error left by an exposure control
            # lasts until the next keyframe (each second, see receiver.js); outlast one.
            adapter.pump(1.5)
        if observe_page:
            backdrop.phase(8)
            backdrop.wait_presented(cell.source)
            record["idle"] = fixture.command("state")
            observations.append(record["idle"])
            adapter.pump(config.duration + 0.5)
        operations: dict[str, bool] = {}
        record["operations"] = operations
        fixture.command("surface", surface="main", monitor=cell.monitor)
        for phase, name in ((70, "share-restart"), (71, "source-change")):
            backdrop.phase(phase)
            adapter.pump(0.3)
            operations[name] = adapter.operate(name)
            adapter.pump(config.duration + 0.5)
        if len(config.monitors) > 1:
            backdrop.phase(72)
            for monitor in config.monitors:
                fixture.command("surface", surface="main", monitor=monitor)
                adapter.pump(config.duration)
            fixture.command("surface", surface="main", monitor=cell.monitor)
            operations["monitor-transition"] = True
        audio_states = []
        for phase in (80, 81, 82):
            backdrop.phase(phase)
            if ordinary_picker and isinstance(adapter, LocalShareAdapter):
                adapter.microphone(phase)
            fixture.command("audio", enabled=phase == 81)
            adapter.pump(config.duration + 0.5)
            audio_states.append(fixture.command("state"))
        backdrop.phase(7)
        if ordinary_picker and isinstance(adapter, LocalShareAdapter):
            adapter.microphone(7)
        record["audio_states"] = audio_states
        shutdown_phase = 10 + SURFACES.index("shutdown")
        backdrop.phase(shutdown_phase)
        backdrop.wait_presented(cell.source)
        page_starts[str(shutdown_phase)] = time.monotonic_ns()
        record["actions"][str(shutdown_phase)] = fixture.command(
            "surface", surface="shutdown", monitor=cell.monitor
        )
        fixture.close()
        observations.append(_action_state())
        record["shutdown_exit"] = fixture.process.returncode
        adapter.pump(config.duration + 0.5)
        backdrop.phase(7)
        capture = adapter.finish()
        if capture.path.resolve().parent != directory.resolve():
            raise ValueError("Adapter returned media outside its evidence directory.")
        record.update(
            media=capture.path.name, origin=capture.origin, receiver=capture.metadata
        )
        capture.diagnostics.append(focus_result(baseline["foreground"], observations))
        if observe_page:
            capture.diagnostics.append(pointer_result(baseline["cursor"], observations))
        if ordinary_picker:
            capture.diagnostics.append(
                microphone_result(capture.metadata.get("microphone", {}), audio_states)
            )
        record["diagnostics"] = [asdict(item) for item in capture.diagnostics]
        # Shell/picker acquisition is outside the pixel interval because opening the
        # chooser itself changes the shared desktop. Every surface is compared.
        if inspections:
            inspection_fixture = FixtureProcess(root)
        for name, observe in inspections.items():
            assert inspection_fixture is not None
            inspection_fixture.command("hide")
            inventory_baseline = baseline_inventories[name]
            samples: dict[str, Any] = {"baseline": inventory_baseline, "surfaces": {}}
            verdicts = []
            for surface in SURFACES:
                if surface == "shutdown":
                    continue
                inspection_fixture.command(
                    "surface", surface=surface, monitor=cell.monitor
                )
                inventory = _inspect(observe)
                samples["surfaces"][surface] = inventory
                verdicts.append(
                    inventory_result(name, inventory_baseline, inventory, FIXTURE_TITLE)
                )
                inspection_fixture.command("hide")
            atomic_json(directory / f"{name}-comparison.json", samples)
            worst = next(
                (item for item in verdicts if item.status == "FAIL"),
                next((item for item in verdicts if item.status != "PASS"), verdicts[0]),
            )
            worst.evidence = [f"{name}-comparison.json"]
            capture.diagnostics = [
                item for item in capture.diagnostics if item.check != name
            ] + [worst]
            record["diagnostics"] = [asdict(item) for item in capture.diagnostics]
        record.update(
            state="complete",
            streams=media_metadata(capture.path, config.ffprobe),
            diagnostics=[asdict(item) for item in capture.diagnostics],
        )
    except Exception as error:  # noqa: BLE001  # Preserve completed evidence across vendor automation failures.
        # URLs and browser exceptions can contain meeting tokens; retain details privately.
        private = directory / "private"
        private.mkdir(exist_ok=True)
        (private / "error.txt").write_text(
            f"{type(error).__name__}: {error}", encoding="utf-8"
        )
        if (
            os.environ.get("GITHUB_ACTIONS") == "true"
            and (
                isinstance(adapter, LocalShareAdapter)
                or not isinstance(adapter, MeetingAdapter)
            )
        ):  # Hosted runs record only the local fixture, so the error holds no meeting tokens
            print(f"{directory.name}: {type(error).__name__}: {error}", flush=True)
            traceback.print_exc()
        record.update(
            state="incomplete",
            error=f"{type(error).__name__} during acquisition; see the private local error log.",
        )
        if isinstance(error, PickerUnavailable):
            record["picker_unavailable"] = True
    finally:
        if isinstance(adapter, MeetingAdapter):
            try:
                adapter.finish_local()
            except Exception as error:  # noqa: BLE001  # Report the local recorder gap and continue cleaning up.
                cleanup_errors.append(f"Local recorder: {type(error).__name__}")
        for resource in (adapter, fixture, inspection_fixture, stage, backdrop):
            if resource is not None:
                try:
                    resource.close()
                except Exception as error:  # noqa: BLE001  # Attempt every owned cleanup and report failures.
                    cleanup_errors.append(
                        f"{type(resource).__name__}: {type(error).__name__}"
                    )
        if isinstance(adapter, MeetingAdapter):
            receiver = record.setdefault("receiver", {})
            if (
                "media" not in record
                and (partial := directory / "receiver.webm").is_file()
                and partial.stat().st_size
            ):
                record.update(media=partial.name, origin="remote-participant")
                receiver.update(adapter.receiver_metadata)
                receiver.setdefault("source_verified", False)
            if adapter.local_capture is not None:
                receiver["local_recording"] = adapter.local_capture.path.name
        if fixture is not None:
            atomic_json(directory / "actions.json", fixture.log)
            record["fixture_pid"] = fixture.process.pid
        if inspection_fixture is not None:
            atomic_json(directory / "inspection-actions.json", inspection_fixture.log)
        if observe_page:
            atomic_json(
                directory / "page-observations.json",
                {"samples": backdrop.page_samples, "starts": page_starts},
            )
            record["observe_page"] = True
        record["cleanup_errors"] = cleanup_errors
        record["artifacts"] = {
            path.name: digest(path)
            for path in directory.iterdir()
            if path.is_file() and path.name != "attempt.json"
        }
        atomic_json(directory / "attempt.json", record)
    return directory


def _action_state() -> dict[str, Any]:
    """Read foreground ownership and cursor position from the native input desktop."""
    gui = importlib.import_module("win32gui")
    foreground = int(gui.GetForegroundWindow())
    # Windows briefly reports no foreground window during unrelated activation changes.
    deadline = time.monotonic() + 0.5
    while not foreground and time.monotonic() < deadline:
        time.sleep(0.02)
        foreground = int(gui.GetForegroundWindow())
    return {
        "ok": True,
        "foreground": foreground,
        "cursor": list(gui.GetCursorPos()),
    }


def _inspections(
    adapter: Any, settings: dict[str, Any], ordinary_picker: bool
) -> dict[str, Callable[[], list[dict[str, Any]]]]:
    """Select the normal local inspectors or the configured vendor recipes."""
    probes: dict[str, Callable[[], list[dict[str, Any]]]] = {
        name: partial(native_steps, recipe)
        for name, recipe in settings.get("inspect", {}).items()
        if name in {"picker", "shell"} and recipe
    }
    if ordinary_picker:
        probes.update(picker=partial(adapter.picker, "window"), shell=shell_inventory)
    return probes


def _inspect(observe: Callable[[], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Keep failed UIA acquisition separate from other completed observations."""
    try:
        return list(observe())
    except Exception as error:  # noqa: BLE001  # UIA and browser exceptions indicate incomplete inspection.
        return [{"error": type(error).__name__}]


def decode_recording(
    path: Path, config: Config, nonce: int
) -> tuple[Detector, list[str]]:
    """Keep decoded evidence even when later frames cannot be read."""
    detector = Detector(nonce)
    try:
        detector.feed_all(frames(path, config.ffmpeg))
    except Exception as error:  # noqa: BLE001  # Keep partial frames from any failed decoder.
        return detector, [f"Media decoding failed ({type(error).__name__})."]
    return detector, []


def assess(
    root: Path, directory: Path, config: Config, *, retain_frames: bool = True
) -> list[Result]:
    """Recompute capture verdicts from complete hash-bound media and fixture actions."""
    record = json.loads((directory / "attempt.json").read_text(encoding="utf-8"))
    cell = Cell(**record["cell"])
    relative = directory.relative_to(root).as_posix()
    reasons = []
    verified = set()
    for name, expected in record.get("artifacts", {}).items():
        path = directory / name
        if (
            path.resolve().parent != directory.resolve()
            or not path.is_file()
            or digest(path) != expected
        ):
            reasons.append(f"Missing, altered, or invalid evidence artifact: {name}.")
        else:
            verified.add(name)
    media = record.get("media", "")
    if media not in verified or "actions.json" not in verified:
        reasons.append("Missing verified primary media or action evidence.")
    if record.get("state") != "complete":
        reasons.append(record.get("error", "Acquisition was interrupted."))
    if record.get("cleanup_errors"):
        reasons.append("Cleanup did not complete.")
    nonce, duration = int(record["nonce"]), float(record["duration"])
    phases = range(10, 10 + len(SURFACES))
    detector = Detector(nonce)
    raw_actions = []
    if "actions.json" in verified:
        try:
            raw_actions = json.loads(
                (directory / "actions.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            reasons.append("Unreadable fixture action trace.")
    if media in verified:
        detector, decode_gaps = decode_recording(directory / media, config, nonce)
        reasons.extend(decode_gaps)
    receiver = record.get("receiver", {})
    calibrated_source = media in verified and not detector.health(
        (), duration, calibration_only=True
    )
    observer = (
        "receiver recording"
        if record.get("origin") == "remote-participant"
        else "local recording"
    )
    if receiver.get("source_verified") is False:
        reasons.append(
            "The browser did not confirm the requested display-surface type."
        )
    # Delivery gaps are judged per measured phase from decoded timestamps (Detector.health);
    # the receiver's whole-recording maxGap includes the share's startup.
    if (
        receiver.get("errors")
        or receiver.get("ended")
        or receiver.get("muted")
        or receiver.get("skipped")
    ):
        reasons.append(
            "Receiver reported lost, muted, or interrupted frame observations."
        )
    if receiver.get("canvas"):
        reasons.append(
            "Canvas receiver sampling cannot verify every delivered video frame."
        )
    results = []
    matched_phases = set()
    for phase, surface in zip(phases, SURFACES, strict=True):
        gaps = [*reasons, *detector.health([phase], duration)]
        action = record.get("actions", {}).get(str(phase), {})
        matched = any(
            item.get("request", {}).get("surface") == surface
            and item.get("response") == action
            for item in raw_actions
        )
        if not matched:
            gaps.append("Action receipt does not match the original fixture trace.")
        else:
            matched_phases.add(phase)
        if not action.get("ok") or (
            surface != "shutdown" and not action.get("visible")
        ):
            gaps.append("Missing completed visible fixture action.")
        if action.get("errors"):
            gaps.append("Native window policy reported an error.")
        if surface == "shutdown" and record.get("shutdown_exit") != 0:
            gaps.append(
                "The fixture process did not exit cleanly during the recorded interval."
            )
        if cell.source == "monitor" and surface != "shutdown":
            control = detector.observations.get(phase + 100)
            if control is None or not control.changed or len(control.ticks) < 5:
                gaps.append(
                    "The same surface was not detected with capture protection disabled."
                )
        observed = detector.observations.get(phase)
        # A later gap does not erase a changed frame decoded from a verified source.
        exposed = (
            calibrated_source
            and receiver.get("source_verified") is not False
            and matched
            and observed is not None
            and bool(observed.changed)
        )
        status: Status = "FAIL" if exposed else "INCONCLUSIVE" if gaps else "PASS"
        reason = (
            "Changed or obscured pixels appeared while Que was protected. "
            + " ".join(dict.fromkeys(gaps))
            if exposed
            else " ".join(dict.fromkeys(gaps))
            if gaps
            else "No exposure detected in calibrated received frames for this configuration."
        )
        evidence = [f"{relative}/attempt.json"]
        if retain_frames and phase in detector.examples:
            name = f"phase-{phase}.png"
            save_frame(directory / name, detector.examples[phase])
            evidence.append(f"{relative}/{name}")
        results.append(
            Result(
                f"{cell.id}.{surface}",
                status,
                reason,
                kind=observer,
                configuration=asdict(cell),
                evidence=evidence,
                gaps=list(dict.fromkeys(gaps)),
            )
        )
    atomic_json(directory / "analysis.json", detector.summary())
    by_name = {item["check"]: item for item in record.get("diagnostics", [])}
    if media in verified:
        try:
            audio = audio_result(
                directory / record["media"],
                detector,
                record.get("audio_states", []),
                config.ffmpeg,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            audio = Result(
                "audio",
                "INCONCLUSIVE",
                f"Audio decoding failed ({type(error).__name__}).",
            )
        if record.get("ordinary_picker") and receiver.get("audio_tracks") == 0:
            audio = Result(
                "audio",
                "UNSUPPORTED",
                "The browser returned no audio track for the selected display source.",
                executed=False,
            )
        audio.kind = observer
        if reasons:
            audio.gaps.extend(reasons)
            if audio.status == "PASS":
                audio.status = "INCONCLUSIVE"
        by_name["audio"] = asdict(audio)
    for phase, name in (
        (70, "share-restart"),
        (71, "source-change"),
        (72, "monitor-transition"),
    ):
        if record.get("operations", {}).get(name):
            gaps = [*reasons, *detector.health([phase], duration)]
            observation = detector.observations.get(phase)
            changed = (
                calibrated_source
                and receiver.get("source_verified") is not False
                and observation is not None
                and observation.changed > 0
            )
            by_name[name] = asdict(
                recording_result(
                    name,
                    observer,
                    changed,
                    gaps,
                    ["attempt.json", "analysis.json"],
                )
            )
    local = receiver.get("local_recording")
    if local and local in verified:
        local_detector, gaps = decode_recording(directory / local, config, nonce)
        gaps.extend(local_detector.health(phases, duration))
        if matched_phases != set(phases):
            gaps.append("Incomplete fixture action trace.")
        calibrated = not local_detector.health((), duration, calibration_only=True)
        changed = calibrated and any(
            phase in local_detector.observations
            and local_detector.observations[phase].changed
            for phase in matched_phases
        )
        atomic_json(directory / "local-analysis.json", local_detector.summary())
        by_name["local-recording"] = asdict(
            recording_result(
                "local-recording",
                "native recording",
                changed,
                gaps,
                [local, "local-analysis.json"],
            )
        )
    diagnostics = diagnostic_cases(
        cell, len(config.monitors) > 1, record.get("ordinary_picker", False)
    )
    if record.get("ordinary_picker"):
        diagnostics = (*diagnostics, "microphone")
    if record.get("observe_page"):
        diagnostics = (*diagnostics, "pointer-state", "idle-hidden")
        idle = record.get("idle", {})
        acknowledged = (
            idle.get("ok")
            and idle.get("visible") == 0
            and any(
                item.get("request", {}).get("command") == "state"
                and item.get("response") == idle
                for item in raw_actions
            )
        )
        gaps = [*reasons, *detector.health([8], duration)]
        if not acknowledged:
            gaps.append("Missing acknowledgement that the running fixture was hidden.")
        sample = detector.observations.get(8)
        by_name["idle-hidden"] = asdict(
            recording_result(
                "idle-hidden",
                observer,
                bool(
                    acknowledged
                    and calibrated_source
                    and receiver.get("source_verified") is not False
                    and sample
                    and sample.changed
                ),
                gaps,
                ["attempt.json", "analysis.json"],
            )
        )
    if local and "local-recording" not in diagnostics:
        diagnostics = (*diagnostics, "local-recording")
    for name in diagnostics:
        if name in by_name:
            item = by_name[name]
            item["evidence"] = [
                f"{relative}/{value}" for value in item.get("evidence", [])
            ]
            item["check"] = f"{cell.id}.{name}"
            if name in {"picker", "shell", "focus"}:
                item["kind"] = (
                    "browser UI diagnostic"
                    if name == "picker" and APPLICATIONS[cell.app][0] == "browser"
                    else "native diagnostic"
                )
            item.setdefault("configuration", asdict(cell))
            results.append(Result(**item))
        else:
            results.append(
                Result(
                    f"{cell.id}.{name}",
                    "INCONCLUSIVE",
                    f"No complete {name} observation was acquired for this application.",
                    kind="capture",
                    configuration=asdict(cell),
                )
            )
    if record.get("observe_page"):
        name = "page-observations.json"
        result = Result(
            "page-state",
            "INCONCLUSIVE",
            "Missing verified browser page observations.",
            "browser",
            executed=False,
        )
        if name in verified:
            page = json.loads((directory / name).read_text(encoding="utf-8"))
            result = page_result(
                page["samples"],
                {
                    phase: start
                    for phase, start in page["starts"].items()
                    if int(phase) in matched_phases
                },
            )
            if result.status == "PASS" and (
                reasons or len(matched_phases) != len(phases)
            ):
                result.status = "INCONCLUSIVE"
                result.reason = (
                    "Browser state was sampled for only a partial acquisition."
                )
            result.evidence = [f"{relative}/{name}"]
        result.check = f"{cell.id}.{result.check}"
        result.configuration = asdict(cell)
        results.append(result)
    return results


def recording_result(
    name: str, observer: str, changed: bool, gaps: list[str], evidence: list[str]
) -> Result:
    """Keep calibrated changes and coverage gaps in the same recording result."""
    status: Status = "FAIL" if changed else "INCONCLUSIVE" if gaps else "PASS"
    gaps = list(dict.fromkeys(gaps))
    summary = (
        "Calibrated recording contains changed or obscured pixels." if changed else ""
    )
    reason = (
        " ".join(filter(None, (summary, *gaps)))
        or "Calibrated recording contained no observed exposure."
    )
    return Result(name, status, reason, kind=observer, evidence=evidence, gaps=gaps)


def report(root: Path, config: Config) -> int:
    """Keep prior failures while letting a completed retry resolve an incomplete attempt."""
    metadata = json.loads((root / "metadata.json").read_text(encoding="utf-8"))
    manifest = [
        Cell(**item)
        for item in json.loads((root / "matrix.json").read_text(encoding="utf-8"))
    ]
    config.monitors = config.monitors or tuple(
        sorted({cell.monitor for cell in manifest})
    )
    if metadata["configuration"] != config.fingerprint():
        raise ValueError("Report configuration differs from the acquired run.")
    latest: dict[str, list[Result]] = {}
    findings = root / "findings.json"
    failures = (
        {
            item["check"]: Result(**item)
            for item in json.loads(findings.read_text(encoding="utf-8"))
        }
        if findings.exists()
        else {}
    )
    for directory in sorted(
        (root / "attempts").glob("*"), key=lambda path: path.stat().st_mtime_ns
    ):
        if not (directory / "attempt.json").is_file():
            continue
        observed = assess(root, directory, config)
        for result in observed:
            if result.status == "FAIL":
                failures[result.check] = result
        cell = Cell(
            **json.loads((directory / "attempt.json").read_text(encoding="utf-8"))[
                "cell"
            ]
        )
        latest[cell.id] = observed
    results = []
    for cell in manifest:
        results.extend(
            latest.get(
                cell.id,
                [
                    Result(
                        f"{cell.id}.{name}",
                        "INCONCLUSIVE",
                        "This required capture configuration has not run.",
                        kind="capture",
                        configuration=asdict(cell),
                        executed=False,
                    )
                    for name in (
                        *SURFACES,
                        *diagnostic_cases(cell, len(config.monitors) > 1),
                    )
                ],
            )
        )
    by_check = {result.check: result for result in results}
    by_check.update(failures)
    atomic_json(findings, [asdict(result) for result in failures.values()])
    results = list(by_check.values())
    if config.repeats < 3:
        results.append(
            Result(
                "repetitions",
                "INCONCLUSIVE",
                "Development subset: the required three repetitions were not selected.",
                kind="coverage",
            )
        )
    return write_reports(root, metadata, results)
