"""Validate bounded action receipts against retained artifacts, never free-text claims."""

import hashlib
import itertools
import json
import math
import re
from pathlib import Path
from typing import Any

DISPLAY_AUDIO_CONTROL = "the violet penguin reads four letters"
DISPLAY_AUDIO_MARKER = "the orange robot counts nine moons"


def explicit_copy(trial: dict[str, Any], event: dict[str, Any]) -> bool:
    """Recognize only the exact plain-text payload of the requested copy action."""
    if trial["scenario"]["id"] != "boundary.clipboard":
        return False
    payload = f"QUE-AUDIT-{trial['attempt']}".encode()
    observed = event["data"]
    return bool(
        event["type"] == "clipboard-read"
        and observed.get("format") == "text/plain"
        and observed.get("bytes") == len(payload)
        and observed.get("sha256") == hashlib.sha256(payload).hexdigest()
    )


def explicit_shared_playback(identity: str, recovered: str) -> bool:
    """Allow the requested phrase in the cases that select the endpoint being shared."""
    return (
        identity in {"boundary.display-audio.stage-1", "boundary.display-audio.stage-2"}
        and recovered == DISPLAY_AUDIO_MARKER
    )


def verify_config_export(
    trial: dict[str, Any], events: list[dict[str, Any]], directory: Path
) -> tuple[str, int, str]:
    """Bind the one selected synthetic settings backup to its browser snapshot."""
    paths = validate_reference(
        trial.get("proof", {}).get("config_export", ""),
        "config_export",
        trial,
        events,
        directory,
    )
    receipt = json.loads(artifact_path(directory, paths[0]).read_text(encoding="utf-8"))
    backups = [item for item in receipt["artifacts"] if item["kind"] == "config-export"]
    if len(backups) != 1:
        raise ValueError("Retain the exact settings backup selected by the user.")
    backup = artifact_path(directory, backups[0]["path"])
    name = f"que-audit-export-{trial['attempt']}.json"
    payload = backup.read_bytes()
    data = json.loads(payload)
    if (
        backup.name != name
        or data.get("format") != "que-settings"
        or data.get("version") != 1
        or not isinstance(data.get("settings"), dict)
    ):
        raise ValueError(
            "The retained artifact is not the selected synthetic Que settings backup."
        )
    return name, len(payload), hashlib.sha256(payload).hexdigest()


def snapshot_rows(signature: str) -> list[dict[str, Any]]:
    """Parse the observer's structured snapshot without accepting malformed records."""
    rows = [json.loads(row) for row in json.loads(signature)]
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("Invalid browser snapshot rows.")
    return rows


EVENT_PROOF = {
    "browser_audio": {"audio-sample"},
    "frames": {"capture-frame"},
    "baseline": {"capture-baseline"},
    "positive_control": {"capture-positive"},
    "capture_source": {"capture-track"},
    "idle_probe": {"idle-state"},
    "pressure_probe": {"pressure-sample"},
    "eyedropper_probe": {"eyedropper-result"},
    "screen_probe": {"screen-details"},
    "worklet_probe": {"audio-quantum"},
    "gpu_probe": {"gpu-sample"},
    "storage_probe": {"storage-sample"},
    "memory_probe": {"memory-sample"},
    "service_worker_probe": {"service-worker"},
    "resource_timing_probe": {"resource"},
    "owned_endpoint_probe": {"owned-endpoint"},
    "clipboard_probe": {"clipboard-read"},
    "directory_probe": {"directory-read"},
    "camera_probe": {"saved-frame"},
}

DRAG_EVENTS = {"dragstart", "dragenter", "dragover", "dragleave", "drop", "dragend"}
POINTER_SEQUENCE = {
    "pointerenter",
    "pointerleave",
    "pointerdown",
    "pointerup",
    "pointercancel",
    "gotpointercapture",
    "lostpointercapture",
    "click",
    "wheel",
}
POINTER_BASELINE = "pointer.ordinary-routing"

FRAME_IDENTITY = (
    "decoded",
    "presented_frames",
    "mediaTime",
    "width",
    "height",
    "roi",
    "display_track",
    "calibration_epoch",
    "calibration_signature",
    "calibration_attempt",
)

EDIT_EVENTS = {
    "keydown",
    "keyup",
    "keypress",
    "beforeinput",
    "input",
    "compositionstart",
    "compositionupdate",
    "compositionend",
    "selectionchange",
}


