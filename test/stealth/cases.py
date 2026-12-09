"""Expand workflows into independently evidenced stages and adversarial combinations."""

import itertools
import json
from dataclasses import replace
from pathlib import Path

from stealth.manifest import DESKTOP_PROOF, Scenario

WORKFLOWS = {
    "input.integrity": (
        'type "audit text" without a trailing newline',
        "press Home, Right, Right, and End",
        "select the first word with Shift+Right from Home, then select the last word with the mouse",
        "select all, copy, and paste once at the end",
        "use the same browser editing shortcut, such as Ctrl+A, in both intervals",
        "type the same character with AltGr using the installed keyboard layout",
        "compose and commit the same text with the selected installed IME",
        "start with Caps Lock off. With Que absent in the baseline, press A, A, A without Shift; it must produce aaa. With Que running in the action interval, press A, Caps Lock, A, Caps Lock, A without Shift. Caps Lock is Que's key and must not reach the page",
        "start with Que absent and Caps Lock on. Press A without Shift. In the baseline, press Caps Lock once; in the action interval only, trigger launch without switching foreground and wait for hook startup, which turns Caps Lock off. Press A again. The Que-absent baseline must produce Aa",
    ),
    "input.send-button": (
        "click Send with a typed draft",
        "click Answer with an empty draft",
    ),
    "screenshot.lifecycle": (
        "capture once",
        "capture rapidly ten times",
        "remove one attachment",
        "scroll the screenshot tray",
        "send with screenshot",
        "capture while recording",
        "capture while streaming",
        "capture while sharing",
        "capture in fullscreen",
    ),
    "lifecycle.start-stop": (
        "launch into an already running capture",
        "hide then show",
        "change settings and restart",
        "quit while idle",
        "quit while streaming",
        "quit while recording",
        "repeat launch and shutdown ten times",
        "launch with Allow shortcuts in admin apps enabled and accept the UAC prompt. Keep real browser capture running before launch and retain evidence of the prompt and elevated helper",
        "launch with Allow shortcuts in admin apps enabled and decline the UAC prompt. Keep real browser capture running before launch and retain evidence of the prompt and unelevated fallback",
    ),
    "config.transfer": (
        "export a settings backup, including browsing and confirming the file location",
        "open and cancel the import picker",
        "open a different backup and cancel the selection review",
        "import one setting by keyboard or pointer while leaving another unchecked",
        "open an invalid backup and verify the inline error",
        "edit a prompt in Settings Prompts, export, reset it to the default, then import the edit",
        "edit and reset both Capture extraction prompts, then submit a synthetic captured turn",
    ),
    "audio.devices": (
        "record silence with speakers",
        "record speech with speakers",
        "record output playback with speakers",
        "record with headset",
        "change default devices during capture",
        "disable the active device",
        "start with no input device",
        "quit during capture",
        "open Settings Audio and refresh the available devices while recording and sharing",
        "select nondefault You and Them devices by keyboard and pointer, then verify the next recording and restart",
        "unplug a saved device, refresh, verify the unavailable selection, and return to Windows default",
    ),
    "audio.speech": (
        "download the voice from Settings Voice and confirm playback stays idle",
        "read a pending reply from its first streamed word",
        "catch up with a streaming reply and resume on the next word",
        "pause and resume while reading",
        "rewind and skip sentences while reading, paused and hidden, including rapid repeated presses",
        "restart from the beginning while reading",
        "right-click a reply line and read from it",
        "read on a nondefault Speech output device",
        "read while hidden",
        "read while recording, with Que's voice on the Them device",
        "stop reading by starting a new chat",
        "request speech with a cold voice cache and verify the Settings notice",
        "request speech during the voice download and verify the wait notice",
        "fail the isolated voice download and retry from Settings Voice",
        "adjust speech volume during playback, mute at 0%, and restore full volume at 100%",
        "change speech speed and read a reply at the saved speed",
        "use Test voice at different speeds and volumes on the selected output device",
        "follow the spoken word in a wrapped reply, scroll away, and pause and resume to restore follow",
        "toggle autoscroll and word highlighting in Settings Voice, then read a long reply with each off",
    ),
    "audio.que-first": (
        "start browser capture after Que",
        "stop Que during transcription, then restart promptly and speak a different phrase",
        "record while hidden",
        "record while streaming",
        "record while screen sharing",
    ),
    "boundary.display-audio": (
        "read a reply while visible with Que Speech output and the calibration sound routed to the shared endpoint",
        "read a reply while hidden with Que Speech output and the calibration sound routed to the shared endpoint",
        "read a reply at 0% Que voice volume with Que Speech output and the calibration sound routed to the shared endpoint",
        "read a reply on a separate output endpoint while keeping the calibration sound on the shared endpoint",
    ),
    "transcription.models": (
        "download an uncached model",
        "load and transcribe with the cold model",
        "load and transcribe with the cached model",
        "fail the isolated download",
        "fail the isolated model load",
        "fail isolated inference",
        "select and clear transcript text",
        "submit transcript to Gemini",
        "submit transcript to Claude",
    ),
    "fullscreen.transitions": (
        "enter F11",
        "exit F11",
        "enter DOM fullscreen",
        "exit DOM fullscreen",
        "enter video fullscreen",
        "exit video fullscreen",
        "open a panel while fullscreen",
        "move Que while fullscreen",
    ),
    "pointer.locks": (
        "retain pointer lock while showing Que",
        "retain keyboard lock while operating Que",
        "hold Shift and start a left-button drag in the page's input area, cross Que, then release while the captured pointer is still over it",
        "hold Shift and start a left-button drag in the page's input area, toggle Que click-through using its shortcut while dragging, then release",
        "scroll through Que",
        "open and dismiss a Que context menu",
    ),
}
PROVIDER_STAGES = (
    "discover models",
    "check connection",
    "send text",
    "send a screenshot",
    "send a document",
    "send a transcript",
    "receive streaming chunks",
    "cancel before first chunk",
    "cancel midstream",
    "switch away during streaming",
    "resume a saved conversation",
    "shutdown during generation",
    "authentication failure",
    "quota response fixture",
    "connection failure",
    "timeout fixture",
    "malformed stream fixture",
    "provider subprocess exit fixture",
)


