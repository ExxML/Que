"""Tests for changing Que's shortcuts in Settings > Hotkeys.

Changing a shortcut must never let another app see any of it: not the new keys, not the old
ones, and not the keys pressed while Settings waits for a new shortcut. These tests drive the
input helper's engine, the input router and the real settings page together.
"""

import itertools
import json
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

from stealth.hooks import HookDriver, chord_groups, delivered_only_before_que
from test_settings_page import UNWRITABLE, SettingsTestCase

from core.hook_client import HookClient
from core.hook_engine import ACTION_NAMES, HOTKEYS, MOD_QUE, QUE_KEY
from core.hotkeys import (
    DEFAULT_HOTKEYS,
    HOTKEY_LABELS,
    changed_hotkeys,
    chord_text,
    resolve_hotkeys,
    valid_chord,
)
from core.settings import SettingsStore
from core.shortcut_manager import ShortcutManager
from core.win32_hook import MOD_ALT, MOD_CTRL, MOD_SHIFT
from ui.input.input_router import InputRouter

LEFT_ALT, ESC, TAB, SPACE, F5 = 0xA4, 0x1B, 0x09, 0x20, 0x74
# shortcut: like test_shortcut_manager, keep managers alive because destroying a HookClient
# between tests aborts the process
KEPT: list[Any] = []


class ChordTests(unittest.TestCase):
    """Name, validate and resolve shortcut keys."""

    def test_every_action_has_one_label(self) -> None:
        """List each action exactly once, under a label no other action has."""
        self.assertEqual(sorted(HOTKEY_LABELS), sorted(ACTION_NAMES))
        self.assertEqual(len(set(HOTKEY_LABELS.values())), len(HOTKEY_LABELS))

    def test_names_keys_in_press_order(self) -> None:
        """Start with Caps Lock, and name keys that type nothing."""
        everything = MOD_QUE | MOD_CTRL | MOD_ALT | MOD_SHIFT
        for chord, text in (
            ((MOD_QUE, ord("C")), "Caps Lock+C"),
            ((everything, F5), "Caps Lock+Ctrl+Alt+Shift+F5"),
            ((MOD_QUE, 0x87), "Caps Lock+F24"),
            ((MOD_QUE, 0x69), "Caps Lock+Num 9"),
            ((MOD_QUE, 0x07), "Caps Lock+Key 7"),
        ):
            self.assertEqual(chord_text(chord), text)

    def test_rejects_keys_que_cannot_hide(self) -> None:
        """Refuse shortcuts without Caps Lock and keys Windows acts on or uses as modifiers."""
        for chord in DEFAULT_HOTKEYS.values():
            self.assertTrue(valid_chord(chord))
        for bad in (
            (MOD_CTRL, ord("K")),  # No Caps Lock, so pages would see it
            (MOD_QUE, QUE_KEY),
            (MOD_QUE, LEFT_ALT),
            (MOD_QUE, 0x5B),  # Windows key
            (MOD_QUE, 0x01),  # Mouse button
            (MOD_QUE, 0x1FF),
            (MOD_QUE | 0x10, ord("K")),
            (MOD_QUE | MOD_CTRL | MOD_ALT, 0x2E),  # Ctrl+Alt+Delete
            (True, ord("K")),
            (MOD_QUE, "K"),
            (MOD_QUE,),
            "K",
            None,
        ):
            self.assertFalse(valid_chord(bad), bad)

    def test_saved_keys_never_leave_two_actions_on_the_same_keys(self) -> None:
        """Drop invalid and clashing saved keys, including clashes that dropping one causes."""
        d, n, k = ([MOD_QUE, ord(key)] for key in "DNK")
        for saved, custom in (
            (None, {}),
            ("text", {}),
            ({"unknown": k, "answer": [MOD_CTRL, 1]}, {}),
            ({"answer": k}, {"answer": k}),
            ({"answer": k, "follow_up": k}, {}),
            ({"answer": d}, {}),
            ({"new_chat": d, "screenshot": n}, {"new_chat": d, "screenshot": n}),
            # New chat is dropped, so it takes back N, which screenshot had
            ({"new_chat": k, "answer": k, "screenshot": n}, {}),
        ):
            with self.subTest(saved=saved):
                hotkeys = resolve_hotkeys(saved)
                self.assertEqual(changed_hotkeys(hotkeys), custom)
                self.assertEqual(len(set(hotkeys.values())), len(DEFAULT_HOTKEYS))