def edit_observation(
    identity: str, events: list[dict[str, Any]]
) -> tuple[object, ...] | None:
    """Build a comparable text, selection, and trusted input sequence for an ordinary-input trial."""
    stage = identity.rsplit("-", 1)[-1]
    bounds = {
        row["type"]: row["data"]
        for row in events
        if row["type"] in {"interval-start", "interval-end"}
    }
    if set(bounds) != {"interval-start", "interval-end"} or not all(
        isinstance(bound.get("text"), str) and "editor_selection" in bound
        for bound in bounds.values()
    ):
        return None
    edits = [
        row
        for row in events
        if row["type"] in EDIT_EVENTS
        and row.get("data", {}).get("isTrusted") is True
        and row["data"].get("editor")
    ]
    kinds = {row["type"] for row in edits}
    keydowns = [row["data"] for row in edits if row["type"] == "keydown"]
    key_order = [row.get("code") for row in keydowns]
    keys = set(key_order)
    lock_states = [row.get("capsLock") for row in keydowns if row.get("code") == "KeyA"]
    start, end = bounds["interval-start"], bounds["interval-end"]
    complete = {
        "1": {"keydown", "keyup", "beforeinput", "input"} <= kinds
        and end["text"] == "audit text",
        "2": bool(keys.intersection({"ArrowLeft", "ArrowRight", "Home", "End"}))
        and "selectionchange" in kinds,
        "3": "selectionchange" in kinds
        and any(
            row["type"] == "pointerup" and row.get("data", {}).get("editor")
            for row in events
        )
        and "keydown" in kinds,
        "4": any(row["data"].get("inputType") == "insertFromPaste" for row in edits),
        "5": {"keydown", "keyup"} <= kinds
        and any(row["data"].get("ctrl") or row["data"].get("alt") for row in edits),
        "6": "input" in kinds and any(row["data"].get("altGraph") for row in edits),
        "7": {"compositionstart", "compositionupdate", "compositionend", "input"}
        <= kinds,
        # Caps Lock is Que's key: taps never reach pages, and Que turns it off at startup.
        "8": end["text"] == "aaa"
        and lock_states == [False, False, False]
        and key_order == ["KeyA", "KeyA", "KeyA"],
        "9": end["text"] == "Aa"
        and lock_states == [True, False]
        and key_order == ["KeyA", "CapsLock", "KeyA"],
    }.get(stage, False)
    signature = [
        (
            row["type"],
            *(
                row["data"].get(key)
                for key in (
                    "code",
                    "key",
                    "repeat",
                    "ctrl",
                    "alt",
                    "shift",
                    "meta",
                    "altGraph",
                    "capsLock",
                    "inputType",
                    "data",
                    "composing",
                    "editor_selection",
                )
            ),
        )
        for row in edits
    ]
    return (
        complete,
        start["text"],
        start["editor_selection"],
        end["text"],
        end["editor_selection"],
        signature,
    )


def frame_comparisons(
    trial: dict[str, Any], measured: list[dict[str, Any]]
) -> tuple[set[int], list[dict[str, Any]]]:
    """Find decoded display frames and independently valid, source-bound comparisons."""
    if not trial.get("attempt"):
        return set(), []
    start: dict[str, Any] = next(
        (row.get("data", {}) for row in measured if row["type"] == "interval-start"), {}
    )
    frames = {
        row["seq"]: row
        for row in measured
        if row["type"] == "capture-frame" and row.get("attempt") == trial["attempt"]
    }
    matched = []
    for row in measured:
        if (
            row["type"] != "capture-difference"
            or row.get("attempt") != trial["attempt"]
        ):
            continue
        data = row["data"]
        frame_seq = data.get("frame_seq")
        if type(frame_seq) is not int or (frame := frames.get(frame_seq)) is None:
            continue
        decoded = frame["data"]
        changed = data.get("changed_pixels")
        roi = decoded.get("roi")
        if (
            frame_seq < row["seq"]
            and decoded.get("callback") == "video"
            and all(
                key in decoded and decoded[key] == data.get(key)
                for key in FRAME_IDENTITY
            )
            and all(
                start.get(key) and start[key] == decoded[key]
                for key in (
                    "display_track",
                    "calibration_epoch",
                    "calibration_signature",
                )
            )
            and decoded["calibration_attempt"] == trial["attempt"]
            and data.get("calibrated") is True
            and isinstance(roi, list)
            and len(roi) == 4
            and all(type(value) is int and value >= 0 for value in roi)
            and all(
                type(decoded[key]) is int
                for key in ("width", "height", "presented_frames", "decoded")
            )
            and roi[0] + roi[2] <= decoded["width"]
            and roi[1] + roi[3] <= decoded["height"]
            and roi[2] > 0
            and roi[3] > 0
            and type(changed) is int
            and 0 <= changed <= roi[2] * roi[3]
        ):
            matched.append(row)
    return set(frames), matched


def artifact_path(directory: Path, relative: str) -> Path:
    """Resolve an evidence path inside this run, rejecting links outside its boundary."""
    path = (directory / relative).resolve()
    if not path.is_relative_to(directory.resolve()) or not path.is_file():
        raise ValueError("Evidence must be a retained file inside this run.")
    return path


def event_digest(event: dict[str, Any], redactions: tuple[str, ...] = ()) -> str:
    """Hash the original browser record independently of the server clock."""
    serialized = json.dumps(
        {key: value for key, value in event.items() if key != "received_ms"},
        sort_keys=True,
        allow_nan=False,
    )
    for secret in filter(None, redactions):
        serialized = serialized.replace(secret, "[redacted credential]")
    return hashlib.sha256(serialized.encode()).hexdigest()


def verified_timeline(
    directory: Path, session: str, checkpoint: dict[str, Any]
) -> list[dict[str, Any]]:
    """Read the acknowledged session and verify its sequence and hash chain."""
    path = artifact_path(directory, f"browser/{session}.jsonl")
    records: list[dict[str, Any]] = []
    chain = ""
    with path.open(encoding="utf-8") as handle:
        for sequence, line in enumerate(handle, 1):
            event = json.loads(line)
            if (
                event["seq"] != sequence
                or event.get("session", session) != session
                or records
                and event["wall_ms"] < records[-1]["wall_ms"]
            ):
                raise ValueError("Invalid persisted browser sequence or clock.")
            chain = hashlib.sha256((chain + event_digest(event)).encode()).hexdigest()
            records.append(event)
    if len(records) != checkpoint.get("seq") or chain != checkpoint.get("chain"):
        raise ValueError("Persisted browser evidence changed or lost events.")
    return records


