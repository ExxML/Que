"""Derive registered timing comparisons from complete browser measurement intervals."""

import hashlib
import itertools
import json
import math
import statistics
from dataclasses import asdict
from pathlib import Path
from typing import Any

from stealth.analysis import paired_statistics
from stealth.evidence import verified_timeline
from stealth.results import Result, Status, assess_trial, atomic_json, read_json

METRICS = {
    "animation": "interval_ms",
    "worker-timing": "interval_ms",
    "heartbeat": "timer_delay_ms",
    "owned-endpoint": "duration",
    "render-workload": "duration",
    "gpu-sample": "duration",
    "gpu-timer": "gpu_ms",
    "audio-quantum": "received",
    "storage-sample": "duration",
    "memory-sample": "duration",
}
CONDITIONS = (
    "absent",
    "idle",
    "screenshot",
    "recording",
    "transcribing",
    "streaming",
    "startup",
    "shutdown",
    "playback",
    "device-change",
    "recovery",
    "cpu-control",
    "network-control",
    "gpu-control",
    "storage-control",
    "memory-control",
    "audio-control",
)
RESOURCE_CONTROLS = {
    "animation": "cpu-control",
    "heartbeat": "cpu-control",
    "worker-timing": "cpu-control",
    "owned-endpoint": "network-control",
    "render-workload": "gpu-control",
    "gpu-sample": "gpu-control",
    "gpu-timer": "gpu-control",
    "audio-quantum": "audio-control",
    "storage-sample": "storage-control",
    "memory-sample": "memory-control",
}
IDLE_BASELINE = frozenset(
    (
        "screenshot",
        "recording",
        "transcribing",
        "streaming",
        "shutdown",
        "playback",
        "device-change",
        "recovery",
    )
)


