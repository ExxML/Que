"""Name, validate and resolve the user's own keys for Que's shortcuts.

`core.hook_engine.HOTKEYS` stays the contract for what each shortcut does and its default
keys. Settings saves only the keys the user changed. Every shortcut keeps starting with
Caps Lock, the one key Que hides from other apps, and no two shortcuts share the same keys.
"""

from collections import Counter
from typing import Any

from core.hook_engine import CHORD_BITS, HOTKEYS, MOD_QUE, WINDOWS_KEYS
from core.win32_hook import MOD_ALT, MOD_CTRL, MOD_SHIFT, user32

DEFAULT_HOTKEYS: dict[str, tuple[int, int]] = {
    name: (mask, vk) for mask, vk, name, _repeat, _always in HOTKEYS
}
# Every action's label, grouped as Settings shows them
HOTKEY_SECTIONS: dict[str, dict[str, str]] = {
    "Answers": {
        "answer": "Answer with a new screenshot",
        "answer_without_screenshot": "Answer without a screenshot",
        "follow_up": "Suggest a follow-up",
        "stop_generation": "Stop the reply",
    },
    "Chat": {
        "focus_input": "Type into Que, or stop typing",
        "screenshot": "Add a screenshot",
        "remove_screenshot": "Remove the newest screenshot",
        "scroll_up": "Scroll up",
        "scroll_down": "Scroll down",
        "new_chat": "New chat",
        "toggle_history": "History",
    },
    "Audio": {
        "toggle_recording": "Start or stop transcribing",
        "speak_latest": "Read the newest reply aloud",
        "toggle_speech": "Pause or resume reading",
        "rewind_speech": "Previous sentence",
        "skip_speech": "Next sentence",
    },
    "Window": {
        "toggle_window_visibility": "Show or hide Que",
        "toggle_click_through": "Click through window",
        "dismiss_warnings": "Dismiss warnings",
        "close_app": "Quit Que",
        "move_window_left": "Move left",
        "move_window_right": "Move right",
        "move_window_up": "Move up",
        "move_window_down": "Move down",
        "resize_window_narrower": "Make narrower",
        "resize_window_wider": "Make wider",
        "resize_window_shorter": "Make shorter",
        "resize_window_taller": "Make taller",
    },
    "AI": {
        "toggle_prompt_protection": "Prompt injection protection",
        "toggle_cache_background": "Cache background across chats",
        **{
            name: f"Preset {name.removeprefix('preset_')}"
            for name in DEFAULT_HOTKEYS
            if name.startswith("preset_")
        },
    },
}
HOTKEY_LABELS: dict[str, str] = {
    name: label
    for section in HOTKEY_SECTIONS.values()
    for name, label in section.items()
}
KEY_NAMES: dict[int, str] = {
    0x08: "Backspace",
    0x09: "Tab",
    0x0D: "Enter",
    0x13: "Pause",
    0x1B: "Esc",
    0x20: "Space",
    0x21: "Page Up",
    0x22: "Page Down",
    0x23: "End",
    0x24: "Home",
    0x25: "Left",
    0x26: "Up",
    0x27: "Right",
    0x28: "Down",
    0x2C: "Print Screen",
    0x2D: "Insert",
    0x2E: "Delete",
    0x5D: "Menu",
    **{0x60 + digit: f"Num {digit}" for digit in range(10)},
    0x6A: "Num *",
    0x6B: "Num +",
    0x6D: "Num -",
    0x6E: "Num .",
    0x6F: "Num /",
    **{0x6F + number: f"F{number}" for number in range(1, 25)},
    0x90: "Num Lock",
    0x91: "Scroll Lock",
    0xAD: "Mute",
    0xAE: "Volume Down",
    0xAF: "Volume Up",
    0xB0: "Next Track",
    0xB1: "Previous Track",
    0xB2: "Stop Media",
    0xB3: "Play/Pause",
}
VK_DELETE = 0x2E
MAPVK_VK_TO_CHAR = 2