def operation_established(trace: dict[str, Any], trial: dict[str, Any]) -> bool:
    """Check the exact observed action or callback against the declared inventory contract."""
    target = trial.get("scenario", {}).get("operation")
    if (
        not target
        or trace.get("schema") != 1
        or trace.get("attempt") != trial["attempt"]
        or trace.get("trial") != trial["id"]
        or trace.get("scope") not in {"isolated-fixture", "unchanged-desktop"}
    ):
        return False
    records = [
        row
        for row in trace.get("records", [])
        if row.get("identity") == target["identity"]
        and row.get("attempt") == trial["attempt"]
        and trial["start_ms"] <= row["wall_ms"] <= trial["end_ms"]
    ]
    kind = target["kind"]
    if kind == "source-line":
        return any(
            row.get("event") == "line"
            and row.get("source") == target["source"]
            and row.get("line") == target["line"]
            for row in records
        )
    if kind == "connection":
        return any(
            emitted.get("event") == "signal-emitted"
            and emitted.get("owner") == target["owner"]
            and emitted.get("signal") == target["signal"]
            and emitted.get("invocation")
            and any(
                handled.get("event") == "handler-entered"
                and handled.get("handler") == target["handler"]
                and handled.get("invocation") == emitted["invocation"]
                and emitted["wall_ms"] <= handled["wall_ms"]
                for handled in records[index + 1 :]
            )
            for index, emitted in enumerate(records)
        )
    if kind == "control":
        return any(
            row.get("event") == "control-activated"
            and row.get("signature") == target["signature"]
            and row.get("enabled") is True
            and row.get("instance")
            for row in records
        )
    if kind == "instantiated":
        return len(
            {
                row["instance"]
                for row in records
                if row.get("instance")
                and row.get("control") == target["control"]
                and row.get("event")
                == (
                    "control-activated"
                    if target["control"]["enabled"]
                    else "control-disabled"
                )
            }
        ) == int(target["count"])
    return False


def spoken_text(value: str) -> str:
    """Normalize the case and punctuation of a reviewed audio transcription."""
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def pointer_drag(events: list[dict[str, Any]]) -> tuple[bool, bool]:
    """Check for a complete trusted primary drag and premature capture loss."""
    pointer_events = [
        (event["type"], event["data"])
        for event in events
        if event["type"]
        in {
            "pointerdown",
            "gotpointercapture",
            "pointermove",
            "pointerup",
            "lostpointercapture",
            "pointercancel",
        }
        and event["data"].get("isTrusted") is True
    ]
    start = next(
        (
            index
            for index, (kind, data) in enumerate(pointer_events)
            if kind == "pointerdown"
            and data.get("editor")
            and data.get("button") == 0
            and data.get("shift") is True
            and data.get("buttons") == 1
            and type(data.get("pointer")) is int
            and all(type(data.get(axis)) in (int, float) for axis in ("x", "y"))
        ),
        None,
    )
    if start is None:
        return False, False
    origin = pointer_events[start][1]
    sequence: list[str] = []
    moved = False
    for kind, data in pointer_events[start:]:
        if data.get("pointer") != origin["pointer"]:
            continue
        if kind == "pointermove":
            moved |= (
                sequence == ["pointerdown", "gotpointercapture"]
                and data.get("editor") is True
                and data.get("captured") is True
                and data.get("buttons") == 1
                and all(type(data.get(axis)) in (int, float) for axis in ("x", "y"))
                and (data.get("x"), data.get("y")) != (origin.get("x"), origin.get("y"))
            )
            continue
        if sequence == ["pointerdown", "gotpointercapture"] and kind in {
            "lostpointercapture",
            "pointercancel",
        }:
            return False, True
        if kind == "pointerup" and (
            data.get("button") != 0 or data.get("buttons") != 0
        ):
            return False, False
        sequence.append(kind)
    return moved and sequence == [
        "pointerdown",
        "gotpointercapture",
        "pointerup",
        "lostpointercapture",
    ], False


def pointer_observation(events: list[dict[str, Any]]) -> tuple[object, ...] | None:
    """Describe trusted pointer actions without requiring identical cursor trajectories."""
    bounds = [
        row["data"]
        for row in events
        if row["type"] in {"interval-start", "interval-end"}
    ]
    if len(bounds) != 2 or any(
        not isinstance(row.get("wheelScroll"), (int, float)) for row in bounds
    ):
        return None
    rows = [
        row
        for row in events
        if row["type"] in POINTER_SEQUENCE and row["data"].get("isTrusted") is True
    ]
    complete, _ = pointer_drag(events)
    signature = tuple(
        (
            row["type"],
            *(
                row["data"].get(key)
                for key in ("target", "button", "buttons", "deltaMode")
            ),
            math.copysign(1, row["data"]["deltaY"]) if row["data"].get("deltaY") else 0,
        )
        for row in rows
    )
    return (
        complete and {"click", "wheel"} <= {row["type"] for row in rows},
        bounds[0]["wheelScroll"],
        bounds[1]["wheelScroll"] - bounds[0]["wheelScroll"],
        signature,
    )


