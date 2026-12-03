"""Evaluate shell/picker inventories and foreground ownership independently of video."""

from __future__ import annotations

from collections import Counter
from typing import Any

from stealth.results import Result


def page_result(samples: list[dict[str, Any]], starts: dict[str, int]) -> Result:
    """Compare browser focus, visibility and viewport during completed fixture phases."""
    baseline = [row for row in samples if row["phase"] == 6]
    geometry = {(row["width"], row["height"]) for row in baseline}
    if (
        len(baseline) < 2
        or len(geometry) != 1
        or not all(row["focus"] and row["visible"] for row in baseline)
    ):
        return Result(
            "page-state",
            "INCONCLUSIVE",
            "Missing stable focused browser baseline.",
            "browser",
        )
    missing, changed = [], []
    unexpected_events = {
        "fullscreenchange",
        "keydown",
        "keyup",
        "beforeinput",
        "input",
        "compositionstart",
        "compositionend",
        "pointermove",
        "pointerdown",
        "pointerup",
        "wheel",
        "dragstart",
        "drop",
    }
    for phase, start in starts.items():
        rows = [
            row
            for row in samples
            if str(row["phase"]) == phase and row["received_ns"] >= start
        ]
        if sum(not row.get("event") for row in rows) < 2:
            missing.append(phase)
        if any(
            not row["focus"]
            or not row["visible"]
            or (row["width"], row["height"]) not in geometry
            or row.get("event") in unexpected_events
            for row in rows
        ):
            changed.append(phase)
    if changed:
        return Result(
            "page-state",
            "FAIL",
            f"Unexpected browser state or input appeared in phases {', '.join(changed)}.",
            "observable effect",
            gaps=missing,
        )
    if missing or not starts:
        return Result(
            "page-state",
            "INCONCLUSIVE",
            "Missing browser page samples after one or more completed actions.",
            "browser",
            gaps=missing,
        )
    return Result(
        "page-state",
        "PASS",
        "The browser reported stable focus, visibility and viewport, with no unexpected input during the staged actions.",
        "browser",
    )


def inventory_result(
    name: str,
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    positive_title: str,
) -> Result:
    """Require a visible ordinary source and compare every named and anonymous UIA entry."""

    def entries(rows: list[dict[str, Any]]) -> Counter[tuple[str, str, str]]:
        """Count entries including duplicates and anonymous controls."""
        return Counter(
            (
                str(control.get("text", "")),
                str(control.get("type", "")),
                str(control.get("automation_id", "")),
            )
            for row in rows
            for control in row.get("controls", [])
            if not (
                name == "shell"
                and control.get("notification_area")
                and not str(control.get("text", "")).strip()
                and control.get("type") == "Button"
            )
        )

    baseline, observed = entries(before), entries(after)
    exposed = [
        text
        for text, _, _ in observed
        if text.strip().casefold() in ("que", "que.exe")
        or text.strip().casefold().startswith(("que - ", "que: ", "quit que"))
    ]
    if exposed:
        return Result(
            name,
            "FAIL",
            "Que appears as an identifiable shell or share-source entry.",
            kind="capture",
        )
    if (
        not positive_title
        or not any(positive_title in text for text, _, _ in baseline)
        or not any(positive_title in text for text, _, _ in observed)
    ):
        return Result(
            name,
            "INCONCLUSIVE",
            "The ordinary fixture window is missing from the inventory; enumeration sensitivity is unverified.",
            kind="capture",
        )
    if observed != baseline:
        return Result(
            name,
            "INCONCLUSIVE",
            "The shell/picker inventory changed outside the allowed notification-area slot.",
            kind="capture",
        )
    return Result(
        name,
        "PASS",
        "The calibrated accessible inventory matched while Que ran.",
        kind="capture",
    )


def focus_result(baseline: int, actions: list[dict[str, Any]]) -> Result:
    """Reject an unobserved foreground and report any action-caused foreground transfer."""
    if baseline and any(
        action.get("ok") and action.get("foreground") not in (None, 0, baseline)
        for action in actions
    ):
        return Result(
            "focus",
            "FAIL",
            "Foreground ownership changed while operating Que's fixture surfaces.",
            kind="capture",
        )
    missing = [
        f"{action.get('command', 'runner')}:{action.get('surface') or ''}".rstrip(":")
        for action in actions
        if not action.get("ok") or not action.get("foreground")
    ]
    if not baseline or not actions or missing:
        return Result(
            "focus",
            "INCONCLUSIVE",
            "Missing foreground or completed-action observation"
            + (f" ({', '.join(missing)})." if missing else "."),
            kind="capture",
        )
    return Result(
        "focus",
        "PASS",
        "Foreground ownership stayed unchanged at the recorded action boundaries.",
        kind="capture",
    )


def pointer_result(baseline: list[int], actions: list[dict[str, Any]]) -> Result:
    """Compare native cursor position across completed actions with a parked pointer."""
    points = [action.get("cursor") for action in actions if action.get("ok")]
    missing = (
        len(points) != len(actions)
        or not points
        or any(point is None for point in points)
    )
    if baseline and any(point is not None and point != baseline for point in points):
        return Result(
            "pointer-state",
            "FAIL",
            "The native pointer moved across a completed fixture action.",
            kind="capture",
        )
    return Result(
        "pointer-state",
        "INCONCLUSIVE" if missing or not baseline else "PASS",
        "Missing native cursor observations."
        if missing or not baseline
        else "The native pointer stayed parked at action boundaries.",
        kind="capture",
    )