class ReboundStealthTests(unittest.TestCase):
    """Withhold changed shortcuts, their old keys and recorded keys from other apps."""

    def test_new_keys_run_and_old_keys_stay_hidden(self) -> None:
        """Move every action to new keys; other apps see neither those nor the old ones."""
        masks = (MOD_QUE, MOD_QUE | MOD_CTRL, MOD_QUE | MOD_ALT | MOD_SHIFT)
        for index, (old_mask, old_vk, name, repeat, always) in enumerate(HOTKEYS):
            new = (masks[index % 3], F5)
            for (mask, vk), visible in itertools.product(
                (new, (old_mask, old_vk)), (True, False)
            ):
                modifiers = [group[0] for group in chord_groups(mask)]
                if mask & MOD_CTRL:
                    modifiers.append(0xA2)
                for order in itertools.permutations(modifiers):
                    with self.subTest(action=name, vk=vk, visible=visible, order=order):
                        driver = HookDriver(visible)
                        driver.manager.apply(
                            {"type": "hotkeys", "value": {name: list(new)}}
                        )
                        for key in (*order, vk, vk):
                            driver.event(key)
                        for key in (vk, *order):
                            driver.event(key, False)
                        runs = vk == F5 and (visible or always)
                        self.assertEqual(
                            driver.actions,
                            [name] * (2 if repeat and visible else 1) if runs else [],
                        )
                        self.assertTrue(delivered_only_before_que(driver, order))
                        self.assertTrue(driver.clear())

    def test_changing_keys_mid_press_keeps_ownership(self) -> None:
        """Keep withholding a held shortcut whose keys change before its release."""
        driver = HookDriver()
        for key in (QUE_KEY, ord("W")):
            driver.event(key)
        driver.manager.apply(
            {"type": "hotkeys", "value": {"scroll_up": [MOD_QUE, ord("K")]}}
        )
        driver.event(ord("W"))
        for key in (ord("W"), QUE_KEY):
            driver.event(key, False)
        self.assertEqual(driver.delivered, [])
        self.assertTrue(driver.clear())

    def test_recording_takes_every_key_without_running_shortcuts(self) -> None:
        """Send shortcuts, unused chords and function keys to Que alone while recording."""
        for held, vk in (
            ((QUE_KEY,), ord("E")),
            ((QUE_KEY,), F5),
            ((QUE_KEY, LEFT_ALT), TAB),
            ((), F5),
            ((0xA2,), ord("K")),
        ):
            with self.subTest(held=held, vk=vk):
                driver = self.recording()
                for key in (*held, vk):
                    driver.event(key)
                for key in (vk, *held):
                    driver.event(key, False)
                keys = [event for event in driver.events if event["type"] == "key"]
                self.assertEqual(
                    [(event["vk"], event["down"]) for event in keys],
                    [(vk, True), (vk, False)],
                )
                self.assertEqual(keys[0]["held"], sorted(held))
                self.assertEqual((driver.actions, driver.delivered), ([], []))
                self.assertTrue(driver.clear())

    def test_recording_ends_with_typing_mode(self) -> None:
        """Let Alt+Tab through as usual, and run shortcuts again as soon as it ends typing."""
        driver = self.recording()
        driver.event(LEFT_ALT)
        driver.event(TAB, system=True)
        driver.event(TAB, False, system=True)
        driver.event(LEFT_ALT, False)
        self.assertIn((TAB, True), [(vk, down) for vk, down, _ in driver.delivered])
        self.assertFalse(driver.manager.input_armed)
        driver.event(QUE_KEY)
        driver.event(ord("E"))
        self.assertEqual(driver.actions, ["toggle_window_visibility"])

    def recording(self) -> HookDriver:
        """Create an engine that is typing in Que and recording a shortcut.

        Returns:
            HookDriver: The driver.
        """
        driver = HookDriver()
        driver.manager.apply({"type": "armed", "value": True, "seq": 0})
        driver.manager.apply({"type": "recording", "value": True})
        return driver