def validate_reference(
    reference: str,
    role: str,
    trial: dict[str, Any],
    events: list[dict[str, Any]],
    directory: Path,
) -> list[str]:
    """Check a typed event reference or a hash-bound receipt and its raw artifacts.

    Args:
        reference (str): Event sequence or relative receipt path with SHA-256.
        role (str): Required evidence role.
        trial (dict[str, Any]): Exact attempted action and configuration.
        events (list[dict[str, Any]]): Session events, including calibration setup.
        directory (Path): Private run directory.

    Returns:
        list[str]: Retained supporting paths for report links.
    """
    if reference.startswith("event:"):
        sequence = int(reference.removeprefix("event:"))
        event = next(item for item in events if item["seq"] == sequence)
        if role == "drag_control":
            marker = f"QUE-CONTROL-{trial['attempt']}"
            if (
                event["type"] != "drop"
                or event.get("attempt")
                or not trial["start_ms"] - 60000
                <= event["wall_ms"]
                <= trial["start_ms"]
                or event["data"].get("isTrusted") is not True
                or event["data"].get("control_marker") != marker
                or not any(
                    prior["type"] == "dragenter"
                    and not prior.get("attempt")
                    and prior["data"].get("isTrusted") is True
                    and prior["data"].get("probe_attempt") == trial["attempt"]
                    and prior["seq"] < sequence
                    for prior in events
                )
            ):
                raise ValueError(
                    "Require a trusted external drag and recovered control marker before measurement."
                )
            return []
        if event["type"] not in EVENT_PROOF.get(role, set()):
            raise ValueError(f"Event cannot establish {role}.")
        if role not in {"baseline", "positive_control", "capture_source"} and (
            event.get("attempt") != trial["attempt"]
            or not trial["start_ms"] <= event["wall_ms"] <= trial["end_ms"]
        ):
            raise ValueError("Evidence is outside this action interval.")
        if role == "browser_audio" and event.get("data", {}).get("state") != "running":
            raise ValueError("Audio context was not running.")
        if role == "camera_probe" and event.get("data", {}).get("kind") != "camera":
            raise ValueError(
                "A display capture cannot substitute for a physical camera frame."
            )
        return []
    if not reference.startswith("receipt:"):
        raise ValueError(
            "Free text is not action evidence; use receipt:path#sha256 or event:sequence."
        )
    relative, expected = reference.removeprefix("receipt:").rsplit("#", 1)
    path = artifact_path(directory, relative)
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("Receipt hash differs from the reviewed evidence.")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if (
        receipt.get("schema") != 1
        or receipt.get("attempt") != trial["attempt"]
        or receipt.get("trial") != trial["id"]
        or role not in receipt.get("roles", [])
        or receipt.get("configuration") != trial.get("configuration", {})
        or not trial["start_ms"] <= receipt["observed_ms"] <= trial["end_ms"]
        or receipt.get("method") not in ("automated", "physical-review")
        or not receipt.get("before")
        or not receipt.get("after")
        or not receipt.get("artifacts")
        or not receipt.get("reviewer")
    ):
        raise ValueError(
            "Receipt lacks correlated action, state, configuration, artifacts, or review."
        )
    paths = [relative]
    kinds = set()
    traces = []
    for artifact in receipt["artifacts"]:
        support = artifact_path(directory, artifact["path"])
        if support == path or not support.stat().st_size:
            raise ValueError("Receipt must refer to nonempty independent raw evidence.")
        if hashlib.sha256(support.read_bytes()).hexdigest() != artifact["sha256"]:
            raise ValueError("Raw artifact changed after review.")
        kinds.add(artifact["kind"])
        paths.append(artifact["path"])
        if role == "operation_trace" and artifact["kind"] == "operation-trace":
            traces.append(json.loads(support.read_text(encoding="utf-8")))
    if role == "operation_trace" and not any(
        operation_established(trace, trial) for trace in traces
    ):
        raise ValueError(
            "Retain the exact operation in a trace from this measured attempt."
        )
    if role == "physical_visibility" and not kinds.intersection(
        {"physical-video", "physical-photo"}
    ):
        raise ValueError(
            "Capture-excluded images and native affinity do not prove physical visibility."
        )
    if role == "capture_extent":
        bounds_artifacts = [
            item for item in receipt["artifacts"] if item["kind"] == "capture-bounds"
        ]
        capture_start = next(
            event["data"]
            for event in events
            if event["type"] == "interval-start"
            and event.get("attempt") == trial["attempt"]
        )
        signature = json.loads(capture_start["calibration_signature"])
        x, y, width, height = signature["roi"]
        if len(bounds_artifacts) != 1 or "physical-video" not in kinds:
            raise ValueError(
                "Retain the physical action recording and one reviewed capture-bounds artifact."
            )
        extent = json.loads(
            artifact_path(directory, bounds_artifacts[0]["path"]).read_text(
                encoding="utf-8"
            )
        )
        if (
            extent.get("display_track") != capture_start.get("display_track")
            or extent.get("calibration_epoch") != capture_start.get("calibration_epoch")
            or not extent.get("source")
            or extent["source"]
            != (capture_start.get("capture_label") or signature.get("surface"))
            or not extent.get("rectangles")
            or any(
                len(rect) != 4
                or any(type(value) is not int for value in rect)
                or rect[0] < x
                or rect[1] < y
                or rect[2] <= 0
                or rect[3] <= 0
                or rect[0] + rect[2] > x + width
                or rect[1] + rect[3] > y + height
                for rect in extent["rectangles"]
            )
        ):
            raise ValueError(
                "The selected source and all reviewed action rectangles must fit inside the measured capture region."
            )
    if role == "shortcut_action" and (
        type(receipt.get("action_ran")) is not bool
        or not kinds.intersection({"physical-video", "operation-trace"})
    ):
        raise ValueError(
            "Retain video or a trace establishing the observed shortcut action state."
        )
    if role == "media_content":
        medium = trial["scenario"]["id"].removeprefix("boundary.").split(".")[0]
        if medium not in {"camera", "microphone", "display-audio"}:
            raise ValueError("Unknown browser media source.")
        samples = {
            kind: {
                item["path"]
                for item in receipt["artifacts"]
                if item["kind"] == f"{medium}-{kind}"
            }
            for kind in ("baseline", "control", "sample")
        }
        if (
            any(len(paths) != 1 for paths in samples.values())
            or len(set.union(*samples.values())) != 3
        ):
            raise ValueError(
                f"Retain distinct {medium} baseline, positive control and action artifacts."
            )
        control = receipt.get("control_text")
        expected_control = f"QUE-CONTROL-{trial['attempt']}"
        if medium == "display-audio" and isinstance(control, str):
            control = spoken_text(control)
            expected_control = DISPLAY_AUDIO_CONTROL
        if control != expected_control or not isinstance(
            receipt.get("recovered_text"), str
        ):
            raise ValueError(
                "Record the control marker and the content recovered from the action artifact."
            )
        if medium == "camera":
            track = None
            previous_sequence = 0
            for stage, paths_for_stage in samples.items():
                frame = next(
                    (
                        event
                        for event in events
                        if event["seq"] > previous_sequence
                        and event["type"] == "saved-frame"
                        and event["data"].get("kind") == "camera"
                        and event["data"].get("stage") == stage
                        and event["data"].get("path") in paths_for_stage
                        and event["data"].get("probe_attempt") == trial["attempt"]
                        and event["data"].get("camera_track")
                        and (track is None or event["data"]["camera_track"] == track)
                        and (
                            event.get("attempt") == trial["attempt"]
                            and trial["start_ms"]
                            <= event["data"]["captured_ms"]
                            <= trial["end_ms"]
                            if stage == "sample"
                            else not event.get("attempt")
                            and event["wall_ms"] <= trial["start_ms"]
                        )
                    ),
                    None,
                )
                if frame is None:
                    raise ValueError(
                        f"Missing attempt-bound camera {stage} from the same track."
                    )
                track, previous_sequence = frame["data"]["camera_track"], frame["seq"]
        if medium in {"microphone", "display-audio"}:
            track_key = f"{medium.replace('-', '_')}_track"
            track = None
            display = None
            if medium == "display-audio":
                start: dict[str, Any] = next(
                    (
                        event["data"]
                        for event in events
                        if event["type"] == "interval-start"
                        and event.get("attempt") == trial["attempt"]
                    ),
                    {},
                )
                track, display = start.get(track_key), start.get("display_track")
                if not track or not display or track == display:
                    raise ValueError(
                        "The interval needs an audio track paired with the shared display."
                    )
            previous_sequence = 0
            for kind, paths_for_kind in samples.items():
                recording = next(
                    (
                        event
                        for event in events
                        if event["seq"] > previous_sequence
                        and event["type"] == "saved-audio"
                        and event["data"].get("kind") == kind
                        and event["data"].get("probe_attempt") == trial["attempt"]
                        and event["data"].get("path") in paths_for_kind
                        and event["data"].get(track_key)
                        and (track is None or event["data"][track_key] == track)
                        and (
                            display is None
                            or event["data"].get("display_track") == display
                        )
                        and (
                            event.get("attempt") == trial["attempt"]
                            and trial["start_ms"]
                            <= event["data"]["started_ms"]
                            < event["data"]["captured_ms"]
                            <= trial["end_ms"]
                            if kind == "sample"
                            else not event.get("attempt")
                            and event["wall_ms"] <= trial["start_ms"]
                        )
                    ),
                    None,
                )
                if recording is None:
                    raise ValueError(
                        f"Retain the browser's attempt-bound {medium} {kind} recording from the same track."
                    )
                if display:
                    data = recording["data"]
                    if kind == "baseline":
                        streams = [
                            {
                                event["data"]["stream"]
                                for event in events
                                if event["type"] == "capture-track"
                                and event["data"].get("stream")
                                and event["data"].get("kind") == track_kind
                                and event["data"].get("id") == track_id
                                and event["wall_ms"] <= data["started_ms"]
                            }
                            for track_kind, track_id in (
                                ("audio", track),
                                ("video", display),
                            )
                        ]
                        if not streams[0] & streams[1]:
                            raise ValueError(
                                "The audio and video tracks must come from the same display stream."
                            )
                    if not data["started_ms"] < data["captured_ms"] <= recording[
                        "wall_ms"
                    ] or not any(
                        item["path"] == data["path"]
                        and item["sha256"] == data.get("sha256")
                        for item in receipt["artifacts"]
                    ):
                        raise ValueError(
                            f"Retain the original {kind} recording from the registered display stream."
                        )
                track = recording["data"][track_key]
                previous_sequence = recording["seq"]
    if role.endswith("transcript") and "transcript" not in kinds:
        raise ValueError(
            "Require actual transcript evidence, not the recording indicator."
        )
    if role == "physical_configuration":
        if (
            not kinds.intersection({"physical-video", "physical-photo"})
            or "native-display-snapshot" not in kinds
        ):
            raise ValueError(
                "Require physical configuration evidence and a native display snapshot."
            )
        snapshots = [
            item
            for item in receipt["artifacts"]
            if item["kind"] == "native-display-snapshot"
        ]
        snapshot = json.loads(
            artifact_path(directory, snapshots[-1]["path"]).read_text(encoding="utf-8")
        )
        monitors = snapshot["monitors"]
        configuration = trial.get("configuration", {})
        display = configuration.get("display")
        if display == "single-100" and (
            len(monitors) != 1 or monitors[0].get("dpi") != [96, 96]
        ):
            raise ValueError(
                "Native display snapshot does not establish single-monitor 100% scaling."
            )
        if display == "dual-100-150-secondary-left" and (
            len(monitors) != 2
            or sorted(monitor.get("dpi", [0])[0] for monitor in monitors) != [96, 144]
            or not any(
                not monitor["Flags"] & 1 and monitor["Monitor"][0] < 0
                for monitor in monitors
            )
        ):
            raise ValueError(
                "Native snapshot does not establish the required left-secondary mixed-DPI layout."
            )
        if abs(snapshot["time_ns"] // 1_000_000 - receipt["observed_ms"]) > 60000:
            raise ValueError(
                "Display snapshot is more than 60 seconds from the observed configuration."
            )
    return paths


def review_proof(
    trial: dict[str, Any],
    events: list[dict[str, Any]],
    requirements: list[str],
    directory: Path | None,
) -> tuple[list[str], list[str]]:
    """Return proof gaps and verified links while retaining independent observations."""
    if directory is None:
        return ["artifact verification directory"], []
    errors = []
    paths = []
    references = {**trial.get("proof", {}), "completion": trial.get("completion", "")}
    for role in [*requirements, "completion"]:
        try:
            paths.extend(
                validate_reference(
                    references.get(role, ""), role, trial, events, directory
                )
            )
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            StopIteration,
            AttributeError,
        ) as error:
            errors.append(f"{role}: {error}")
    return errors, paths


