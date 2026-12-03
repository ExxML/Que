"""Execute bounded GUI recipes using real browser and Windows accessibility controls."""

from __future__ import annotations

import importlib
import importlib.util
import json
import re
import sys
import time
from pathlib import Path
from typing import Any


def browser_steps(page: Any, steps: list[dict[str, Any]]) -> None:
    """Run accessible browser actions, requiring unambiguous selectors and bounded waits."""
    for step in steps:
        operation = step.get("action", "click")
        if operation == "wait":
            page.wait_for_timeout(min(30000, int(step.get("ms", 500))))
            continue
        locator = (
            page.locator(step["selector"])
            if "selector" in step
            else page.get_by_role(
                step.get("role", "button"), name=step["name"], exact=True
            )
        )
        if operation == "click":
            locator.click(timeout=15000)
        elif operation == "fill":
            locator.fill(str(step["text"]), timeout=15000)
        elif operation == "check":
            locator.set_checked(bool(step["checked"]), timeout=15000)
        elif operation == "expect":
            locator.wait_for(state="visible", timeout=15000)
        else:
            raise ValueError(f"Unsupported browser recipe action {operation}.")


def native_steps(
    steps: list[dict[str, Any]], process: int | None = None
) -> list[dict[str, Any]]:
    """Operate real Windows controls and retain complete picker inventories when requested."""
    desktop = importlib.import_module("pywinauto").Desktop(backend="uia")
    observations = []
    for step in steps:
        selector: dict[str, Any] = {"title_re": step["window"]}
        if process is not None:
            selector["process"] = process
        window = desktop.window(**selector)
        window.wait("visible", timeout=15)
        operation = step.get("action", "click")
        if operation == "inventory":
            controls = window.descendants()
            observations.append(
                {
                    "controls": [
                        {
                            "text": str(control.window_text()),
                            "type": str(control.element_info.control_type),
                            "automation_id": str(control.element_info.automation_id),
                            "rectangle": str(control.rectangle()),
                        }
                        for control in controls
                    ]
                }
            )
            continue
        control = (
            window.child_window(**step.get("control", {}))
            if step.get("control")
            else window
        )
        if operation == "click":
            control.wrapper_object().click_input()
        elif operation == "keys":
            control.type_keys(str(step["keys"]), with_spaces=True, pause=0.05)
        elif operation == "select":
            control.select(str(step["value"]))
        elif operation == "expect":
            control.wait("visible", timeout=15)
        elif operation == "wait":
            time.sleep(min(5, float(step.get("seconds", 0.5))))
        else:
            raise ValueError(f"Unsupported native recipe action {operation}.")
    return observations


def native_inventory(window: Any, *, notification_area: bool = False) -> dict[str, Any]:
    """Record accessible names and types from an owned picker or the Windows shell."""
    return {
        "controls": [
            {
                "text": str(control.window_text()),
                "type": str(control.element_info.control_type),
                "automation_id": str(control.element_info.automation_id),
                "notification_area": notification_area,
            }
            for control in window.descendants()
            if control.is_visible()
        ]
    }


def shell_inventory() -> list[dict[str, Any]]:
    """Sample the taskbar and the separate notification-area UIA subtree."""
    win32gui = importlib.import_module("win32gui")
    desktop = importlib.import_module("pywinauto").Desktop(backend="uia")
    taskbar = win32gui.FindWindow("Shell_TrayWnd", None)
    if not taskbar:
        return []
    tray = win32gui.FindWindowEx(taskbar, 0, "TrayNotifyWnd", None)
    primary = native_inventory(desktop.window(handle=taskbar).wrapper_object())
    if tray:
        notification = native_inventory(
            desktop.window(handle=tray).wrapper_object(), notification_area=True
        )
        for control in notification["controls"]:
            unmarked = {**control, "notification_area": False}
            if unmarked in primary["controls"]:
                primary["controls"].remove(unmarked)
        return [primary, notification]
    return [primary]


def picker_operation(
    recorder: str, surface: str, title: str | None
) -> list[dict[str, Any]]:
    """Operate only the ordinary Chromium picker owned by the unique recorder window."""
    desktop = importlib.import_module("pywinauto").Desktop(backend="uia")
    unavailable = importlib.import_module(
        "pywinauto.uia_defines"
    ).NoPatternInterfaceError
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        owners = desktop.windows(title_re=rf"^{re.escape(recorder)}(?: - .+)?$")
        if len(owners) != 1:
            time.sleep(0.15)
            continue
        window = owners[0]
        controls = [
            (control.window_text(), control.element_info.control_type, control)
            for control in window.descendants()
        ]
        cancel = [
            control
            for name, kind, control in controls
            if name == "Cancel" and kind == "Button"
        ]
        share = [
            control
            for name, kind, control in controls
            if name in {"Share", "Share with Audio"} and kind == "Button"
        ]
        if len(share) != 1 or len(cancel) != 1:
            time.sleep(0.15)
            continue
        if title is None:
            tab = [
                control
                for name, kind, control in controls
                if name == "Window" and kind == "TabItem"
            ]
            if len(tab) != 1:
                raise RuntimeError(
                    "The ordinary picker window category is unavailable."
                )
            if not tab[0].is_selected():
                tab[0].select()
                time.sleep(0.5)
            inventory = native_inventory(window)
            cancel[0].invoke()
            return [inventory]
        sources = [
            control
            for name, _, control in controls
            if name == title or surface == "window" and name.startswith(f"{title} - ")
        ]
        if len(sources) != 1:
            time.sleep(0.15)
            continue
        try:
            sources[0].select()
        except unavailable:
            window.set_focus()
            sources[0].click_input()
        audio = [
            control
            for name, kind, control in controls
            if kind == "CheckBox"
            and "audio" in name.casefold()
            and control.is_enabled()
        ]
        if len(audio) == 1 and audio[0].get_toggle_state() == 0:
            audio[0].toggle()
        if share[0].is_enabled():
            share[0].invoke()
            return []
        raise RuntimeError("The picker did not confirm the selected source.")
    raise RuntimeError(
        "The ordinary picker or its unique fixture source was unavailable."
    )


def missing_module(name: str) -> str | None:
    """Return an actionable prerequisite without importing a GUI package during preflight."""
    return (
        None
        if importlib.util.find_spec(name) is not None
        else f"Install the test dependency {name}."
    )


def dedicated_profile(value: str) -> Path:
    """Require a marked test profile instead of opening a personal browser profile."""
    path = Path(value).resolve()
    if not (path / ".que-capture-profile").is_file():
        raise ValueError(
            "Create a dedicated profile directory with a .que-capture-profile marker and sign in there first."
        )
    return path


if __name__ == "__main__":
    recorder_name, requested_surface, fixture_title = sys.argv[1:]
    print(
        json.dumps(
            picker_operation(recorder_name, requested_surface, fixture_title or None)
        )
    )