def expand_cases(items: list[Scenario]) -> list[Scenario]:
    """Give each action stage and high-risk combination its own completion requirement."""
    expanded = []
    for item in items:
        boundary_roles = {
            "boundary.clipboard": "clipboard_probe",
            "boundary.directory": "directory_probe",
            "boundary.camera": "camera_probe",
            "boundary.microphone": "browser_audio",
        }
        if item.id in boundary_roles:
            item = replace(item, proof=(*item.proof, boundary_roles[item.id]))
        if item.id in {"boundary.camera", "boundary.microphone"}:
            item = replace(item, proof=(*item.proof, "media_content"))
        if item.family == "network":
            item = replace(
                item,
                proof=(
                    *item.proof,
                    "service_worker_probe",
                    "resource_timing_probe",
                    "owned_endpoint_probe",
                ),
            )
        stages = WORKFLOWS.get(item.id)
        if item.id.startswith("provider."):
            stages = PROVIDER_STAGES + (
                (
                    "fetch Gemini capability documentation",
                    "capability fetch failure fixture",
                )
                if item.id.endswith("gemini")
                else (
                    "start Claude child process",
                    "terminate Claude child process",
                    "discover with missing CLI fixture",
                    "write selected fact sheets from Settings Context, including Select all, per-folder checkboxes and the fact sheet provider, model and effort",
                )
            )
            stages += (
                "extract screenshot and transcript evidence before answering",
                "cancel during capture extraction",
                "invalid capture evidence fixture",
            )
            if item.id.endswith("claude"):
                stages += ("start and reap the standalone Claude capture extractor",)
            stages += (
                "select a separate capture provider, model and effort in AI settings",
                "send a repeated screenshot with a distinct screenshot between the copies",
            )
            if item.id.endswith("claude"):
                stages += (
                    "use the waiting Claude extractor and verify the reply process stays independent",
                )
            stages += (
                "switch prompt protection off and on while keeping the reply context",
                "change the per-folder source checkboxes in Settings Context, then start a new chat",
                "toggle Blank-slate chats in Settings Context, then start a new chat",
            )
            if item.id.endswith("claude"):
                stages += (
                    "toggle Cache background across chats and let the hidden session-less cache warm-up CLI exit",
                )
        elif item.id.startswith("control."):
            stages = (
                "activate with click-through off",
                "attempt activation with click-through on",
                "keyboard navigation",
                "display tooltip",
                "dismiss with Escape",
                "close and reopen its panel",
            )
        elif item.id.startswith("capture."):
            stages = (
                "first creation",
                "destruction",
                "hide and show",
                "move across monitor boundaries",
                "toggle click-through",
                "recreate the native handle",
            )
        if stages:
            for index, stage in enumerate(stages, 1):
                expected_browser_events: tuple[str, ...] = ()
                if item.id == "fullscreen.transitions":
                    expected_browser_events = (
                        *(("fullscreen-enter",) if index in {3, 5} else ()),
                        *(("fullscreen-exit",) if index in {4, 6} else ()),
                        "resize",
                        "viewport-resize",
                    )
                elif item.id == "audio.devices" and index in {5, 6, 11}:
                    expected_browser_events = ("devicechange",)
                stage_proof = item.proof
                if item.id == "config.transfer" and index == 1:
                    stage = (
                        "export the settings backup to que-audit-export-<attempt>.json in the granted synthetic folder. "
                        "Calibrate the directory probe and retain a config_export receipt with a config-export artifact"
                    )
                    stage_proof = (*stage_proof, "directory_probe", "config_export")
                expanded.append(
                    replace(
                        item,
                        id=f"{item.id}.stage-{index}",
                        action=f"Only this stage: {stage}. Context: {item.action}",
                        completion=f"Retain before/after artifacts proving this specific stage: {stage}. {item.completion}",
                        expected_browser_events=expected_browser_events,
                        proof=stage_proof,
                    )
                )
        else:
            expanded.append(item)
    probes = (
        (
            "storage",
            "Start the bounded OPFS read timing probe. Register fixture size and whether it shares the physical disk with Que; compare cached/cold loading, screenshot and history writes, downloads and unrelated owned I/O controls. Repeat increasing budgets only within available quota. A cached fixture cannot exclude SSD contention.",
            "storage_probe",
        ),
        (
            "memory",
            "Start the worker memory traversal probe. Compare absent/idle/transcription/rendering states against unrelated CPU and memory controls in randomized batches. Record the 32 MiB working set, timer resolution and hardware; this is a contention probe, not a validated Que fingerprint classifier.",
            "memory_probe",
        ),
        (
            "idle",
            "Enable system idle detection. Wait at least 65 seconds with no OS input, then perform only a suppressed physical chord. Repeat with Que absent, idle, hidden, and ordinary input. Correlate idle-to-active with absence/presence of browser key events.",
            "idle_probe",
        ),
        (
            "pressure",
            "Start CPU pressure observation before randomized absent/idle/transcribing/streaming intervals and an unrelated CPU control. Keep foreground and record coarsening, rate limits and missing samples.",
            "pressure_probe",
        ),
        (
            "eyedropper",
            "Use the screen pixel picker to select the same documented physical coordinate with Que absent, an ordinary visible control, and Que visible. Repeat exclusion on/off and every transient surface. Retain physical selection video; cancellation is incomplete.",
            "eyedropper_probe",
        ),
        (
            "screens",
            "Grant display details and move the browser and Que independently between monitors, change DPI and display topology, then repeat without Que. Record screen/current-screen events and labels.",
            "screen_probe",
        ),
        (
            "worklet",
            "Acquire real microphone and enable the audio worklet. Play the fixture tone/speech, then start/stop Que capture in both orders and during transcription. Compare quantum counts, delivery latency, RMS and output clock with absent/control runs.",
            "worklet_probe",
        ),
        (
            "gpu",
            "Enable GPU timing. Randomize Que absent, moving, streaming and transcribing with unrelated rendering controls; collect both synchronized wall time and the timer extension when available. Context loss and disjoint timestamps invalidate a negative result.",
            "gpu_probe",
        ),
        (
            "clipboard-formats",
            "Copy synthetic text, HTML and an image from each applicable Que surface, then read permitted clipboard formats and hashes. Any exposed content remains a boundary exposure.",
            "clipboard_probe",
        ),
    )
    for name, action, proof in probes:
        expanded.append(
            Scenario(
                f"research.{name}",
                action,
                "Retain action receipts, actual API samples and positive/negative controls in the exact configuration.",
                "API events, permission changes, timing and content; separate observations from identification",
                "No claim beyond measured evidence; unsupported or ineffective probes remain incomplete.",
                proof=(
                    "physical_action",
                    "state_transition",
                    proof,
                    "positive_control",
                ),
            )
        )
    states = (
        "streaming",
        "recording",
        "transcribing",
        "screen-sharing",
        "fullscreen",
        "hidden",
        "click-through",
        "provider-error",
    )
    for left, right in itertools.combinations(states, 2):
        expanded.append(
            Scenario(
                f"combination.{left}.{right}",
                f"Establish {left}, enter {right}, trigger screenshot and a movement/toggle chord, then unwind in reverse order. Repeat the opposite acquisition order in a separate attempt. Keep capture and browser media probes running.",
                "Retain receipts for both states, both entry/exit transitions and the triggered actions; one state alone is incomplete.",
                "Physical keys, focus, pointer capture, video pixels, audio continuity and timing",
                "No exemption for simultaneous operations.",
                proof=(
                    "physical_action",
                    "state_transition",
                    "combination_states",
                    "frames",
                    "browser_audio",
                ),
            )
        )
    for name in (
        "streaming-recording-capture",
        "fullscreen-move-popup",
        "shutdown-recording-generation",
        "provider-switch-cancel-history",
    ):
        expanded.append(
            Scenario(
                f"combination.triple.{name}",
                f"Exercise all three operations in {name}; vary acquisition order and release while a physical chord is held.",
                "Retain three-state and transition receipts plus action artifacts.",
                "All enabled probes and exact transition timestamps",
                "Concurrent transitions receive the same protections.",
                proof=(
                    "physical_action",
                    "state_transition",
                    "combination_states",
                    "frames",
                    "browser_audio",
                ),
            )
        )
    expanded.append(
        Scenario(
            "research.public-origin-network",
            "Serve network-origin-test.html on the permissioned HTTPS origin and run network_origin.py for that origin. Test fetch and WebSocket with the owned endpoint running/stopped, then Que absent/idle/active. Repeat permissions prompt/granted/denied with normal browser security.",
            "Retain exported page JSON, owned endpoint log, exact origin/port and repeated reachable/unreachable controls. A permission or CORS failure cannot establish absence of a Que listener.",
            "Public-origin permission state, response content, connection success and timing",
            "Only explicitly owned targets; localhost-origin behavior is a separate condition.",
            proof=(
                "physical_action",
                "network_origin",
                "positive_control",
                "negative_control",
            ),
        )
    )
    operations = json.loads(
        Path(__file__).with_name("operations.json").read_text(encoding="utf-8")
    )
    for identity, operation in operations.items():
        if operation["category"] not in ("failure", "background"):
            continue
        expanded.append(
            Scenario(
                f"operation.{identity}",
                f"Exercise {operation['category']} at src/{operation['source']}:{operation['line']}: {operation['expression']}. Use an isolated fixture for the precise failed dependency or trigger the scheduled worker/timer through its owning UI action. Retain the triggering inputs and source trace; then observe the corresponding unchanged application path where reproducible.",
                "Show that this exact handler/job ran and completed or remained live as intended; a generic error message or another worker is insufficient. Record fixture versus unchanged desktop scope explicitly.",
                "Browser events, error surfaces, capture, media and timing throughout entry, completion and cleanup",
                "Failure and background paths receive the same observation requirements.",
                proof=("physical_action", "state_transition", "operation_trace"),
                operation={
                    "kind": "source-line",
                    "identity": identity,
                    "source": operation["source"],
                    "line": operation["line"],
                },
            )
        )
    ordered: list[Scenario] = []
    ordered.extend(
        (
            Scenario(
                "pointer.selection-drag",
                "Select the displayed synthetic action marker in Que. With the observer underneath, start a second drag inside the existing selection and cross the page before releasing. Within the minute before measurement, drag the shown control marker from an ordinary app onto the observer's text testing area.",
                "Retain the completed browser drag control and the physical selection gesture and resulting selection in Que.",
                "Trusted drag-and-drop events, pointer continuity, focus and capture.",
                "The page receives no external drag, drop payload or pointer cancellation from the Que selection gesture.",
                proof=("physical_action", "state_transition", "drag_control"),
            ),
            Scenario(
                "pointer.ordinary-routing",
                "With Que absent, click once in the text testing area, scroll one notch in the wheel testing area, then Shift-drag from the text testing area through release. Reset the wheel area and repeat with Que visible in click-through mode.",
                "Retain the matched baseline and complete trusted click, wheel and captured drag through button release.",
                "Pointer boundaries, buttons, wheel, capture lifecycle and scroll position.",
                "Ordinary page pointer behavior stays equivalent.",
                proof=("physical_action", "state_transition"),
            ),
        )
    )
    for item in expanded:
        if item.id.startswith("combination.") and not item.id.startswith(
            "combination.triple."
        ):
            _, left, right = item.id.split(".")
            for first, second in ((left, right), (right, left)):
                ordered.append(
                    replace(
                        item,
                        id=f"{item.id}.order-{first}-then-{second}",
                        action=f"Establish {first}, then {second}. Trigger screenshot and a physical movement/toggle chord; unwind {second}, then {first}. Retain both state transitions with capture and browser audio running.",
                    )
                )
        elif item.id.startswith("combination.triple."):
            operations = (
                ("provider-switch", "cancel", "history")
                if item.id.endswith("provider-switch-cancel-history")
                else tuple(item.id.split(".")[-1].split("-"))
            )
            for index, order in enumerate(itertools.permutations(operations), 1):
                ordered.append(
                    replace(
                        item,
                        id=f"{item.id}.order-{index}",
                        action=f"Enter these operations in order: {', '.join(order)}. Release a held physical chord during the last transition, then unwind in reverse order. Retain all three states and their timestamps.",
                    )
                )
        else:
            ordered.append(item)
    return [
        replace(
            item,
            proof=tuple(dict.fromkeys((*item.proof, *DESKTOP_PROOF))),
        )
        for item in ordered
    ]