class HotkeysTabTests(SettingsTestCase):
    """Change, refuse, reset and restore shortcuts on the settings page."""

    def setUp(self) -> None:
        """Show the Hotkeys tab with the helper's engine looped back in-process."""
        super().setUp()
        self.driver = HookDriver()
        with patch.object(HookClient, "start"):
            self.manager = ShortcutManager(self.window, self.screenshots)
        client = self.manager.hook_client
        self.client = client
        engine = self.driver.manager
        for message in client.state.values():
            engine.apply(message)
        client.outbox = engine.apply

        def relay(event: dict[str, Any]) -> None:
            """Record an engine event, then handle it as if the helper had sent it."""
            self.driver.observe(event)
            client.dispatch(event)

        engine.emit = relay
        self.router = InputRouter(self.app, self.manager)
        self.addCleanup(self.router.close)
        KEPT.append((self.window, self.manager, self.router))
        self.window.pages.setCurrentIndex(1)
        self.window.show()
        self.panel = self.page.hotkeys_panel
        self.page.tab_bar.setCurrentIndex(
            next(
                index
                for index in range(self.page.tab_bar.count())
                if self.page.tab_bar.tabText(index) == "Hotkeys"
            )
        )

    def record(self, name: str) -> None:
        """Start recording as a click does: focus the shortcut, then activate it.

        Args:
            name (str): The shortcut action name.
        """
        self.router._focus(self.panel.buttons[name])
        self.panel.buttons[name].click()
        self.assertTrue(self.driver.manager.recording)

    def press(self, *keys: int) -> None:
        """Press keys in order with an auto-repeat of the last, then release them.

        Args:
            *keys (int): The virtual keys.
        """
        for key in (*keys, keys[-1]):
            self.driver.event(key)
        for key in reversed(keys):
            self.driver.event(key, False)

    def test_pressed_keys_replace_the_shortcut_at_once(self) -> None:
        """Save the new keys, run the action from them, and hide everything from other apps."""
        self.record("new_chat")
        self.assertEqual(self.panel.buttons["new_chat"].text(), "Press keys…")
        self.press(QUE_KEY, LEFT_ALT, ord("K"))
        chord = (MOD_QUE | MOD_ALT, ord("K"))
        self.assertEqual(self.store.hotkeys()["new_chat"], chord)
        self.assertEqual(SettingsStore(self.store.path).hotkeys()["new_chat"], chord)
        self.assertEqual(self.panel.buttons["new_chat"].text(), "Caps Lock+Alt+K")
        self.assertFalse(self.panel.buttons["new_chat"].isChecked())
        self.assertFalse(self.driver.manager.recording)
        self.assertIn("New chat is now Caps Lock+Alt+K", self.status())
        self.assertEqual(self.driver.actions, [])
        self.press(QUE_KEY, LEFT_ALT, ord("K"))
        self.press(QUE_KEY, ord("N"))
        self.assertEqual(self.driver.actions, ["new_chat"])
        self.assertEqual(self.driver.delivered, [])

    def test_caps_lock_is_added_and_navigation_keys_can_be_chosen(self) -> None:
        """Accept keys pressed without Caps Lock, and Tab, Space and Esc as shortcut keys."""
        for keys, text in (
            ((ord("K"),), "Caps Lock+K"),
            ((TAB,), "Caps Lock+Tab"),
            ((LEFT_ALT, SPACE), "Caps Lock+Alt+Space"),
            ((QUE_KEY, ESC), "Caps Lock+Esc"),
        ):
            with self.subTest(text=text):
                self.record("answer")
                self.press(*keys)
                self.assertEqual(self.panel.buttons["answer"].text(), text)
                self.assertFalse(self.panel.buttons["answer"].isChecked())

    def test_used_and_reserved_keys_are_refused(self) -> None:
        """Name the shortcut using the keys, keep waiting, and change nothing."""
        self.record("answer")
        button = self.panel.buttons["answer"]
        for keys, reason in (
            ((QUE_KEY, ord("E")), "Caps Lock+E is already used by Show or hide Que."),
            ((QUE_KEY, 0x5B), "Windows reserves those keys."),
        ):
            self.press(*keys)
            self.assertIn(reason, self.status())
            self.assertTrue(button.isChecked() and button.property("armed"))
        self.assertTrue(self.window.isVisible())
        self.assertEqual(self.store.hotkeys(), DEFAULT_HOTKEYS)
        self.press(QUE_KEY, ord("C"))  # Its own keys
        self.assertFalse(button.isChecked() or button.property("armed"))
        self.assertIn("not changed", self.status())

    def test_leaving_cancels(self) -> None:
        """Keep the shortcut after Esc, moved focus, a second click, another tab or hiding Que."""
        button = self.panel.buttons["answer"]
        leaving: tuple[tuple[str, Callable[[], Any]], ...] = (
            ("esc", lambda: self.press(ESC)),
            ("focus", lambda: self.router._focus(self.panel.resets["answer"])),
            ("click", button.click),
            ("disarm", lambda: self.client.dispatch({**ARMED_OFF, "seq": 99})),
            ("tab", lambda: self.page.tab_bar.setCurrentIndex(0)),
        )
        for name, leave in leaving:
            with self.subTest(leave=name):
                self.record("answer")
                leave()
                self.assertFalse(button.isChecked())
                self.assertFalse(self.driver.manager.recording)
                self.assertEqual(button.text(), "Caps Lock+C")
        self.record("answer")
        self.window.hide()
        self.assertFalse(button.isChecked())
        self.assertEqual(self.store.hotkeys(), DEFAULT_HOTKEYS)

    def test_reset_restores_one_shortcut_unless_its_keys_are_taken(self) -> None:
        """Offer a reset only for changed shortcuts, and refuse one that would clash."""
        self.assertFalse(any(reset.isEnabled() for reset in self.panel.resets.values()))
        self.record("answer")
        self.press(QUE_KEY, ord("K"))
        self.record("follow_up")
        self.press(QUE_KEY, ord("C"))
        reset = self.panel.resets["answer"]
        self.assertTrue(reset.isEnabled())
        reset.grab()
        reset.click()
        self.assertIn("Caps Lock+C is now used by Suggest a follow-up.", self.status())
        self.panel.resets["follow_up"].click()
        reset.click()
        self.assertIn("is back to Caps Lock+C", self.status())
        self.assertFalse(reset.isEnabled())
        self.assertEqual(self.store.data["hotkeys"], {})
        reset.grab()

    def test_reset_all_needs_a_second_click(self) -> None:
        """Confirm before restoring every default, and forget the first click after leaving."""
        button = self.panel.reset_all_button
        self.assertFalse(button.isEnabled())
        self.record("answer")
        self.press(QUE_KEY, ord("K"))
        self.assertTrue(button.isEnabled())
        button.click()
        self.assertEqual(button.text(), "Click again to reset")
        self.page.tab_bar.setCurrentIndex(0)
        self.page.tab_bar.setCurrentIndex(self.page.tab_bar.count() - 3)
        self.assertEqual(button.text(), "Reset all")
        button.click()
        self.assertNotEqual(self.store.hotkeys(), DEFAULT_HOTKEYS)
        button.click()
        self.assertEqual(self.store.hotkeys(), DEFAULT_HOTKEYS)
        self.assertFalse(button.isEnabled())
        self.press(QUE_KEY, ord("K"))
        self.press(QUE_KEY, ord("C"))
        self.assertEqual(self.driver.actions, ["answer"])

    def test_failed_save_changes_nothing(self) -> None:
        """Say so and keep the old keys working when the shortcut can't be written."""
        self.record("new_chat")
        with patch.object(self.store, "save_hotkeys", side_effect=OSError):
            self.press(QUE_KEY, ord("K"))
        self.assertIn(UNWRITABLE, self.status())
        self.assertEqual(self.panel.buttons["new_chat"].text(), "Caps Lock+N")
        self.press(QUE_KEY, ord("N"))
        self.assertEqual(self.driver.actions, ["new_chat"])

    def test_every_mention_follows_the_new_keys(self) -> None:
        """Name the new keys in tooltips, hints, headings and the missing preset notice."""
        settings = self.window.input_field.input_settings
        mentions = {
            "toggle_history": self.window.history_button.toolTip,
            "new_chat": self.window.new_chat_button.toolTip,
            "answer": self.window.input_field.send_button.toolTip,
            "stop_generation": settings.stop_button.toolTip,
            "toggle_recording": settings.record_button.toolTip,
            "toggle_prompt_protection": settings.shield_icon.toolTip,
            "toggle_click_through": self.page.click_through_checkbox.accessibleDescription,
            "toggle_cache_background": self.page.cache_background_checkbox.accessibleDescription,
            "speak_latest": self.page.audio_combos["speaker"].accessibleDescription,
            "preset_1": self.page.preset_rows[0][0].accessibleName,
        }
        for offset, (name, mention) in enumerate(mentions.items()):
            self.assertIn(chord_text(DEFAULT_HOTKEYS[name]), mention())
            self.record(name)
            self.press(QUE_KEY, LEFT_ALT, 0x70 + offset)
            with self.subTest(action=name):
                self.assertIn(f"Caps Lock+Alt+F{offset + 1}", mention())
        self.window.apply_preset(1)
        self.assertIn("Caps Lock+Alt+F10", self.window.preset_hint)

    def test_backup_restores_shortcuts_and_refuses_clashes(self) -> None:
        """Import another device's shortcuts at once, but never ones that share keys."""
        custom = {"answer": [MOD_QUE, ord("K")]}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        backup = Path(directory.name) / "backup.json"
        self.store.save_hotkeys(resolve_hotkeys(custom))
        self.store.export_config(backup)
        values, _ = self.store.read_config(backup)
        self.assertEqual(values["hotkeys"], custom)
        self.store.save_hotkeys(DEFAULT_HOTKEYS)
        self.store.import_config({"hotkeys": values["hotkeys"]})
        self.page._apply_imported_config({"hotkeys"})
        self.assertEqual(self.panel.buttons["answer"].text(), "Caps Lock+K")
        self.press(QUE_KEY, ord("K"))
        self.assertEqual(self.driver.actions, ["answer"])
        refused: tuple[Any, ...] = (
            [],
            {"answer": [MOD_QUE, ord("D")]},
            {"answer": [MOD_CTRL, ord("K")]},
            {"unknown": [MOD_QUE, ord("K")]},
            {"answer": "K"},
        )
        for bad in refused:
            with self.subTest(bad=bad):
                backup.write_text(
                    json.dumps(
                        {
                            "format": "que-settings",
                            "version": 1,
                            "settings": {"hotkeys": bad},
                        }
                    ),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "Keyboard shortcuts"):
                    self.store.read_config(backup)


ARMED_OFF: dict[str, Any] = {"type": "armed", "value": False}


if __name__ == "__main__":
    unittest.main()