def chord_text(chord: tuple[int, int]) -> str:
    """Describe a shortcut's keys, such as "Caps Lock+Alt+R".

    Args:
        chord (tuple[int, int]): The modifier mask and virtual key.

    Returns:
        str: The keys in the order to press them.
    """
    mask, vk = chord
    names = [
        name
        for bit, name in (
            (MOD_QUE, "Caps Lock"),
            (MOD_CTRL, "Ctrl"),
            (MOD_ALT, "Alt"),
            (MOD_SHIFT, "Shift"),
        )
        if mask & bit
    ]
    return "+".join((*names, _key_text(vk)))


def hotkey_texts(hotkeys: dict[str, tuple[int, int]]) -> dict[str, str]:
    """Describe every shortcut's keys, for filling `{action}` markers in Que's text.

    Args:
        hotkeys (dict[str, tuple[int, int]]): The modifier mask and virtual key per action.

    Returns:
        dict[str, str]: The keys as text, per action.
    """
    return {name: chord_text(chord) for name, chord in hotkeys.items()}


def valid_chord(chord: Any) -> bool:
    """Check that Que can own a key combination without another app or Windows seeing it.

    Args:
        chord (Any): The modifier mask and virtual key, possibly from an edited file.

    Returns:
        bool: Whether the combination can be a shortcut.
    """
    if not isinstance(chord, (list, tuple)) or len(chord) != 2:
        return False
    mask, vk = chord
    if type(mask) is not int or type(vk) is not int:
        return False
    return (
        mask & MOD_QUE != 0
        and 0 <= mask <= MOD_QUE | MOD_CTRL | MOD_ALT | MOD_SHIFT
        and 0x08 <= vk <= 0xFE  # Below are mouse buttons and Ctrl+Break
        and vk not in CHORD_BITS
        and vk not in WINDOWS_KEYS
        # Windows handles Ctrl+Alt+Delete before any hook
        and not (vk == VK_DELETE and mask & MOD_CTRL and mask & MOD_ALT)
    )


def resolve_hotkeys(saved: Any) -> dict[str, tuple[int, int]]:
    """Return the keys of every action, always with no two actions on the same keys.

    Saved keys that are invalid or clash, such as with a shortcut added in a newer Que,
    fall back to their defaults.

    Args:
        saved (Any): The saved keys per changed action, possibly from an edited file.

    Returns:
        dict[str, tuple[int, int]]: The modifier mask and virtual key per action.
    """
    custom = {
        name: (chord[0], chord[1])
        for name, chord in (saved.items() if isinstance(saved, dict) else ())
        if name in DEFAULT_HOTKEYS and valid_chord(chord)
    }
    while True:
        hotkeys = {**DEFAULT_HOTKEYS, **custom}
        uses = Counter(hotkeys.values())
        clashing = [name for name, chord in custom.items() if uses[chord] > 1]
        if not clashing:
            return hotkeys
        # Dropping one can free or take a default, so check again; defaults never clash
        for name in clashing:
            del custom[name]


def changed_hotkeys(hotkeys: dict[str, tuple[int, int]]) -> dict[str, list[int]]:
    """Keep only the actions whose keys differ from the defaults, ready to save.

    Args:
        hotkeys (dict[str, tuple[int, int]]): The modifier mask and virtual key per action.

    Returns:
        dict[str, list[int]]: The modifier mask and virtual key per changed action.
    """
    return {
        name: list(chord)
        for name, chord in hotkeys.items()
        if chord != DEFAULT_HOTKEYS[name]
    }


def _key_text(vk: int) -> str:
    """Name a key, using the keyboard layout for punctuation.

    Args:
        vk (int): The virtual key code.

    Returns:
        str: The key's name, or its code when it has none.
    """
    if vk in KEY_NAMES:
        return KEY_NAMES[vk]
    if 0x30 <= vk <= 0x5A:
        return chr(vk)
    character = chr(user32.MapVirtualKeyW(vk, MAPVK_VK_TO_CHAR) & 0xFFFF)
    return character if character.isprintable() else f"Key {vk}"
