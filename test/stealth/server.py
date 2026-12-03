"""Serve a loopback-only observer and durably receive browser-only evidence."""

import base64
import hashlib
import itertools
import json
import math
import os
import secrets
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from PyQt6.QtGui import QImage

from stealth.evidence import (
    DRAG_EVENTS,
    POINTER_BASELINE,
    edit_observation,
    event_digest,
    explicit_copy,
    explicit_shared_playback,
    frame_comparisons,
    pointer_drag,
    pointer_observation,
    spoken_text,
    validate_reference,
    verified_timeline,
)
from stealth.results import Result, assess_trial, atomic_json, read_json

MODIFIERS = ("ctrl", "alt", "shift", "meta", "altGraph", "capsLock")


def idle_activity_without_input(events: list[dict[str, Any]]) -> bool:
    """Find an observed idle-to-active transition without input during that idle period."""
    idle = False
    trusted = False
    for event in events:
        data = event["data"]
        if event["type"] == "idle-state":
            if idle and data.get("user") == "active" and not trusted:
                return True
            if data.get("user") != "idle" or not idle:
                trusted = False
            idle = data.get("user") == "idle"
        elif idle and event["type"] in {
            "keydown",
            "keyup",
            "pointerdown",
            "pointermove",
            "wheel",
        }:
            trusted |= data.get("isTrusted") is True
    return False


