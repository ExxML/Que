"""Run calibrated browser capture on an interactive Windows desktop."""

import ctypes
import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from capture.contracts import SURFACES, Config, diagnostic_cases, matrix
from capture.runner import assess, preflight, run_cell

from stealth.isolation import digest, source_files, stage
from stealth.results import Result, atomic_json, read_json, write_reports

CAPTURE_BROWSERS = {"chrome": "chrome-local", "edge": "edge-local"}
SHARE_RETRIES = (
    2  # Extra acquisitions when a share is lost before Que's fixture starts.
)
DEFERRED = {
    "input": "Physical keyboard, touchpad, IME and elevated input require a guided run.",
    "picker": "Consent denial, source changes and graphical picker thumbnails require guided checks.",
    "media": "Camera and identifiable speech or other content require guided calibration and review.",
    "providers": "Live providers and their account and network conditions require a guided run.",
    "other": "See the guided matrix for browser variants, permission combinations, resources and display setups outside this run.",
}


def fingerprint(
    repository: Path, browsers: list[str], *, hosted: bool = False
) -> dict[str, Any]:
    """Identify the current code, browser versions and locally testable desktop."""
    import win32api  # type: ignore[import-untyped]
    from run_stealth import browser_path

    from stealth.native import audio_environment, environment

    display = environment()
    versions: dict[str, list[int] | None] = {}
    for name in browsers:
        executable = browser_path(name)
        if executable is not None:
            resource = win32api.GetFileVersionInfo(str(executable), "\\")
            versions[name] = [resource["FileVersionMS"], resource["FileVersionLS"]]
        else:
            versions[name] = None
    harness = repository / "test"
    inputs = [
        repository / "requirements.txt",
        *harness.glob("requirements*.txt"),
        *harness.glob("run_*.py"),
        *harness.glob("*.html"),
        *(
            file
            for name in ("capture", "stealth", "manual_site")
            for file in (harness / name).glob("*")
        ),
    ]
    sound = {}
    if not hosted:
        try:
            sound = audio_environment()
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            sound = {"unavailable": type(error).__name__}
    return {
        "source": {
            file.relative_to(repository).as_posix(): digest(file)
            for file in source_files(repository / "src")
        },
        "harness": {
            file.relative_to(repository).as_posix(): digest(file)
            for file in sorted(inputs)
            if file.is_file()
        },
        "browsers": versions,
        "windows": display["windows"],
        "monitors": display["monitors"],
        "keyboard_layout": display["keyboard_layout"],
        "audio": sound,
    }


