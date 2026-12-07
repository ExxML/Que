"""Check real OPFS and memory workers through an isolated headless browser debugger."""

import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_stealth import ASSETS, browser_path

from stealth.analysis import paired_statistics, randomized_schedule
from stealth.hosted_browser import action_operation, render_action, reply_worker
from stealth.isolation import stage
from stealth.manifest import scenarios
from stealth.results import Result, atomic_json, read_json, write_reports
from stealth.server import EvidenceStore, ObserverServer

METRICS = ("animation", "worker", "render", "storage", "memory", "network", "audio")


def main() -> int:
    """Run actual worker operations with synthetic clicks limited to the observer itself."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=("chrome", "edge"), default="chrome")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    executable = browser_path(args.browser)
    if executable is None:
        return 2
    directory = args.output.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "browser").mkdir()
    (directory / "staged").mkdir()
    stage(ASSETS.parent, directory / "staged", "source")
    schedule = randomized_schedule(8821)
    atomic_json(directory / "schedule.json", schedule)
    store = EvidenceStore(directory, [])
    items = scenarios(read_json(ASSETS / "stealth" / "inventory.json"))
    server = ObserverServer(
        store, ASSETS, {"scenarios": [asdict(item) for item in items]}
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile = directory / "profile"
    process = subprocess.Popen(
        [
            str(executable),
            "--headless",
            "--no-first-run",
            # Edge signs fresh profiles into the Windows account; synced extensions open tabs.
            "--disable-sync",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile}",
            f"{server.origin}/?browser={args.browser}#{server.token}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        operation = action_operation("attachment")
        with reply_worker(directory / "staged", directory) as worker:

            def action() -> str:
                """Bind a real staged attachment transition to its own completion receipt."""
                attempt = str(uuid.uuid4())
                return render_action(
                    worker,
                    directory,
                    {
                        "id": f"resource.attachment.{attempt}",
                        "attempt": attempt,
                        "start_ms": time.time_ns() // 1_000_000,
                        "configuration": {"scope": "offscreen"},
                        "scenario": {
                            "id": "resource.attachment",
                            "operation": operation,
                        },
                    },
                )

            server.resource_action = action
            target = _page_target(profile / "DevToolsActivePort", server.origin)
            check = subprocess.run(
                [
                    "node",
                    str(ASSETS / "stealth" / "resource_smoke.js"),
                    target["webSocketDebuggerUrl"],
                    str(directory / "schedule.json"),
                    str(directory / "resource-samples.json"),
                    server.origin,
                    server.token,
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=190,
            )
        (directory / "result.log").write_text(
            check.stdout + check.stderr, encoding="utf-8"
        )
        print(check.stdout + check.stderr)
        if check.returncode:
            return check.returncode
        rows = read_json(directory / "resource-samples.json")
        report = compare_resources(rows, schedule)
        return write_reports(
            directory,
            {
                "scope": "Offscreen Que attachment fixture and headless synthetic browser probes",
                "browser": args.browser,
            },
            report,
        )
    finally:
        process.terminate()
        process.wait(timeout=10)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def compare_resources(
    batches: list[list[dict[str, Any]]], schedule: list[list[str]]
) -> list[Result]:
    """Require matched successful intervals and an effective unrelated control for each metric."""
    results = []
    for metric in METRICS:
        detail: dict[str, Any] = {}
        try:
            if len(batches) != len(schedule) or any(
                [pair["order"] for pair in batch] != orders
                for batch, orders in zip(batches, schedule, strict=True)
            ):
                raise ValueError("Missing or reordered interval pairs.")
            for arm in ("sham", "action", "load"):
                comparison = [
                    [
                        {
                            "order": pair["order"],
                            "baseline": pair["baseline"][metric],
                            "action": pair[arm][metric],
                        }
                        for pair in batch
                    ]
                    for batch in batches
                ]
                detail[arm] = paired_statistics(
                    comparison, comparisons=len(METRICS) * 3
                )
            changed = detail["action"]["potential_inference_channel"]
            if (
                detail["sham"]["potential_inference_channel"]
                or not detail["load"]["potential_inference_channel"]
            ):
                raise ValueError(
                    "The sham baseline was unstable or the unrelated load control was ineffective."
                )
        except (ValueError, KeyError, TypeError) as error:
            results.append(
                Result(
                    f"resources.{metric}",
                    "INCONCLUSIVE",
                    str(error),
                    "resource experiment",
                    configuration=detail,
                    evidence=["resource-samples.json", "schedule.json"],
                )
            )
            continue
        results.append(
            Result(
                f"resources.{metric}",
                "FAIL" if changed else "PASS",
                "A reproducible difference was measured at this sensitivity."
                if changed
                else "No reproducible difference at the measured sensitivity.",
                "resource experiment",
                configuration=detail,
                evidence=["resource-samples.json", "schedule.json"],
            )
        )
    return results


def _page_target(port_file: Path, origin: str) -> dict[str, str]:
    """Wait for the browser's debugger port and the observer page target.

    DevToolsActivePort can appear while Chrome is still writing it, so reading it can fail
    (PermissionError on CI) or find no port, and the page may not be listed yet, so each
    step is retried until the deadline.

    Args:
        port_file (Path): The profile's DevToolsActivePort file.
        origin (str): The observer server origin the page must be loaded from.

    Returns:
        dict[str, str]: The DevTools target description of the observer page.
    """
    deadline = time.monotonic() + 60
    while True:
        try:
            port = int(port_file.read_text(encoding="utf-8").splitlines()[0])
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/list", timeout=5
            ) as response:
                targets = json.load(response)
            return next(
                item
                for item in targets
                if item["type"] == "page" and item["url"].startswith(origin)
            )
        except (OSError, IndexError, ValueError, StopIteration):
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)


if __name__ == "__main__":
    raise SystemExit(main())
