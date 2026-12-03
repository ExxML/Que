"""Compare received calibration audio across real Que audio acquisition."""

import subprocess
from itertools import pairwise
from math import isfinite
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
from stealth.results import Result

from capture.detector import Detector
from capture.media import executable


def microphone_result(probe: dict[str, Any], states: list[dict[str, Any]]) -> Result:
    """Require a live browser microphone and calibrated acoustic tone across capture."""
    status = probe.get("status")
    if status in {"unsupported", "NotFoundError"}:
        return Result(
            "microphone",
            "UNSUPPORTED",
            "No browser microphone was available.",
            executed=False,
        )
    rows = probe.get("samples", [])
    phases = [
        [sample for sample in rows if sample.get("phase") == phase][2:]
        for phase in (80, 81, 82)
    ]
    active_track_failed = any(
        row.get("phase") == 81 and row.get("event") in {"mute", "ended"}
        for row in probe.get("events", [])
    )
    if (
        status == "live"
        and len(states) == 3
        and states[1].get("recording")
        and active_track_failed
    ):
        return Result(
            "microphone",
            "FAIL",
            "The live browser microphone muted or ended during Que recording.",
        )
    valid = all(
        len(samples) >= 6
        and all(
            all(
                type(row.get(key)) in (int, float) and isfinite(row[key])
                for key in ("time", "rms", "tone")
            )
            for row in samples
        )
        and all(0 < b["time"] - a["time"] <= 500 for a, b in pairwise(samples))
        for samples in phases
    )
    if (
        status != "live"
        or not valid
        or len(states) != 3
        or not states[1].get("recording")
    ):
        return Result(
            "microphone",
            "INCONCLUSIVE",
            "Missing a browser microphone timeline or completed Que recording action.",
        )
    levels = [
        (median(row["rms"] for row in phase), median(row["tone"] for row in phase))
        for phase in phases
    ]
    if any(levels[index][0] < 0.001 or levels[index][1] < 0.5 for index in (0, 2)):
        return Result(
            "microphone",
            "INCONCLUSIVE",
            "The selected microphone did not recover the source-matched 440 Hz control.",
        )
    baseline = (levels[0][0] + levels[2][0]) / 2
    failed = (
        any(row.get("live") is not True for row in phases[1])
        or min(row["rms"] for row in phases[1]) < baseline * 0.25
        or not baseline * 0.5 <= levels[1][0] <= baseline * 2
        or levels[1][1] < 0.5
    )
    return Result(
        "microphone",
        "FAIL" if failed else "PASS",
        "The browser microphone track changed during Que recording."
        if failed
        else "The real browser microphone recovered the control tone through Que recording.",
        configuration={
            "levels": levels,
            "source": "real browser microphone",
            "grant": "disposable profile",
        },
    )


def audio_result(
    path: Path, detector: Detector, states: list[dict[str, Any]], ffmpeg: str
) -> Result:
    """Require the received tone before, during, and after microphone/loopback capture."""
    if len(states) != 3 or not states[1].get("recording") or states[2].get("recording"):
        return Result(
            "audio",
            "INCONCLUSIVE",
            "Que audio acquisition did not start and stop successfully.",
            kind="capture",
        )
    health = states[1].get("source_health", {})
    if sorted(states[1].get("audio_sources", [])) != ["them", "you"] or any(
        health.values()
    ):
        return Result(
            "audio",
            "INCONCLUSIVE",
            "Real microphone and loopback health were not both established.",
            kind="capture",
        )
    measurements = []
    for phase in (80, 81, 82):
        observed = detector.observations.get(phase)
        if (
            observed is None
            or observed.first is None
            or observed.last is None
            or observed.last - observed.first < 2
        ):
            return Result(
                "audio",
                "INCONCLUSIVE",
                "Missing audio measurement interval in the received video timeline.",
                kind="capture",
            )
        result = subprocess.run(
            [
                executable(ffmpeg),
                "-hide_banner",
                "-v",
                "error",
                "-nostdin",
                "-i",
                str(path),
                "-ss",
                str(observed.first + 0.3),
                "-t",
                str(observed.last - observed.first - 0.6),
                "-map",
                "0:a:0",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "f32le",
                "pipe:1",
            ],
            capture_output=True,
            timeout=30,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode or len(result.stdout) < 16000 * 4:
            return Result(
                "audio",
                "INCONCLUSIVE",
                "Receiver recording has no complete shared-audio control.",
                kind="capture",
            )
        samples = np.frombuffer(result.stdout, dtype=np.float32)
        if not np.all(np.isfinite(samples)):
            return Result(
                "audio",
                "INCONCLUSIVE",
                "Invalid decoded audio samples.",
                kind="capture",
            )
        blocks = [
            samples[start : start + 1600]
            for start in range(0, len(samples) - 1599, 1600)
        ]
        energies = [float(np.sqrt(np.mean(block**2))) for block in blocks]
        spectrum = np.abs(np.fft.rfft(samples))
        frequencies = np.fft.rfftfreq(len(samples), 1 / 16000)
        tone = float(
            np.sum(spectrum[(frequencies > 425) & (frequencies < 455)] ** 2)
            / max(float(np.sum(spectrum**2)), 1e-20)
        )
        measurements.append((float(np.median(energies)), min(energies), tone))
    if any(
        item[0] < 0.001 or item[2] < 0.6 for item in (measurements[0], measurements[2])
    ):
        return Result(
            "audio",
            "INCONCLUSIVE",
            "The received 440 Hz audio control was not established before and after Que capture.",
            kind="capture",
        )
    baseline = (measurements[0][0] + measurements[2][0]) / 2
    active = measurements[1]
    failed = (
        active[1] < baseline * 0.25
        or not baseline * 0.5 <= active[0] <= baseline * 2
        or active[2] < 0.6
    )
    return Result(
        "audio",
        "FAIL" if failed else "PASS",
        "Received shared audio changed or dropped while Que captured audio."
        if failed
        else "Calibrated shared audio continued through Que microphone/loopback start and stop.",
        kind="capture",
        configuration={
            "measurements": measurements,
            "scope": "Shared-system audio continuity; no acoustic microphone-content certification.",
        },
    )