def unlocked_desktop() -> bool:
    """Check that the ordinary input desktop is available for headed capture."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    desktop = user32.OpenInputDesktop(0, False, 0x0001)
    if not desktop:
        return False
    try:
        name = ctypes.create_unicode_buffer(256)
        size = wintypes.DWORD()
        return (
            bool(
                user32.GetUserObjectInformationW(
                    desktop, 2, name, ctypes.sizeof(name), ctypes.byref(size)
                )
            )
            and name.value.casefold() == "default"
        )
    finally:
        user32.CloseDesktop(desktop)


def run(
    repository: Path,
    browser: str,
    output: Path | None,
    hosted: bool,
    source: str = "all",
) -> int:
    """Run local recorder cases and retain a distinct report for every invocation."""
    root = repository / ".stealth-runs"
    directory = (
        output or root / f"desktop-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
    ).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    record: dict[str, Any] = {
        "started_ms": time.time_ns() // 1_000_000,
        "finished_ms": None,
    }
    if not hosted:
        atomic_json(directory / "desktop-attempt.json", record)
    results: list[Result] = []
    browsers = list(CAPTURE_BROWSERS) if browser == "all" else [browser]
    metadata: dict[str, Any] = {
        "mode": "hosted-desktop" if hosted else "desktop",
        "scope": "Calibrated browser recording of staged source widgets.",
        "picker": "automatic hosted source selection"
        if hosted
        else "ordinary Chromium consent picker",
        "browsers": browsers,
        "sources": source,
    }
    error_code = None
    try:
        identity = fingerprint(repository, browsers, hosted=hosted)
        if not hosted:
            record["fingerprint"] = identity
            atomic_json(directory / "desktop-attempt.json", record)
        metadata["fingerprint"] = identity
        results.extend(
            _capture(repository, directory, identity, browsers, hosted, source)
        )
    except KeyboardInterrupt:
        results.append(
            Result(
                "desktop.interrupted",
                "INCONCLUSIVE",
                "The desktop attempt was interrupted.",
            )
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        results.append(
            Result("desktop.setup", "INCONCLUSIVE", f"{type(error).__name__}: {error}")
        )
        error_code = 3
    if not hosted:
        results.extend(
            Result(
                f"guided.{name}",
                "INCONCLUSIVE",
                reason,
                "coverage",
                required=False,
                executed=False,
            )
            for name, reason in DEFERRED.items()
        )
    unavailable = (
        hosted and bool(results) and all(not result.required for result in results)
    )
    if unavailable:
        results.append(
            Result(
                "desktop.coverage",
                "INCONCLUSIVE",
                "The hosted image could not acquire real desktop coverage.",
                "coverage",
                executed=False,
            )
        )
    code = write_reports(directory, metadata, results)
    if not hosted:
        atomic_json(
            directory / "desktop-attempt.json",
            {
                **record,
                "finished_ms": time.time_ns() // 1_000_000,
                "report_sha256": digest(directory / "report.json"),
            },
        )
    print(f"Desktop audit report: {directory / 'report.html'}")
    if hosted and (summary := os.environ.get("GITHUB_STEP_SUMMARY")):
        with Path(summary).open("a", encoding="utf-8") as handle:
            shares = "" if source == "all" else f" {source}"
            handle.write(f"\n### {browser}{shares} headed capture\n\n")
            if code == 0:
                handle.write(
                    "Calibrated staged desktop capture passed on the hosted image.\n"
                )
            else:
                handle.write(
                    "See the headed capture report for findings and unavailable capabilities.\n"
                )
    if unavailable and code == 2:
        return 0
    return error_code or code


def history(root: Path, fingerprint_value: dict[str, Any]) -> dict[str, Any]:
    """Summarize immutable local attempts and verify a pass before reporting it."""
    reports = []
    for marker in root.glob("desktop-*/desktop-attempt.json"):
        try:
            attempt = read_json(marker)
            if type(attempt["started_ms"]) is not int:
                continue
        except (OSError, ValueError, TypeError, KeyError):
            continue
        reports.append((attempt["started_ms"], marker.parent, attempt))
    latest: dict[str, Any] | None = None
    last_pass: dict[str, Any] | None = None
    case_pass: dict[str, Any] = {}
    for _, directory, attempt in sorted(reports):
        path = directory / "report.json"
        row = {
            "time_ms": attempt.get("finished_ms") or attempt["started_ms"],
            "stale": not _matching_scope(attempt.get("fingerprint"), fingerprint_value),
            "status": "INCOMPLETE",
            "report": str(path),
            "report_html": str(directory / "report.html"),
        }
        recorded = attempt.get("fingerprint")
        if isinstance(recorded, dict):
            keys = ("windows", "monitors", "keyboard_layout", "audio")
            row["matches_checkout"] = all(
                recorded.get(key) == fingerprint_value.get(key)
                for key in ("source", "harness")
            )
            row["matches_browsers"] = all(
                fingerprint_value.get("browsers", {}).get(name) == version
                for name, version in recorded.get("browsers", {}).items()
            )
            row["matches_devices"] = all(
                json.dumps(recorded.get(key), sort_keys=True)
                == json.dumps(fingerprint_value.get(key), sort_keys=True)
                for key in keys
            )
        try:
            if not attempt.get("finished_ms") or digest(path) != attempt.get(
                "report_sha256"
            ):
                latest = row
                continue
            report = read_json(path)
            row["status"] = report["summary"]
            latest = row
            if row["status"] == "PASS":
                last_pass = row
            for result in report["results"]:
                if result["status"] == "PASS" and result["executed"]:
                    case_pass[result["check"]] = {**row, "status": "PASS"}
        except (OSError, ValueError, KeyError, TypeError):
            latest = {**row, "status": "INCOMPLETE"}
    return {"latest": latest, "last_pass": last_pass, "case_last_pass": case_pass}


def status(repository: Path) -> int:
    """Print latest and last-passing local results with UTC timestamps."""
    values = history(
        repository / ".stealth-runs",
        fingerprint(repository, [*CAPTURE_BROWSERS, "firefox"]),
    )
    for row in [
        values["latest"],
        values["last_pass"],
        *values["case_last_pass"].values(),
    ]:
        if row and "time_utc" not in row:
            row["time_utc"] = datetime.fromtimestamp(
                row["time_ms"] / 1000, UTC
            ).isoformat()
    print(json.dumps(values, indent=2))
    return 0


def _capture(
    repository: Path,
    directory: Path,
    identity: dict[str, Any],
    browsers: list[str],
    hosted: bool,
    source: str = "all",
) -> Iterator[Result]:
    """Reuse the capture runner and distinguish unavailable desktop capabilities."""
    if not unlocked_desktop() or not identity["monitors"]:
        yield Result(
            "desktop.session",
            "UNSUPPORTED",
            "An unlocked interactive Windows desktop is required.",
            "coverage",
            required=not hosted,
            executed=False,
        )
        return
    apps = []
    for browser in browsers:
        if (
            browser in CAPTURE_BROWSERS
            and identity["browsers"].get(browser) is not None
        ):
            apps.append(CAPTURE_BROWSERS[browser])
        else:
            yield Result(
                f"desktop.{browser}",
                "UNSUPPORTED",
                "This browser is unavailable or has no automatic real-capture adapter.",
                "coverage",
                required=not hosted,
                executed=False,
            )
    if not apps:
        return
    config = Config(
        {app: {"ordinary_picker": True} for app in apps} if not hosted else {},
        tuple(range(len(identity["monitors"]))),
        repeats=1 if hosted else 3,
    )
    checks = preflight(config, apps)
    if any(check.status != "PASS" for check in checks):
        for check in checks:
            check.required = not hosted
        yield from checks
        return
    cells = matrix(apps, config.monitors, config.repeats)
    if hosted:
        cells = [cell for cell in cells if cell.monitor == 0]
    if source != "all":
        cells = [cell for cell in cells if cell.source == source]
        if not cells:
            raise ValueError(f"No capture cell records a {source} share.")
    staged = stage(repository, directory, "source")
    if {f"src/{path}": value for path, value in staged["hashes"].items()} != identity[
        "source"
    ]:
        raise ValueError("Source changed between preflight and fixture staging.")
    atomic_json(directory / "matrix.json", [asdict(cell) for cell in cells])
    for cell in cells:
        print(f"Testing {cell.id}", flush=True)
        attempt = run_cell(directory, cell, config, identity, observe_page=True)
        for _retry in range(SHARE_RETRIES):
            record = read_json(attempt / "attempt.json")
            # A share lost before Que's fixture started holds no Que evidence, so acquire it
            # again (hosted Chrome can lose a window share to the runner's capture stack).
            if (
                "fixture_pid" in record
                or record.get("picker_unavailable")
                or "during acquisition" not in str(record.get("error", ""))
            ):
                break
            print(
                f"{cell.id}: share lost before the fixture started; retrying.",
                flush=True,
            )
            attempt = run_cell(directory, cell, config, identity, observe_page=True)
        observed = set()
        results = assess(directory, attempt, config, retain_frames=not hosted)
        if not hosted and read_json(attempt / "attempt.json").get("picker_unavailable"):
            # Keep the previously supported capture path available when UIA cannot operate the picker.
            yield from (result for result in results if result.status == "FAIL")
            picker_check = f"{cell.id}.picker"
            yield Result(
                picker_check,
                "INCONCLUSIVE",
                "The ordinary picker accessibility request could not complete. The automatic-source retry covers capture independently.",
                "browser UI diagnostic",
                evidence=[f"{attempt.relative_to(directory).as_posix()}/attempt.json"],
                executed=False,
            )
            observed.add(picker_check)
            fallback = replace(config, apps={})
            automatic_attempt = run_cell(
                directory, cell, fallback, identity, observe_page=True
            )
            results = assess(directory, automatic_attempt, fallback)
        for result in results:
            # Hosted runners have no shell observer and no audio devices.
            if (
                hosted
                and result.status == "INCONCLUSIVE"
                and result.check.endswith((".shell", ".audio"))
            ):
                result.required = False
                result.executed = False
            observed.add(result.check)
            yield result
        for name in (
            *SURFACES,
            *diagnostic_cases(
                cell, len(config.monitors) > 1, ordinary_picker=not hosted
            ),
            "page-state",
            "pointer-state",
            "idle-hidden",
            *(("microphone",) if not hosted else ()),
        ):
            if f"{cell.id}.{name}" not in observed:
                yield Result(
                    f"{cell.id}.{name}",
                    "INCONCLUSIVE",
                    "No result was retained for this required capture action.",
                    "capture",
                    executed=False,
                )


def _matching_scope(recorded: Any, current: dict[str, Any]) -> bool:
    """Match tested browser versions within the current desktop configuration."""
    if not isinstance(recorded, dict):
        return False
    available = current.get("browsers", {})
    tested = recorded.get("browsers", {})
    if not isinstance(tested, dict) or not tested.keys() <= available.keys():
        return False
    scoped = {
        **current,
        "browsers": {browser: available[browser] for browser in tested},
    }
    return json.dumps(recorded, sort_keys=True) == json.dumps(scoped, sort_keys=True)