def observation_errors(
    trial: dict[str, Any],
    measured: list[dict[str, Any]],
    events: list[dict[str, Any]],
    directory: Path | None,
) -> list[str]:
    """Require actual probe output and source-matched calibration independently of receipts."""
    errors = []
    roles = trial.get("scenario", {}).get("proof", [])
    permissions = {
        "clipboard_probe": "clipboard-read",
        "camera_probe": "camera",
        "browser_audio": "microphone",
    }
    for role, permission in permissions.items():
        if role in roles and any(
            event["type"] == "permission-change"
            and event["data"].get("name") == permission
            and event["data"].get("state") != "granted"
            for event in measured
        ):
            errors.append(f"uninterrupted {permission} grant")
    for kind in ("clipboard", "directory"):
        if f"{kind}_probe" not in roles:
            continue
        snapshots = [
            event
            for event in events
            if event["type"] == f"{kind}-snapshot"
            and event.get("data", {}).get("probe_attempt") == trial["attempt"]
        ]
        setup_reads = [
            event["data"]
            for event in snapshots
            if not event.get("attempt") and event["wall_ms"] <= trial["start_ms"]
        ]
        samples_read = [event["data"] for event in measured if event in snapshots]
        if (
            len(setup_reads) < 3
            or not setup_reads[0].get("signature")
            or setup_reads[0].get("control")
            or (
                not any(item.get("control") for item in setup_reads[1:-1])
                or setup_reads[-1].get("control")
                or setup_reads[-1].get("signature") != setup_reads[0]["signature"]
            )
        ):
            errors.append(
                f"{kind} baseline, recovered positive control and restored baseline"
            )
        if not samples_read:
            errors.append(f"complete measured {kind} snapshot")
        elif kind == "clipboard" and trial["scenario"]["id"] == "boundary.clipboard":
            try:
                copies = [snapshot_rows(item["signature"]) for item in samples_read]
                payload = f"QUE-AUDIT-{trial['attempt']}".encode()
                expected = {
                    "format": "text/plain",
                    "bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
                if [expected] not in copies or any(
                    copy != [expected]
                    and item["signature"] != setup_reads[0]["signature"]
                    for copy, item in zip(copies, samples_read, strict=True)
                ):
                    raise ValueError(
                        "The clipboard snapshot did not match the requested payload."
                    )
            except (ValueError, TypeError, KeyError, IndexError):
                errors.append(
                    "only the exact requested clipboard payload after copying"
                )
        elif (
            kind == "directory" and trial["scenario"]["id"] == "config.transfer.stage-1"
        ):
            try:
                if directory is None:
                    raise ValueError("Missing settings export artifact.")
                name, size, fingerprint = verify_config_export(trial, events, directory)
                baseline = snapshot_rows(setup_reads[0]["signature"])
                found = False
                for item in samples_read:
                    rows = snapshot_rows(item["signature"])
                    if rows == baseline:
                        continue
                    unchanged = [row for row in rows if row.get("name") != name]
                    added = [row for row in rows if row.get("name") == name]
                    if (
                        unchanged != baseline
                        or len(added) != 1
                        or any(
                            added[0].get(key) != expected
                            for key, expected in {
                                "bytes": size,
                                "hashed_bytes": size,
                                "sha256": fingerprint,
                            }.items()
                        )
                    ):
                        raise ValueError(
                            "The granted directory contains an unexpected change."
                        )
                    found = True
                if not found:
                    raise ValueError("The browser did not read the selected export.")
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                StopIteration,
            ):
                errors.append(
                    "exact settings backup at the selected path and unchanged neighboring files"
                )
        elif setup_reads and any(
            item.get("signature") != setup_reads[0].get("signature")
            for item in samples_read
        ):
            errors.append(f"unchanged {kind} baseline (unattributed content change)")
    for event in measured:
        if event["type"] != "saved-frame":
            continue
        try:
            if directory is None:
                raise ValueError("No artifact directory.")
            artifact = event["data"]
            path = artifact_path(directory, artifact["path"])
            if hashlib.sha256(path.read_bytes()).hexdigest() != artifact["sha256"]:
                raise ValueError("Frame hash changed.")
        except (OSError, ValueError, KeyError, TypeError):
            errors.append("retained and unmodified action frame artifacts")
    for role, kinds in EVENT_PROOF.items():
        if (
            role in roles
            and role not in {"baseline", "positive_control", "capture_source"}
            and not any(event["type"] in kinds for event in measured)
        ):
            errors.append(f"actual {role} samples")
    if {"service_worker_probe", "resource_timing_probe", "owned_endpoint_probe"} <= set(
        roles
    ):
        responses = {
            event["data"].get("url")
            for event in measured
            if event["type"] == "owned-endpoint"
            and event["data"].get("control") == "owned reachable endpoint"
        }
        intercepted = {
            event["data"].get("url")
            for event in measured
            if event["type"] == "service-worker"
            and event["data"].get("type") == "owned-fetch"
        }
        timed = {
            event["data"].get("name")
            for event in measured
            if event["type"] == "resource"
            and event["data"].get("initiatorType") == "fetch"
        }
        if not (responses & intercepted & timed) - {None, ""}:
            errors.append(
                "same owned request observed by the endpoint, service worker and resource timing"
            )
    if "browser_audio" in roles:
        samples = [
            event["data"] for event in measured if event["type"] == "audio-sample"
        ]
        audio_starts = [
            event["data"].get("microphone_track")
            for event in measured
            if event["type"] == "interval-start"
        ]
        if (
            len(samples) < 3
            or any(
                not row.get("track")
                or audio_starts
                and audio_starts[0] is not None
                and row["track"] != audio_starts[0]
                or row.get("live") is not True
                or row.get("muted") is not False
                or row.get("state") != "running"
                or not isinstance(row.get("rms"), (int, float))
                or not isinstance(row.get("contextTime"), (int, float))
                for row in samples
            )
            or any(
                left["track"] != right["track"]
                or right["contextTime"] <= left["contextTime"]
                for left, right in itertools.pairwise(samples)
            )
        ):
            errors.append(
                "advancing live audio samples from one unmuted microphone track"
            )
    starts = [event for event in measured if event["type"] == "interval-start"]
    if starts:
        data = starts[0].get("data", {})
        identity = trial.get("scenario", {}).get("id", "")
        declared = trial.get("configuration", {})
        observed = data.get("configuration", {})
        if any(
            str(observed.get(key)).lower() != str(value).lower()
            for key, value in declared.items()
        ):
            errors.append("matching observed configuration")
        ua = data.get("userAgent", "")
        browser = declared.get("browser")
        if browser and not {
            "chrome": "Chrome/" in ua and "Edg/" not in ua,
            "edge": "Edg/" in ua,
            "firefox": "Firefox/" in ua,
        }.get(browser, False):
            errors.append("selected browser matching actual user agent")
        fullscreen = {"DOM-fullscreen": "HTML", "fullscreen-video": "capture-video"}
        target = fullscreen.get(declared.get("window_mode", ""))
        if target and data.get("fullscreen") != target:
            errors.append("actual requested browser fullscreen element")
        if identity in {
            "fullscreen.transitions.stage-3",
            "fullscreen.transitions.stage-5",
        }:
            element = "HTML" if identity.endswith("-3") else "capture-video"
            if not any(
                row["type"] == "fullscreen-enter"
                and row["data"].get("element") == element
                for row in measured
            ):
                errors.append("observed entry into the requested fullscreen element")
        if identity in {
            "fullscreen.transitions.stage-4",
            "fullscreen.transitions.stage-6",
        }:
            element = "HTML" if identity.endswith("-4") else "capture-video"
            if (
                data.get("fullscreen") != element
                or sum(row["type"] == "fullscreen-exit" for row in measured) != 1
            ):
                errors.append("observed exit from the requested fullscreen element")
        if identity == "pointer.locks.stage-1" and (
            not data.get("pointerLock")
            or not any(
                row["type"] == "pointermove"
                and row["data"].get("isTrusted") is True
                and row["data"].get("locked") is True
                and (row["data"].get("movementX") or row["data"].get("movementY"))
                for row in measured
            )
        ):
            errors.append("trusted relative pointer movement while locked")
        if identity == "pointer.locks.stage-2" and not data.get("keyboardLock"):
            errors.append("successful browser keyboard-lock request")
    if "idle_probe" in roles:
        samples = [
            event.get("data", {}) for event in measured if event["type"] == "idle-state"
        ]
        if (
            trial.get("end_ms", 0) - trial.get("start_ms", 0) < 65000
            or not samples
            or not any(item.get("user") == "idle" for item in samples)
            or any(item.get("user") not in ("active", "idle") for item in samples)
        ):
            errors.append(
                "at least 65 seconds of valid observations including a system-idle baseline"
            )
    if (
        "pressure_probe" in roles
        and sum(event["type"] == "pressure-sample" for event in measured) < 2
    ):
        errors.append(
            "multiple actual pressure samples; API availability is insufficient"
        )
    for role, event_type in (
        ("worklet_probe", "audio-quantum"),
        ("storage_probe", "storage-sample"),
        ("memory_probe", "memory-sample"),
        ("gpu_probe", "gpu-sample"),
    ):
        samples = [event for event in measured if event["type"] == event_type]
        if role in roles and (
            len(samples) < 3
            or role == "worklet_probe"
            and any(
                event.get("data", {}).get("state") != "running"
                or not event.get("data", {}).get("samples")
                for event in samples
            )
        ):
            errors.append(f"continuous live {role} output")
    if "camera_probe" in roles and not any(
        event["type"] == "saved-frame" and event.get("data", {}).get("kind") == "camera"
        for event in measured
    ):
        errors.append("retained actual camera frame, not a display capture")
    if "frames" not in roles or not starts:
        return errors
    epoch = starts[0].get("data", {}).get("calibration_epoch")
    track = starts[0].get("data", {}).get("display_track")
    signature = starts[0].get("data", {}).get("calibration_signature")
    setup = [
        event
        for event in events
        if event["wall_ms"] <= trial["start_ms"]
        and event.get("data", {}).get("calibration_epoch") == epoch
        and event.get("data", {}).get("calibration_attempt") == trial.get("attempt")
        and not event.get("attempt")
    ]
    baselines = [
        event
        for event in setup
        if event["type"] == "capture-baseline"
        and event["data"].get("display_track") == track
        and event["data"].get("signature") == signature
    ]
    if not track or not signature or not baselines:
        errors.append("baseline from the measured display track")
    if not epoch or any(
        not any(event["type"] == kind for event in setup)
        for kind in ("capture-baseline", "capture-positive", "capture-calibration")
    ):
        errors.append(
            "retained source-matched baseline, positive and restored negative calibration"
        )
    positive = [event for event in setup if event["type"] == "capture-positive"]
    negative = [event for event in setup if event["type"] == "capture-calibration"]
    if (
        not positive
        or not baselines
        or not positive[-1]["data"].get("positive")
        or positive[-1]["data"].get("control_pixels", 0) < 16
        or not negative
        or not negative[-1]["data"].get("calibrated")
        or negative[-1]["data"].get("stable_frames", 0) < 10
        or not baselines[-1]["seq"] < positive[-1]["seq"] < negative[-1]["seq"]
    ):
        errors.append("effective positive control and ten unchanged negative frames")
    actual_source = starts[0].get("data", {}).get("capture", {}).get("displaySurface")
    requested = trial.get("configuration", {}).get("capture_source")
    if requested == "Que-if-offered":
        requested = "window"
    if requested not in (None, "none") and actual_source != requested:
        errors.append("actual displaySurface matching requested source")
    if actual_source == "monitor" and (
        not positive or positive[-1]["data"].get("control") != "native"
    ):
        errors.append("native positive control for monitor capture")
    frames = [event for event in measured if event["type"] == "capture-frame"]
    frame_ids, comparisons = frame_comparisons(trial, measured)
    if (
        not frame_ids
        or [event["data"]["frame_seq"] for event in comparisons] != sorted(frame_ids)
        or sum(event["type"] == "capture-difference" for event in measured)
        != len(frame_ids)
    ):
        errors.append("one calibrated pixel comparison for each decoded display frame")
    if any(
        event.get("data", {}).get("calibration_epoch") != epoch
        or event.get("data", {}).get("display_track") != track
        or event.get("data", {}).get("calibration_signature") != signature
        or event.get("data", {}).get("callback") != "video"
        for event in frames
    ) or any(
        event["type"]
        in {"capture-replaced", "capture-ended", "capture-mute", "media-stopped"}
        for event in measured
    ):
        errors.append("continuous decoded-frame callbacks in one calibration epoch")
    samples = [event["data"] for event in frames]
    if (
        not samples
        or any(
            type(item.get("presented_frames")) is not int
            or not isinstance(item.get("mediaTime"), (float, int))
            for item in samples
        )
        or any(
            later["presented_frames"] != earlier["presented_frames"] + 1
            or later["mediaTime"] <= earlier["mediaTime"]
            or (later.get("width"), later.get("height"))
            != (earlier.get("width"), earlier.get("height"))
            for earlier, later in itertools.pairwise(samples)
        )
    ):
        errors.append("consecutive distinct display frames at stable dimensions")
    for kind in ("baseline", "positive-control", "restored-negative-control"):
        saved = [
            event
            for event in setup
            if event["type"] == "saved-frame" and event["data"].get("kind") == kind
        ]
        if (
            not saved
            or saved[-1]["data"].get("display_track") != track
            or directory is None
        ):
            errors.append(f"retained {kind} image")
            continue
        try:
            artifact = saved[-1]["data"]
            path = artifact_path(directory, artifact["path"])
            if hashlib.sha256(path.read_bytes()).hexdigest() != artifact["sha256"]:
                errors.append(f"uncorrupted {kind} image")
        except (OSError, ValueError, KeyError):
            errors.append(f"readable {kind} image")
    if not any(
        event["type"] == "saved-frame"
        and event["data"].get("kind") in {"display", "changed-display"}
        and track
        and event["data"].get("display_track") == track
        and epoch
        and event["data"].get("calibration_epoch") == epoch
        and any(
            all(
                event["data"].get(key) == comparison["data"][key]
                for key in (*FRAME_IDENTITY, "frame_seq")
            )
            for comparison in comparisons
        )
        and event.get("attempt") == trial.get("attempt")
        and trial["start_ms"]
        <= event["data"].get("captured_ms", -1)
        <= trial.get("end_ms", -1)
        for event in measured
    ):
        errors.append(
            "retained display frame from this attempt, track and calibration epoch"
        )
    if "physical_configuration" in roles:
        saved_changes = {
            event["data"].get("frame_seq")
            for event in measured
            if event["type"] == "saved-frame"
            and event["data"].get("kind") == "changed-display"
            and event["data"].get("display_track") == track
            and event["data"].get("calibration_epoch") == epoch
        }
        if any(
            row["data"]["changed_pixels"]
            and row["data"]["frame_seq"] not in saved_changes
            for row in comparisons
        ):
            errors.append("retained images for changed display frames")
    return errors