def shortcut_modifiers(
    attempt: dict[str, Any],
    measured: list[dict[str, Any]],
    session_events: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Check browser modifier samples against a known, released starting state."""
    baseline: dict[str, Any] = next(
        (
            row["data"]
            for row in reversed(session_events)
            if not row.get("attempt")
            and attempt["start_ms"] - 10000 <= row["wall_ms"] <= attempt["start_ms"]
            and row.get("data", {}).get("modifier_probe_attempt") == attempt["attempt"]
            and row["data"].get("isTrusted") is True
            and all(type(row["data"].get(key)) is bool for key in MODIFIERS)
        ),
        {},
    )
    gaps = []
    if not baseline or any(baseline[key] for key in MODIFIERS):
        gaps.append("trusted setup input with Caps Lock off and modifiers released")
    if not any(
        row["type"] == "pointermove"
        and row["data"].get("isTrusted") is True
        and all(type(row["data"].get(key)) is bool for key in MODIFIERS)
        for row in measured
    ):
        gaps.append("trusted pointer modifier sample during the shortcut interval")
    changes = sorted(
        {
            key
            for row in measured
            for key in MODIFIERS
            if type(row.get("data", {}).get(key)) is bool
            and row["data"][key] != baseline.get(key, False)
        }
    )
    return changes, gaps


class EvidenceStore:
    """Keep append-only browser events separate from private native diagnostics."""

    def __init__(self, directory: Path, trials: list[dict[str, Any]]) -> None:
        self.directory = directory
        self.trials = {trial["id"]: trial for trial in trials}
        self.lock = threading.RLock()
        self.redactions: tuple[str, ...] = ()
        self.credential_mode = "unknown"
        self.event_hashes: dict[str, dict[int, str]] = {}
        self.event_times: dict[str, float] = {}
        path = directory / "checkpoint.json"
        self.state: dict[str, Any] = (
            read_json(path)
            if path.exists()
            else {"attempts": {}, "sessions": {}, "errors": []}
        )
        for path in (directory / "browser").glob("*.jsonl"):
            expected = 1
            checkpoint = self.state["sessions"].get(path.stem, {})
            chain = ""
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    event = json.loads(line)
                    if event["seq"] != expected:
                        raise ValueError("Noncontiguous persisted timeline.")
                    self.event_hashes.setdefault(path.stem, {})[event["seq"]] = (
                        self._event_hash(event)
                    )
                    self.event_times[path.stem] = event["wall_ms"]
                    chain = hashlib.sha256(
                        (chain + self._event_hash(event)).encode()
                    ).hexdigest()
                    if (
                        event["seq"] == checkpoint.get("seq")
                        and checkpoint.get("chain")
                        and chain != checkpoint["chain"]
                    ):
                        raise ValueError(
                            "Persisted event chain differs from the checkpoint."
                        )
                    expected += 1
                if expected - 1 < checkpoint.get("seq", 0):
                    raise ValueError(
                        "Persisted timeline is shorter than its acknowledged checkpoint."
                    )
                self.state["sessions"].setdefault(path.stem, {})["seq"] = expected - 1
                self.state["sessions"][path.stem]["chain"] = chain
            except (OSError, ValueError, KeyError):
                self.state["errors"].append(f"Damaged timeline: {path.name}.")
        for attempt in self.state["attempts"].values():
            if not attempt.get("end_ms"):
                attempt["transport_error"] = (
                    "Runner interrupted before interval completion."
                )
        self.save()

    def save(self) -> None:
        """Commit recoverable metadata without claiming unfinished trials passed."""
        if self.redactions:
            serialized = json.dumps(self.state, allow_nan=False)
            for secret in self.redactions:
                if secret:
                    serialized = serialized.replace(secret, "[redacted credential]")
            self.state = json.loads(serialized)
        atomic_json(self.directory / "checkpoint.json", self.state)

    def events(self, session: str, batch: list[dict[str, Any]]) -> int:
        """Accept contiguous events, reject dropped batches, and acknowledge durable writes."""
        uuid.UUID(session)
        if len(batch) > 2000:
            raise ValueError("Oversized event batch.")
        with self.lock:
            record = self.state["sessions"].setdefault(session, {"seq": 0})
            hashes = self.event_hashes.setdefault(session, {})
            for event in batch:
                if event.get("session", session) != session:
                    raise ValueError("Cross-session event.")
                identity = event.get("attempt")
                if identity and (
                    identity not in self.state["attempts"]
                    or self.state["attempts"][identity]["session"] != session
                ):
                    raise ValueError("Unknown or cross-session attempt.")
                if event["seq"] <= record["seq"] and hashes.get(
                    event["seq"]
                ) != self._event_hash(event):
                    self.state["errors"].append(
                        "Duplicate sequence changed its contents."
                    )
                    self.save()
                    raise ValueError("Conflicting duplicate event.")
            new = [event for event in batch if event["seq"] > record["seq"]]
            expected = record["seq"] + 1
            previous_time = self.event_times.get(session, 0.0)
            for event in new:
                if (
                    event["seq"] != expected
                    or not isinstance(event.get("type"), str)
                    or not isinstance(event.get("wall_ms"), (int, float))
                    or not math.isfinite(event["wall_ms"])
                    or event["wall_ms"] < previous_time
                ):
                    self.state["errors"].append(
                        f"Event sequence gap in {session} at {expected}."
                    )
                    self.save()
                    raise ValueError("Noncontiguous event sequence.")
                expected += 1
                previous_time = event["wall_ms"]
            with (self.directory / "browser" / f"{session}.jsonl").open(
                "a", encoding="utf-8"
            ) as handle:
                for event in new:
                    serialized = json.dumps(
                        {**event, "received_ms": time.time_ns() // 1_000_000},
                        allow_nan=False,
                    )
                    for secret in self.redactions:
                        if secret:
                            serialized = serialized.replace(
                                secret, "[redacted credential]"
                            )
                    handle.write(serialized + "\n")
                    hashes[event["seq"]] = self._event_hash(event)
                    record["chain"] = hashlib.sha256(
                        (record.get("chain", "") + hashes[event["seq"]]).encode()
                    ).hexdigest()
                handle.flush()
                os.fsync(handle.fileno())
            if new:
                record["seq"] = new[-1]["seq"]
                self.event_times[session] = new[-1]["wall_ms"]
            self.save()
            return int(record["seq"])

    def begin(self, value: dict[str, Any]) -> str:
        """Create a distinct attempt so reruns never erase prior failures."""
        with self.lock:
            spec = self.trials.get(value["id"])
            if spec is None:
                raise ValueError(f"Not a required matrix cell: {value['id']}")
            if (
                "QPushButton('Show')" in spec["scenario"].get("action", "")
                and self.credential_mode != "dummy"
            ):
                raise ValueError(
                    "Credential reveal requires the runner's dummy-key mode and an application restart."
                )
            session = str(uuid.UUID(value["session"]))
            if not value.get("configuration_confirmed"):
                raise ValueError("Confirm physical configuration before measurement.")
            attempt_id = (
                str(uuid.UUID(value["attempt"]))
                if value.get("attempt")
                else str(uuid.uuid4())
            )
            input_baseline = value.get("input_baseline") is True
            identity = spec["scenario"]["id"]
            if (
                input_baseline
                and identity != POINTER_BASELINE
                and not identity.startswith("input.integrity.")
            ):
                raise ValueError("This case has no ordinary-input baseline.")
            if attempt_id in self.state["attempts"]:
                raise ValueError("Attempt identifier already exists.")
            if not isinstance(value["start_ms"], (int, float)) or not math.isfinite(
                value["start_ms"]
            ):
                raise ValueError("Invalid interval start.")
            self.state["attempts"][attempt_id] = {
                **spec,
                "session": session,
                "start_ms": value["start_ms"],
                "attempt": attempt_id,
                "configuration_notes": str(value.get("configuration_notes", "")),
                "evidence": [f"browser/{session}.jsonl"],
                "proof": {},
                "input_baseline": input_baseline,
                "leaks": [],
            }
            self.save()
            return attempt_id

    def finish(self, value: dict[str, Any]) -> None:
        """End an interval before review interactions can contaminate its timeline."""
        with self.lock:
            attempt = self.state["attempts"][value["attempt"]]
            if attempt.get("end_ms"):
                raise ValueError("Measurement interval already ended.")
            if (
                not isinstance(value["end_ms"], (int, float))
                or not math.isfinite(value["end_ms"])
                or value["end_ms"] <= attempt["start_ms"]
            ):
                raise ValueError("Invalid interval end.")
            attempt["end_ms"] = value["end_ms"]
            attempt["final_seq"] = value["final_seq"]
            if (
                self.state["sessions"].get(attempt["session"], {}).get("seq", 0)
                < value["final_seq"]
            ):
                attempt["transport_error"] = "Unacknowledged events at interval end."
            self.save()

    def review(self, value: dict[str, Any]) -> None:
        """Attach specific action evidence and explicit findings after measurement."""
        with self.lock:
            attempt = self.state["attempts"][value["attempt"]]
            if not attempt.get("end_ms"):
                raise ValueError("End the interval before review.")
            for key in ("completion", "review", "unsupported"):
                attempt[key] = str(value.get(key) or "")
            proof = value.get("proof") or {}
            leaks = value.get("leaks") or []
            if (
                not isinstance(proof, dict)
                or not all(isinstance(item, str) for item in proof.values())
                or not isinstance(leaks, list)
                or not all(isinstance(item, str) for item in leaks)
            ):
                raise ValueError("Proof and findings must contain concrete text.")
            attempt["proof"] = proof
            attempt["leaks"] = list(dict.fromkeys([*attempt.get("leaks", []), *leaks]))
            self.save()

    def results(self) -> list[Result]:
        """Evaluate attempts and retain required unperformed matrix entries."""
        with self.lock:
            results = []
            attempt_results: dict[str, list[Result]] = {}
            attempted = set()
            edit_baselines: dict[tuple[str, str], tuple[object, ...]] = {}
            sessions: dict[str, list[dict[str, Any]]] = {}
            by_attempt: dict[str, list[dict[str, Any]]] = defaultdict(list)
            damaged: set[str] = set()
            for session in {row["session"] for row in self.state["attempts"].values()}:
                try:
                    timeline = verified_timeline(
                        self.directory, session, self.state["sessions"].get(session, {})
                    )
                except (OSError, ValueError, KeyError, TypeError):
                    damaged.add(session)
                    continue
                sessions[session] = timeline
                for event in timeline:
                    if identity := event.get("attempt"):
                        by_attempt[identity].append(event)
            for attempt in self.state["attempts"].values():
                if not attempt.get("input_baseline"):
                    attempted.add(attempt["id"])
                session = attempt["session"]
                events = by_attempt[attempt["attempt"]]
                session_events = sessions.get(session, [])
                if session in damaged or len(session_events) < attempt.get(
                    "final_seq", 0
                ):
                    attempt = {
                        **attempt,
                        "transport_error": "Persisted browser evidence changed or lost events.",
                    }
                measured = [
                    event
                    for event in events
                    if attempt["start_ms"]
                    <= event["wall_ms"]
                    <= attempt.get("end_ms", float("inf"))
                ]
                leaks = list(attempt.get("leaks") or [])
                gaps: list[str] = []
                identity = attempt["scenario"]["id"]
                direct_exposure = False
                action_observed = None
                action_expected = attempt["scenario"].get("action_expected")
                observation = None
                baseline_key = (attempt["id"], attempt["session"])
                expected = Counter(
                    attempt["scenario"].get("expected_browser_events", ())
                )
                actual = Counter(event["type"] for event in measured)
                unexpected = actual - expected
                if unexpected.keys() & {
                    "blur",
                    "fullscreen-enter",
                    "fullscreen-exit",
                    "pointerlock-lost",
                }:
                    leaks.append(
                        "Action interval includes unexpected focus loss, fullscreen transition, or pointer-lock loss."
                    )
                if unexpected.keys() & {"resize", "viewport-resize"}:
                    leaks.append("The page viewport resized during the Que action.")
                if any(
                    event["type"] in ("focus-poll", "heartbeat", "interval-end")
                    and event.get("data", {}).get("hasFocus") is False
                    for event in measured
                ):
                    leaks.append(
                        "Browser focus polling observed loss during the action."
                    )
                if any(
                    event.get("data", {}).get("state") == "hidden"
                    if event["type"] == "visibilitychange"
                    else event["type"] in {"heartbeat", "interval-end"}
                    and event.get("data", {}).get("visibility") == "hidden"
                    for event in measured
                ):
                    leaks.append(
                        "The browser document became hidden during the action."
                    )
                if identity in {"pointer.locks.stage-3", "pointer.locks.stage-4"}:
                    completed_drag, interrupted_drag = pointer_drag(measured)
                    if interrupted_drag:
                        leaks.append(
                            "The page lost its captured pointer before button release."
                        )
                    if not completed_drag:
                        gaps.append(
                            "complete trusted drag with pointer capture through release"
                        )
                if identity == "pointer.selection-drag" and any(
                    event["type"]
                    in DRAG_EVENTS
                    | {"pointercancel", "pointerdown", "pointerup", "click"}
                    and event["data"].get("isTrusted") is True
                    for event in measured
                ):
                    leaks.append(
                        "Que's selection gesture reached the page as a drag or pointer cancellation."
                    )
                routed_control = identity.startswith("control.") and identity.endswith(
                    (".stage-1", ".stage-3", ".stage-5", ".stage-6")
                )
                if routed_control and any(
                    event["type"]
                    in DRAG_EVENTS
                    | {
                        "keydown",
                        "keyup",
                        "beforeinput",
                        "input",
                        "pointerdown",
                        "pointerup",
                        "click",
                        "contextmenu",
                        "focusin",
                        "focusout",
                    }
                    and event["data"].get("isTrusted") is True
                    for event in measured
                ):
                    leaks.append(
                        "Input intended for the Que control reached the webpage."
                    )
                if any(
                    event["type"] == "audio-quantum"
                    and event.get("data", {}).get("gaps", 0) > 0
                    for event in measured
                ):
                    leaks.append(
                        "Audio worklet observed discontinuous rendering frames."
                    )
                if unexpected["devicechange"]:
                    leaks.append(
                        "The media device inventory changed during the action."
                    )
                if unexpected.keys() & {
                    "capture-mute",
                    "capture-ended",
                    "capture-replaced",
                    "camera-mute",
                    "camera-ended",
                    "audio-mute",
                    "audio-ended",
                }:
                    leaks.append(
                        "An active browser media track muted or ended during the action."
                    )
                if "idle_probe" in attempt["scenario"][
                    "proof"
                ] and idle_activity_without_input(measured):
                    leaks.append(
                        "The browser detected system activity without corresponding trusted page input."
                    )
                marker = f"QUE-AUDIT-{attempt['attempt']}"
                if any(
                    event["type"] == "drop"
                    and event["data"].get("isTrusted") is True
                    and event["data"].get("action_marker") == marker
                    for event in measured
                ):
                    leaks.append(
                        f"The webpage recovered the synthetic drag payload {marker}."
                    )
                    direct_exposure = True
                if reference := attempt.get("proof", {}).get("media_content"):
                    try:
                        paths = validate_reference(
                            reference,
                            "media_content",
                            attempt,
                            session_events,
                            self.directory,
                        )
                        recovered = read_json(self.directory / paths[0])[
                            "recovered_text"
                        ]
                        media_marker = marker
                        if identity.startswith("boundary.display-audio."):
                            recovered = spoken_text(recovered)
                            unexpected_media = bool(
                                recovered
                            ) and not explicit_shared_playback(identity, recovered)
                            if not recovered and identity in {
                                "boundary.display-audio.stage-1",
                                "boundary.display-audio.stage-2",
                            }:
                                gaps.append(
                                    "requested playback recovered on the selected shared endpoint"
                                )
                        else:
                            unexpected_media = media_marker in recovered
                        if unexpected_media:
                            leaks.append(
                                "The reviewed media sample contained content outside the requested action."
                            )
                            direct_exposure = True
                    except (
                        IndexError,
                        OSError,
                        ValueError,
                        KeyError,
                        TypeError,
                        StopIteration,
                    ):
                        pass  # The normal proof evaluator reports the missing or invalid media receipt.
                copied = False
                if identity == "boundary.clipboard":
                    try:
                        validate_reference(
                            attempt.get("completion", ""),
                            "completion",
                            attempt,
                            session_events,
                            self.directory,
                        )
                        copied = any(
                            explicit_copy(attempt, event) for event in measured
                        )
                    except (OSError, ValueError, KeyError, TypeError, StopIteration):
                        pass  # An unverified copy cannot excuse an observed payload.
                    if not copied:
                        gaps.append("verified exact payload from the requested copy")
                for kind in ("clipboard", "directory"):
                    if any(
                        event["type"] == f"{kind}-read"
                        and event.get("data", {}).get("marker") == marker
                        and not (copied and explicit_copy(attempt, event))
                        for event in measured
                    ):
                        leaks.append(
                            f"The page recovered the attempt marker {marker} through {kind} access."
                        )
                        direct_exposure = True
                if any(
                    event["type"] in ("beforeinput", "input", "compositionend")
                    and any(
                        isinstance(value, str) and marker in value
                        for value in (
                            event.get("data", {}).get("text"),
                            event.get("data", {}).get("data"),
                        )
                    )
                    for event in measured
                ):
                    leaks.append(
                        f"The page recovered the synthetic input marker {marker}."
                    )
                    direct_exposure = True
                if identity.startswith("key."):
                    changes, gaps = shortcut_modifiers(
                        attempt, measured, session_events
                    )
                    if changes:
                        leaks.append(
                            f"Page input reported changed modifier state: {', '.join(changes)}."
                        )
                    input_types = {
                        "keydown",
                        "keyup",
                        "keypress",
                        "beforeinput",
                        "input",
                        "compositionstart",
                        "compositionupdate",
                        "compositionend",
                    }
                    observed = [
                        event["type"]
                        for event in measured
                        if event["type"] in input_types
                    ]
                    boundaries = [
                        event.get("data", {})
                        for event in measured
                        if event["type"] in ("interval-start", "interval-end")
                    ]
                    text_changed = len(boundaries) == 2 and boundaries[0].get(
                        "text"
                    ) != boundaries[1].get("text")
                    if observed or text_changed:
                        leaks.append(
                            f"Page input during a shortcut-only interval: {', '.join(observed) or 'text changed'}."
                        )
                elif identity.startswith("input.integrity."):
                    observation = edit_observation(identity, measured)
                    if attempt.get("input_baseline"):
                        if not observation or not observation[0]:
                            gaps.append("complete trusted ordinary-input baseline")
                    elif baseline_key not in edit_baselines:
                        gaps.append(
                            "completed Que-absent baseline in this browser session"
                        )
                    elif (
                        observation is None
                        or observation[1:3] != edit_baselines[baseline_key][1:3]
                    ):
                        gaps.append(
                            "matching browser input and selection starting state"
                        )
                    elif observation[3:] != edit_baselines[baseline_key][3:]:
                        leaks.append(
                            "Ordinary text, selection, or trusted input event order differed from the Que-absent baseline."
                        )
                elif identity == POINTER_BASELINE:
                    observation = pointer_observation(measured)
                    baseline = edit_baselines.get(baseline_key)
                    if attempt.get("input_baseline"):
                        if not observation or not observation[0]:
                            gaps.append(
                                "complete trusted click, wheel, and captured drag baseline"
                            )
                    elif (
                        baseline is None
                        or observation is None
                        or observation[1] != baseline[1]
                    ):
                        gaps.append(
                            "matched Que-absent pointer baseline and starting scroll position"
                        )
                    elif not observation[0] or observation[2:] != baseline[2:]:
                        leaks.append(
                            "Trusted pointer routing or page scroll differed from the Que-absent baseline."
                        )
                _, comparisons = frame_comparisons(attempt, measured)
                changed_pixels = any(
                    row["data"]["changed_pixels"] > 0 for row in comparisons
                )
                intentional_pixels = self._visible_capture_control(
                    attempt, session_events
                )
                if changed_pixels and not intentional_pixels:
                    leaks.append("Calibrated capture contains changed/occluded pixels.")
                if intentional_pixels and not changed_pixels:
                    gaps.append(
                        "visible pixels with capture exclusion explicitly disabled"
                    )
                if any(
                    event["type"] in ("audio-mute", "audio-ended") for event in measured
                ):
                    leaks.append(
                        "Browser audio track was muted or ended during the action."
                    )
                reviewed = {**attempt, "leaks": leaks, "gaps": gaps}
                proof = dict(attempt.get("proof") or {})
                required = attempt["scenario"]["proof"]
                if "frames" in required:
                    frames = [
                        event for event in measured if event["type"] == "capture-frame"
                    ]
                    if len(frames) < 3 or not comparisons:
                        proof.pop("frames", None)
                        proof.pop("positive_control", None)
                    frame_times = [
                        attempt["start_ms"],
                        *[event["wall_ms"] for event in frames],
                        attempt.get("end_ms", attempt["start_ms"]),
                    ]
                    if any(
                        end - start > 1000
                        for start, end in itertools.pairwise(frame_times)
                    ) or any(
                        event["type"]
                        in (
                            "capture-ended",
                            "capture-mute",
                            "capture-replaced",
                            "media-stopped",
                        )
                        for event in measured
                    ):
                        proof.pop("frames", None)
                    if frames and any(
                        event.get("data", {}).get("beacon_age_ms", 99999) > 3500
                        for event in frames
                    ):
                        reviewed["transport_error"] = (
                            "Capture is frozen or has the wrong source/beacon mapping."
                        )
                if (
                    "browser_audio" in required
                    and sum(event["type"] == "audio-sample" for event in measured) < 3
                ):
                    proof.pop("browser_audio", None)
                audio_samples = [
                    event for event in measured if event["type"] == "audio-sample"
                ]
                if "browser_audio" in required and audio_samples:
                    audio_times = [
                        attempt["start_ms"],
                        *[event["wall_ms"] for event in audio_samples],
                        attempt.get("end_ms", attempt["start_ms"]),
                    ]
                    if any(
                        end - start > 1500
                        for start, end in itertools.pairwise(audio_times)
                    ) or any(
                        event.get("data", {}).get("state") != "running"
                        for event in audio_samples
                    ):
                        proof.pop("browser_audio", None)
                reviewed["proof"] = proof
                result = assess_trial(
                    reviewed,
                    measured,
                    attempt["scenario"]["proof"],
                    self.directory,
                    session_events,
                )
                if "operation_trace" in required:
                    result.executed = not any(
                        gap.startswith("operation_trace:") for gap in result.gaps
                    )
                if attempt.get("input_baseline"):
                    if result.status == "PASS" and observation is not None:
                        edit_baselines[baseline_key] = observation
                    result.check += "|baseline"
                    result.required = False
                    result.executed = False
                    result.kind = "browser input control"
                    if result.status == "FAIL":
                        result.status = "INCONCLUSIVE"
                if isinstance(action_expected, bool) and attempt.get("end_ms"):
                    try:
                        paths = validate_reference(
                            proof.get("shortcut_action", ""),
                            "shortcut_action",
                            attempt,
                            session_events,
                            self.directory,
                        )
                        action_observed = read_json(self.directory / paths[0])[
                            "action_ran"
                        ]
                    except (
                        IndexError,
                        KeyError,
                        OSError,
                        ValueError,
                        TypeError,
                        StopIteration,
                    ):
                        pass  # The proof evaluator reports an invalid or missing receipt.
                action_failed = (
                    action_observed is not None and action_observed != action_expected
                )
                if isinstance(action_expected, bool):
                    result.configuration["shortcut_action"] = {
                        "expected": action_expected,
                        "observed": action_observed,
                    }
                if action_failed:
                    result.status = "FAIL"
                    result.reason += f" Shortcut action ran={action_observed} while expected ran={action_expected}."
                result.kind = (
                    "direct exposure"
                    if direct_exposure
                    else "observable effect"
                    if leaks
                    else "action outcome"
                    if action_failed
                    else "browser protection"
                )
                result.check += f"|attempt={attempt['attempt']}"
                results.append(result)
                attempt_results.setdefault(attempt["id"], []).append(result)
            for history in attempt_results.values():
                if history[-1].status in ("PASS", "FAIL"):
                    for historical in history[:-1]:
                        if historical.status in ("INCONCLUSIVE", "UNSUPPORTED"):
                            historical.required = False
                            historical.reason += " Superseded by a completed retry; retained as historical evidence."
            for identity, trial in self.trials.items():
                if identity not in attempted:
                    results.append(
                        Result(
                            identity,
                            "INCONCLUSIVE",
                            "Required desktop trial has not been performed.",
                            "browser",
                            trial["configuration"],
                            executed=False,
                        )
                    )
            for error in self.state["errors"]:
                results.append(
                    Result("observer.transport", "INCONCLUSIVE", error, "browser")
                )
            return results

    def _visible_capture_control(
        self, attempt: dict[str, Any], events: list[dict[str, Any]]
    ) -> bool:
        """Recognize a reviewed visible-surface control on a source that can capture it."""
        configuration = attempt["configuration"]
        identity = attempt["scenario"]["id"]
        if (
            not identity.startswith("capture.")
            or identity.endswith(".stage-2")
            or configuration.get("exclusion") is not False
            or configuration.get("capture_source") not in {"monitor", "Que-if-offered"}
        ):
            return False
        try:
            validate_reference(
                attempt.get("proof", {}).get("physical_visibility", ""),
                "physical_visibility",
                attempt,
                events,
                self.directory,
            )
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            return False
        return True

    def retain_media(
        self, session: str, attempt: str | None, data: bytes, suffix: str
    ) -> dict[str, str]:
        """Retain a validated browser artifact and bind it to the originating session."""
        session = str(uuid.UUID(session))
        with self.lock:
            trial = self.state["attempts"].get(attempt) if attempt else None
            if attempt and (
                not trial or trial["session"] != session or trial.get("end_ms")
            ):
                raise ValueError("Media is outside this session's active attempt.")
            relative = f"browser/{session}-{uuid.uuid4()}.{suffix}"
            (self.directory / relative).write_bytes(data)
            if trial is not None:
                trial["evidence"].append(relative)
                self.save()
        return {"path": relative, "sha256": hashlib.sha256(data).hexdigest()}

    def _event_hash(self, event: dict[str, Any]) -> str:
        """Hash canonical event contents to detect conflicting retries after recovery."""
        return event_digest(event, self.redactions)


class ObserverServer(ThreadingHTTPServer):
    """Bind one authenticated loopback origin with no native-data read endpoint."""

    daemon_threads = True

    def __init__(
        self,
        evidence_store: EvidenceStore,
        assets: Path,
        manifest: dict[str, Any],
        isolated: bool = False,
    ) -> None:
        self.store = evidence_store
        self.assets = assets
        self.manifest = manifest
        self.isolated = isolated
        self.fixture_action: Callable[[dict[str, Any]], str] | None = None
        self.resource_action: Callable[[], str] | None = None
        self.token = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", 0), ObserverHandler)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class ObserverHandler(BaseHTTPRequestHandler):
    """Expose only explicitly allowlisted public assets and browser evidence ingestion."""

    # Keep-alive: one connection per request exhausts Windows loopback ports under probe bursts
    protocol_version = "HTTP/1.1"
    server: ObserverServer

    def handle(self) -> None:
        """Record interrupted clients without trying to write another response to a closed socket."""
        try:
            super().handle()
        except ConnectionError:
            with self.server.store.lock:
                for attempt in self.server.store.state["attempts"].values():
                    if not attempt.get("end_ms"):
                        attempt["transport_error"] = (
                            "Client disconnected before evidence acknowledgement."
                        )
                self.server.store.save()

    def do_GET(self) -> None:
        """Serve static observer assets or authenticated scenario definitions."""
        path = urlsplit(self.path).path
        hosted = bool(self.server.manifest.get("hosted_controls"))
        permission_frame = hosted and path in {
            "/permission-control",
            "/hosted_permissions.js",
        }
        if self.headers.get("Host") != urlsplit(self.server.origin).netloc and not (
            permission_frame
            and self.headers.get("Host") == f"localhost:{self.server.server_port}"
        ):
            self.send_error(403)
            return
        assets = {
            "/": ("web-detection-test.html", "text/html"),
            "/observer.js": ("stealth/observer.js", "text/javascript"),
            "/worker.js": ("stealth/worker.js", "text/javascript"),
            "/sw.js": ("stealth/sw.js", "text/javascript"),
            "/research.js": ("stealth/research.js", "text/javascript"),
            "/audio-worklet.js": ("stealth/audio-worklet.js", "text/javascript"),
            "/storage-worker.js": ("stealth/storage-worker.js", "text/javascript"),
            "/hosted_permissions.js": (
                "stealth/hosted_permissions.js",
                "text/javascript",
            ),
        }
        if path in assets:
            name, mime = assets[path]
            self._send(
                (self.server.assets / name).read_bytes(),
                mime,
                permission_frame or hosted and path == "/",
            )
        elif path == "/permission-control" and permission_frame:
            self._send(
                b'<!doctype html><meta charset="utf-8"><script defer src="/hosted_permissions.js"></script>',
                "text/html",
                True,
            )
        elif path == "/manual-catalog" and hosted:
            self._send(
                (self.server.assets / "manual_site/index.html").read_bytes(),
                "text/html",
            )
        elif path == "/api/manifest" and self._authorized():
            self._json(self.server.manifest)
        elif path == "/api/ping" and self._authorized():
            self._json(
                {
                    "wall_ms": time.time_ns() // 1_000_000,
                    "control": "owned reachable endpoint",
                }
            )
        elif (
            path == "/api/resource-action"
            and self.server.resource_action is not None
            and self._authorized()
        ):
            try:
                receipt = self.server.resource_action()
            except (OSError, ValueError, RuntimeError) as error:
                self.send_error(500, type(error).__name__)
                return
            self._json({"receipt": receipt})
        elif (
            path == "/api/fixture"
            and self.server.fixture_action is not None
            and self._authorized()
        ):
            identity = parse_qs(urlsplit(self.path).query).get("attempt", [""])[0]
            store = self.server.store
            with store.lock:
                trial = store.state["attempts"].get(identity)
                if not trial or trial.get("end_ms"):
                    self.send_error(400)
                    return
            try:
                reference = self.server.fixture_action(trial)
            except (OSError, ValueError, RuntimeError) as error:
                self.send_error(500, type(error).__name__)
                return
            self._json({"receipt": reference})
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        """Validate and durably store event batches, trial review, and sampled PNG frames."""
        if not self._authorized():
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 12 * 1024 * 1024:
                raise ValueError("Invalid payload size.")
            value = json.loads(self.rfile.read(length))
            path = urlsplit(self.path).path
            store = self.server.store
            if path == "/api/events":
                self._json({"ack": store.events(value["session"], value["events"])})
            elif path == "/api/begin":
                self._json({"attempt": store.begin(value)})
            elif path == "/api/finish":
                store.finish(value)
                self._json({"saved": True})
            elif path == "/api/review":
                store.review(value)
                self._json({"saved": True})
            elif path == "/api/frame":
                frame = base64.b64decode(value["png"], validate=True)
                if not frame.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError("Expected PNG frame.")
                if QImage.fromData(frame, "PNG").isNull():
                    raise ValueError("Undecodable PNG frame.")
                self._json(
                    store.retain_media(
                        value["session"], value.get("attempt"), frame, "png"
                    )
                )
            elif path == "/api/audio":
                clip = base64.b64decode(value["encoded"], validate=True)
                mime = value["mime"].split(";", 1)[0]
                formats = {
                    "audio/webm": ("webm", clip.startswith(b"\x1a\x45\xdf\xa3")),
                    "audio/ogg": ("ogg", clip.startswith(b"OggS")),
                    "audio/mp4": ("m4a", clip[4:8] == b"ftyp"),
                }
                suffix, valid = formats.get(mime, ("", False))
                if not valid or len(clip) > 8 * 1024 * 1024:
                    raise ValueError("Expected a bounded browser audio container.")
                self._json(
                    store.retain_media(
                        value["session"], value.get("attempt"), clip, suffix
                    )
                )
            else:
                self.send_error(404)
        except ConnectionError:
            raise
        except (KeyError, ValueError, TypeError, OSError) as error:
            # The reason phrase must be single-line Latin-1; it tells the operator what was rejected.
            reason = " ".join(f"{type(error).__name__}: {error}".split())[:300]
            self.send_error(400, reason.encode("ascii", "replace").decode())

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress URLs and evidence payloads in console logs."""

    def _authorized(self) -> bool:
        """Reject cross-origin writes, DNS rebinding, and unauthenticated requests."""
        return (
            self.headers.get("Host") == urlsplit(self.server.origin).netloc
            and self.headers.get("Origin", self.server.origin) == self.server.origin
            and secrets.compare_digest(
                self.headers.get("X-Audit-Token", ""), self.server.token
            )
        )

    def _send(self, value: bytes, mime: str, permission_fixture: bool = False) -> None:
        """Send a bounded response without caching private session state."""
        self.send_response(200)
        self.send_header("Content-Type", f"{mime}; charset=utf-8")
        self.send_header("Content-Length", str(len(value)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if permission_fixture:
            origins = f'self "{self.server.origin}" "http://localhost:{self.server.server_port}"'
            self.send_header(
                "Permissions-Policy",
                ", ".join(
                    f"{name}=({origins})"
                    for name in ("camera", "microphone", "cross-origin-isolated")
                ),
            )
        if self.server.isolated:
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
            self.send_header(
                "Cross-Origin-Resource-Policy",
                "cross-origin" if permission_fixture else "same-origin",
            )
        self.end_headers()
        self.wfile.write(value)

    def _json(self, value: Any) -> None:
        """Serialize one browser-only protocol response."""
        self._send(json.dumps(value, allow_nan=False).encode(), "application/json")