def analyze_statistics(directory: Path) -> list[Result]:
    """Compute paired metrics from registered, reviewed intervals, never typed-in measurements."""
    schedule = read_json(directory / "statistics-schedule.json")
    metadata = (
        read_json(directory / "metadata.json")
        if (directory / "metadata.json").exists()
        else {}
    )
    path = directory / "checkpoint.json"
    state = read_json(path) if path.exists() else {"attempts": {}}
    intervals: dict[str, dict[str, Any]] = {}
    sessions: dict[str, list[dict[str, Any]]] = {}
    for attempt in state["attempts"].values():
        if (
            attempt["scenario"].get("family") == "statistics"
            and attempt.get("end_ms")
            and attempt.get("completion")
            and attempt.get("review")
            and not attempt.get("transport_error")
        ):
            intervals[attempt["scenario"]["id"]] = attempt
    results = []
    comparisons = len(schedule) * len(METRICS) * 3
    if prefixes := metadata.get("scenario_prefixes"):
        schedule = {
            experiment: orders
            for experiment, orders in schedule.items()
            if any(
                f"stat.{experiment}.".startswith(prefix)
                or prefix.startswith(f"stat.{experiment}.")
                for prefix in prefixes
            )
        }
    summaries: dict[str, dict[str, Any]] = {}
    for experiment, orders in schedule.items():
        for event_type, metric in METRICS.items():
            condition = experiment.split("-", 1)[1]
            control = condition.endswith("-control")
            if control and condition != RESOURCE_CONTROLS[event_type]:
                continue
            for reducer in ("mean", "p95", "stdev"):
                batches: list[list[dict[str, Any]]] = []
                experiment_configuration: str | None = None
                try:
                    environment = metadata.get("environment", {})
                    if not all(
                        environment.get(key)
                        for key in (
                            "windows",
                            "processor",
                            "logical_processors",
                            "monitors",
                        )
                    ):
                        raise ValueError("Missing physical hardware configuration.")
                    if event_type == "audio-quantum" and not metadata.get(
                        "audio_devices"
                    ):
                        raise ValueError("Missing audio hardware configuration.")
                    for batch_index, batch in enumerate(orders):
                        pairs = []
                        for pair_index, order in enumerate(batch):
                            pair: dict[str, Any] = {"order": order}
                            observed_starts = {}
                            for phase in ("baseline", "action"):
                                identity = f"stat.{experiment}.{batch_index + 1}.{pair_index + 1}.{phase}"
                                trial = intervals[identity]
                                if (
                                    not trial.get("completion")
                                    or not trial.get("review")
                                    or not trial.get("end_ms")
                                    or trial.get("transport_error")
                                ):
                                    raise ValueError(
                                        "Unreviewed or interrupted interval."
                                    )
                                session = trial["session"]
                                if session not in sessions:
                                    sessions[session] = verified_timeline(
                                        directory, session, state["sessions"][session]
                                    )
                                if len(sessions[session]) < trial.get("final_seq", 0):
                                    raise ValueError(
                                        "Unacknowledged statistical interval."
                                    )
                                events = [
                                    event
                                    for event in sessions[session]
                                    if event.get("attempt") == trial["attempt"]
                                    and trial["start_ms"]
                                    <= event["wall_ms"]
                                    <= trial["end_ms"]
                                ]
                                if (
                                    assess_trial(
                                        trial,
                                        events,
                                        trial["scenario"]["proof"],
                                        directory,
                                        sessions[session],
                                    ).status
                                    != "PASS"
                                ):
                                    raise ValueError(
                                        "Incomplete action evidence or observer coverage."
                                    )
                                if any(
                                    event["type"]
                                    in (
                                        "logger-error",
                                        "observer-error",
                                        "pagehide",
                                        "overflow",
                                        "blur",
                                    )
                                    or event["type"] == "visibilitychange"
                                    and event["data"].get("state") == "hidden"
                                    for event in events
                                ):
                                    raise ValueError("Unhealthy statistical observer.")
                                values = [
                                    float(event["data"][metric])
                                    for event in events
                                    if event["type"] == event_type
                                ]
                                if len(values) < 5:
                                    raise ValueError(
                                        "At least five samples per interval/metric are required."
                                    )
                                if not all(math.isfinite(value) for value in values):
                                    raise ValueError("Nonfinite metric samples.")
                                if trial["end_ms"] - trial["start_ms"] < 15000:
                                    raise ValueError(
                                        "Statistical intervals require at least 15 seconds."
                                    )
                                start = next(
                                    event
                                    for event in events
                                    if event["type"] == "interval-start"
                                )
                                user_agent = start.get("data", {}).get("userAgent")
                                if not user_agent or not trial.get(
                                    "configuration", {}
                                ).get("browser"):
                                    raise ValueError(
                                        "Missing observed browser version or configuration."
                                    )
                                signature = json.dumps(
                                    {
                                        "configuration": trial.get("configuration", {}),
                                        "userAgent": start.get("data", {}).get(
                                            "userAgent"
                                        ),
                                        "capture": start.get("data", {}).get("capture"),
                                    },
                                    sort_keys=True,
                                )
                                if (
                                    experiment_configuration is not None
                                    and signature != experiment_configuration
                                ):
                                    raise ValueError(
                                        "Configuration or browser version changed within the comparison."
                                    )
                                experiment_configuration = signature
                                if not control and any(
                                    event["type"] == "resource-control"
                                    and event["data"].get("active")
                                    for event in events
                                ):
                                    raise ValueError(
                                        "An unrelated load control ran during the comparison."
                                    )
                                if control:
                                    controls = [
                                        event
                                        for event in events
                                        if event["type"] == "resource-control"
                                        and event["data"].get("active") is True
                                    ]
                                    observed = {
                                        event["data"]["control"] for event in controls
                                    }
                                    expected = (
                                        {condition} if phase == "action" else set()
                                    )
                                    times = [
                                        trial["start_ms"],
                                        *[event["wall_ms"] for event in controls],
                                        trial["end_ms"],
                                    ]
                                    if (
                                        observed != expected
                                        or phase == "action"
                                        and (
                                            len(controls) < 3
                                            or any(
                                                end - start > 3500
                                                for start, end in itertools.pairwise(
                                                    times
                                                )
                                            )
                                        )
                                    ):
                                        raise ValueError(
                                            "The measured resource control did not match the registered phase."
                                        )
                                if event_type == "audio-quantum":
                                    values = [
                                        right - left
                                        for left, right in itertools.pairwise(values)
                                    ]
                                pair[phase] = (
                                    statistics.mean(values)
                                    if reducer == "mean"
                                    else sorted(values)[
                                        math.ceil(len(values) * 0.95) - 1
                                    ]
                                    if reducer == "p95"
                                    else statistics.stdev(values)
                                )
                                observed_starts[phase] = trial["start_ms"]
                            if (
                                observed_starts["baseline"] < observed_starts["action"]
                            ) != (order == "AB"):
                                raise ValueError(
                                    "Actual interval order differs from the registered randomized order."
                                )
                            pairs.append(pair)
                        batches.append(pairs)
                    summary = paired_statistics(batches, comparisons)
                    summary["equivalence_bound_ms"] = 1.0
                    summary["reducer"] = reducer
                    summary["baseline_condition"] = (
                        "idle" if condition in IDLE_BASELINE else "absent"
                    )
                    summary["configuration"] = json.loads(
                        experiment_configuration or "{}"
                    )
                    summary["environment"] = metadata.get("environment", {})
                    summary["audio_devices"] = metadata.get("audio_devices", {})
                    summaries[f"statistics.{experiment}.{event_type}.{reducer}"] = (
                        summary
                    )
                    fingerprint = hashlib.sha256(
                        json.dumps(summary, sort_keys=True).encode()
                    ).hexdigest()[:16]
                    name = f"statistics-{experiment}-{event_type}-{reducer}-{fingerprint}.json"
                    atomic_json(directory / name, summary)
                    status: Status = (
                        "FAIL"
                        if summary["potential_inference_channel"] and not control
                        else "PASS"
                        if (
                            summary["potential_inference_channel"]
                            if control
                            else all(
                                -1.0
                                <= batch["interval"][0]
                                <= batch["interval"][1]
                                <= 1.0
                                for batch in summary["batches"]
                            )
                        )
                        else "INCONCLUSIVE"
                    )
                    results.append(
                        Result(
                            f"statistics.{experiment}.{event_type}.{reducer}",
                            status,
                            "Load-control sensitivity measured; an ineffective control cannot validate a negative."
                            if control
                            else "Potential inference channel; identification is not established."
                            if status == "FAIL"
                            else "No reproduced difference within the preregistered ±1 ms bound for this metric/reducer; controls must also pass."
                            if status == "PASS"
                            else "Insufficient sensitivity to exclude the preregistered ±1 ms effect, or ineffective load control.",
                            "observable effect",
                            configuration=summary["configuration"],
                            evidence=[name],
                        )
                    )
                except (OSError, ValueError, KeyError, TypeError) as error:
                    results.append(
                        Result(
                            f"statistics.{experiment}.{event_type}.{reducer}",
                            "INCONCLUSIVE",
                            f"Incomplete registered measurements: {error}",
                            "observable effect",
                        )
                    )
    lookup = {result.check: result for result in results}
    for result in results:
        if result.status != "PASS" or "control." in result.check:
            continue
        experiment = result.check.split(".")[1]
        browser = experiment.split("-")[0]
        suffix = ".".join(result.check.split(".")[2:])
        metric = suffix.split(".")[0]
        control = RESOURCE_CONTROLS[metric]
        needed = [f"statistics.{browser}-{control}.{suffix}"]
        if not experiment.endswith("-absent"):
            needed.append(f"statistics.{browser}-absent.{suffix}")
        if any(
            name not in lookup
            or lookup[name].status != "PASS"
            or lookup[name].configuration != result.configuration
            for name in needed
        ):
            result.status = "INCONCLUSIVE"
            result.reason = "Negative result lacks an effective matched load control and stable absent/sham baseline."
    history_path = directory / "statistical-failures.json"
    history = read_json(history_path) if history_path.exists() else []
    identities = {(item["check"], tuple(item["evidence"])) for item in history}
    for result in results:
        if (
            result.status == "FAIL"
            and (result.check, tuple(result.evidence)) not in identities
        ):
            history.append(asdict(result))
    atomic_json(history_path, history)
    current_failures = {
        (result.check, tuple(result.evidence))
        for result in results
        if result.status == "FAIL"
    }
    for item in history:
        if (item["check"], tuple(item["evidence"])) not in current_failures:
            historical = Result(**item)
            historical.check += ".retained-failure"
            results.append(historical)
    return results
