import os
import sys
import threading
import unittest
from unittest import mock

from pynput.keyboard import Key, KeyCode
from pynput.mouse import Button

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from voice_hotkey import (
    DEFAULT_COMMAND_HOTKEY,
    DEFAULT_DICTATION_HOTKEY,
    MODE_COMMAND,
    MODE_DICTATION,
    VoiceHotkeyMonitor,
    chord_is_held,
    parse_chord,
)
from voice_settings import resolve_voice_settings


class ParseChordTests(unittest.TestCase):
    def test_default_chords_parse(self):
        dictation = parse_chord(DEFAULT_DICTATION_HOTKEY)
        command = parse_chord(DEFAULT_COMMAND_HOTKEY)
        self.assertEqual(dictation.modifiers, frozenset({"ctrl", "alt"}))
        self.assertEqual(dictation.key, "space")
        self.assertEqual(command.modifiers, frozenset({"ctrl", "alt", "shift"}))

    def test_rejects_empty_and_modifier_only(self):
        for spec in ("", "space", "ctrl", "ctrl+alt"):
            with self.subTest(spec=spec):
                with self.assertRaises(ValueError):
                    parse_chord(spec)

    def test_only_physical_right_control_is_supported_as_a_standalone_modifier(self):
        chord = parse_chord(" CTRL_R ")
        self.assertTrue(chord.is_standalone)
        self.assertEqual(chord.spec, "ctrl_r")
        self.assertEqual(chord.key, "ctrl_r")
        for spec in ("ctrl_l", "alt", "shift", "ctrl_r+space", "alt+ctrl_r", "+ctrl_r"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                parse_chord(spec)

    def test_unknown_modifier_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_chord("hyper+space")

    def test_function_key_range_matches_windows_virtual_keys(self):
        self.assertEqual(parse_chord("ctrl+f24").key, "f24")
        for key in ("f0", "f25"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    parse_chord(f"ctrl+{key}")

    def test_rejects_single_keys_the_windows_filter_cannot_suppress(self):
        with mock.patch("voice_hotkey.current_os", return_value="windows"):
            for key in ("é", "!", "@"):
                with self.subTest(key=key):
                    with self.assertRaises(ValueError):
                        parse_chord(f"ctrl+{key}")

    def test_macos_and_linux_accept_unicode_single_keys(self):
        for system in ("darwin", "linux"):
            with self.subTest(system=system), mock.patch(
                "voice_hotkey.current_os", return_value=system
            ):
                self.assertEqual(parse_chord("ctrl+é").key, "é")

    def test_escape_alias_is_canonicalized(self):
        self.assertEqual(parse_chord("ctrl+escape").spec, "ctrl+esc")


class ChordMatchTests(unittest.TestCase):
    def test_requires_every_modifier(self):
        chord = parse_chord("ctrl+alt+space")
        self.assertFalse(chord_is_held(chord, {"ctrl"}, "space"))
        self.assertTrue(chord_is_held(chord, {"ctrl", "alt"}, "space"))
        self.assertFalse(chord_is_held(chord, {"ctrl", "alt"}, "enter"))


class MonitorTests(unittest.TestCase):
    def test_press_and_release_report_the_matching_mode(self):
        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"),
            parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: events.append(("press", mode)),
            on_release=lambda mode: events.append(("release", mode)),
        )
        from pynput.keyboard import Key

        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.space)
        monitor._handle_release(Key.space)
        self.assertEqual(
            events,
            [("press", MODE_DICTATION), ("release", MODE_DICTATION)],
        )

    def test_configured_escape_chord_starts_voice_instead_of_cancelling(self):
        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+esc"),
            parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: events.append(("press", mode)),
            on_release=lambda mode: events.append(("release", mode)),
            on_escape=lambda: events.append(("cancel", None)),
        )
        from pynput.keyboard import Key

        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.esc)
        monitor._handle_release(Key.esc)

        self.assertEqual(
            events,
            [("press", MODE_DICTATION), ("release", MODE_DICTATION)],
        )

    def test_command_chord_wins_over_the_shorter_dictation_chord(self):
        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"),
            parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: events.append(mode),
            on_release=lambda mode: None,
        )
        from pynput.keyboard import Key

        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.shift)
        monitor._handle_press(Key.space)
        self.assertEqual(events, [MODE_COMMAND])

    def test_dictation_chord_can_be_more_specific_than_command(self):
        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+shift+space"),
            parse_chord("ctrl+alt+space"),
            on_press=lambda mode: events.append(mode),
            on_release=lambda mode: None,
        )
        from pynput.keyboard import Key

        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.shift)
        monitor._handle_press(Key.space)
        self.assertEqual(events, [MODE_DICTATION])

    def test_auto_repeat_does_not_rearm_while_held(self):
        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"),
            parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: events.append("press"),
            on_release=lambda mode: events.append("release"),
        )
        from pynput.keyboard import Key

        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.space)
        monitor._handle_press(Key.space)
        self.assertEqual(events, ["press"])

    def test_releasing_required_modifier_ends_hold(self):
        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"),
            parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: events.append(("press", mode)),
            on_release=lambda mode: events.append(("release", mode)),
        )
        from pynput.keyboard import Key

        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.space)
        monitor._handle_release(Key.alt)
        monitor._handle_release(Key.alt)
        self.assertEqual(
            events,
            [("press", MODE_DICTATION), ("release", MODE_DICTATION)],
        )

    def test_modifier_repress_and_key_repeat_require_a_fresh_final_key(self):
        from pynput.keyboard import Key

        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"), parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: events.append(("press", mode)),
            on_release=lambda mode: events.append(("release", mode)),
        )
        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.space)
        monitor._handle_release(Key.alt)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.space)
        self.assertEqual(events, [("press", MODE_DICTATION), ("release", MODE_DICTATION)])
        monitor._handle_release(Key.space)
        monitor._handle_press(Key.space)
        self.assertEqual(events[-1], ("press", MODE_DICTATION))
        self.assertEqual(len(events), 3)

    def test_final_key_release_then_modifier_release_is_once(self):
        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"),
            parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: events.append(("press", mode)),
            on_release=lambda mode: events.append(("release", mode)),
        )
        from pynput.keyboard import Key

        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.space)
        monitor._handle_release(Key.space)
        monitor._handle_release(Key.ctrl)
        self.assertEqual(
            events,
            [("press", MODE_DICTATION), ("release", MODE_DICTATION)],
        )

    def test_unrelated_extra_modifier_does_not_end_hold(self):
        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"),
            parse_chord("ctrl+alt+shift+enter"),
            on_press=lambda mode: events.append(("press", mode)),
            on_release=lambda mode: events.append(("release", mode)),
        )
        from pynput.keyboard import Key

        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.shift)
        monitor._handle_press(Key.space)
        monitor._handle_release(Key.shift)
        self.assertEqual(events, [("press", MODE_DICTATION)])
        monitor._handle_release(Key.space)
        self.assertEqual(
            events,
            [("press", MODE_DICTATION), ("release", MODE_DICTATION)],
        )

    def test_overlapping_command_chord_ends_when_its_extra_modifier_releases(self):
        events = []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"),
            parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: events.append(("press", mode)),
            on_release=lambda mode: events.append(("release", mode)),
        )
        from pynput.keyboard import Key

        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.shift)
        monitor._handle_press(Key.space)
        monitor._handle_release(Key.shift)
        monitor._handle_release(Key.space)
        self.assertEqual(
            events,
            [("press", MODE_COMMAND), ("release", MODE_COMMAND)],
        )


class ListenerFilterTests(unittest.TestCase):
    def _monitor(self):
        return VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"),
            parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: None,
            on_release=lambda mode: None,
        )

    def test_darwin_listener_uses_selective_intercept(self):
        monitor = self._monitor()
        fake_listener = mock.Mock()
        with mock.patch("voice_hotkey.current_os", return_value="darwin"), mock.patch(
            "pynput.keyboard.Listener", return_value=fake_listener
        ) as listener:
            monitor.start()

        kwargs = listener.call_args.kwargs
        self.assertIn("darwin_intercept", kwargs)
        self.assertNotIn("win32_event_filter", kwargs)
        self.assertIs(kwargs["darwin_intercept"].__self__, monitor)

    def test_linux_listener_has_no_global_suppression_filter(self):
        monitor = self._monitor()
        fake_listener = mock.Mock()
        with mock.patch("voice_hotkey.current_os", return_value="linux"), mock.patch(
            "pynput.keyboard.Listener", return_value=fake_listener
        ) as listener:
            monitor.start()

        kwargs = listener.call_args.kwargs
        self.assertNotIn("darwin_intercept", kwargs)
        self.assertNotIn("win32_event_filter", kwargs)

    def test_windows_listener_keeps_win32_filter(self):
        monitor = self._monitor()
        fake_listener = mock.Mock()
        with mock.patch("voice_hotkey.current_os", return_value="windows"), mock.patch(
            "pynput.keyboard.Listener", return_value=fake_listener
        ) as listener:
            monitor.start()

        kwargs = listener.call_args.kwargs
        self.assertIs(kwargs["win32_event_filter"].__self__, monitor)
        self.assertNotIn("darwin_intercept", kwargs)

    def test_regular_chords_do_not_start_a_pointer_listener(self):
        monitor = self._monitor()
        with mock.patch("pynput.keyboard.Listener"), mock.patch("pynput.mouse.Listener") as pointer:
            monitor.start()
            self.addCleanup(monitor.stop)

        pointer.assert_not_called()

    def test_windows_filter_suppresses_all_parseable_final_key_events(self):
        final_keys = (
            ("main-row 1", "1", 0x31),
            ("numpad 1", "1", 0x61),
            ("numpad subtract", "-", 0x6D),
            ("numpad decimal", ".", 0x6E),
            ("numpad divide", "/", 0x6F),
            ("function key", "f5", 0x74),
            ("enter", "enter", 0x0D),
            ("tab", "tab", 0x09),
            ("escape", "esc", 0x1B),
            ("punctuation", ";", 0xBA),
        )
        for case, final_key, vk in final_keys:
            with self.subTest(case=case):
                monitor = VoiceHotkeyMonitor(
                    parse_chord(f"ctrl+alt+{final_key}"),
                    parse_chord("ctrl+alt+shift+space"),
                    on_press=lambda mode: None,
                    on_release=lambda mode: None,
                )
                monitor._listener = mock.Mock()
                monitor._held.update({"ctrl", "alt"})
                data = mock.Mock(vkCode=vk)

                monitor._win32_filter(0x100, data)
                monitor._win32_filter(0x101, data)

                self.assertEqual(monitor._listener.suppress_event.call_count, 2)

    def test_stop_clears_pending_windows_suppression(self):
        monitor = self._monitor()
        monitor._listener = mock.Mock()
        monitor._win32_suppressed_key = "space"

        monitor.stop()

        self.assertIsNone(monitor._win32_suppressed_key)

    def test_darwin_intercept_suppresses_configured_final_key_down_and_up(self):
        monitor = self._monitor()
        from pynput.keyboard import Key

        fake_quartz = mock.Mock(
            kCGEventKeyDown=10,
            kCGEventKeyUp=11,
            kCGKeyboardEventKeycode=999,
        )
        fake_quartz.CGEventGetIntegerValueField.return_value = 49
        fake_event = object()
        with mock.patch.dict(sys.modules, {"Quartz": fake_quartz}):
            self.assertIs(monitor._darwin_intercept(10, fake_event), fake_event)
            monitor._handle_press(Key.ctrl)
            monitor._handle_press(Key.alt)
            monitor._handle_press(Key.space)
            self.assertIsNone(monitor._darwin_intercept(10, fake_event))
            monitor._handle_release(Key.space)
            self.assertIsNone(monitor._darwin_intercept(11, fake_event))


class RightControlMonitorTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.edit_state = [0, False]
        self.monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl_r"), parse_chord("ctrl+alt+space"),
            on_press=lambda mode: self.events.append(("press", mode)),
            on_release=lambda mode: self.events.append(("release", mode)),
            on_cancel=lambda mode: self.events.append(("cancel", mode)),
            on_escape=lambda: self.events.append(("escape", None)),
            passthrough_state=lambda: tuple(self.edit_state),
        )

    def test_only_right_control_reports_a_single_press_and_release(self):
        for key in (Key.ctrl, Key.ctrl_l, Key.ctrl_r):
            self.monitor._handle_press(key, injected=True)
            self.monitor._handle_release(key, injected=True)
        self.monitor._handle_press(Key.ctrl_l)
        self.monitor._handle_release(Key.ctrl_l)
        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._handle_release(Key.ctrl_r, injected=True)
        self.monitor._handle_release(Key.ctrl_r)
        self.monitor._handle_release(Key.ctrl_r)

        self.assertEqual(self.events, [("press", MODE_DICTATION), ("release", MODE_DICTATION)])

    def test_right_control_windows_shortcut_passes_through_and_cancels_instead_of_releasing(self):
        self.monitor._listener = mock.Mock()
        events = (
            (0x100, 0xA3, Key.ctrl_r),
            (0x100, 0x43, KeyCode.from_char("c")),
            (0x101, 0x43, KeyCode.from_char("c")),
            (0x101, 0xA3, Key.ctrl_r),
        )
        for message, vk, _ in events:
            self.assertTrue(self.monitor._win32_filter(message, mock.Mock(vkCode=vk, flags=0)))
        for message, _, key in events:
            # Windows can deliver the deferred keyboard callbacks after the hooks.
            handler = self.monitor._win32_press if message == 0x100 else self.monitor._win32_release
            handler(key)

        self.monitor._listener.suppress_event.assert_not_called()
        self.assertEqual(self.events, [("press", MODE_DICTATION), ("cancel", MODE_DICTATION)])

    def test_windows_pointer_inputs_interrupt_before_deferred_keyboard_callbacks(self):
        self.monitor._listener = mock.Mock()
        self.monitor._pointer_listener = mock.Mock()
        right_control = mock.Mock(vkCode=0xA3, flags=0)
        for pointer_action in (
            lambda: self.monitor._pointer_button(10, 10, Button.left, True),
            lambda: self.monitor._pointer_scroll(10, 10, 0, 1),
        ):
            with self.subTest(pointer_action=pointer_action):
                self.events.clear()
                self.assertTrue(self.monitor._win32_filter(0x100, right_control))
                self.assertIsNone(pointer_action())
                self.assertTrue(self.monitor._win32_filter(0x101, right_control))
                self.monitor._win32_press(Key.ctrl_r)
                self.monitor._win32_release(Key.ctrl_r)
                self.monitor._pointer_button(10, 10, Button.left, False)
                self.assertEqual(self.events, [("press", MODE_DICTATION), ("cancel", MODE_DICTATION)])

    def test_held_pointer_button_blocks_right_control_until_next_press(self):
        self.monitor._pointer_listener = mock.Mock()
        self.monitor._pointer_button(10, 10, Button.left, True)
        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._pointer_button(10, 10, Button.left, False)
        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._handle_release(Key.ctrl_r)
        self.assertEqual(self.events, [])

        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._handle_release(Key.ctrl_r)
        self.assertEqual(self.events, [("press", MODE_DICTATION), ("release", MODE_DICTATION)])

    def test_pointer_cancel_stays_after_press_callback_on_separate_threads(self):
        self.monitor._pointer_listener = mock.Mock()
        press_entered = threading.Event()
        press_can_finish = threading.Event()
        pointer_entered = threading.Event()

        def on_press(mode):
            press_entered.set()
            if press_can_finish.wait(2):
                self.events.append(("press", mode))

        def click():
            pointer_entered.set()
            self.monitor._pointer_button(10, 10, Button.left, True)

        self.monitor._on_press = on_press
        keyboard = threading.Thread(target=self.monitor._handle_press, args=(Key.ctrl_r,), daemon=True)
        pointer = threading.Thread(target=click, daemon=True)
        keyboard.start()
        try:
            self.assertTrue(press_entered.wait(2))
            pointer.start()
            self.assertTrue(pointer_entered.wait(2))
        finally:
            press_can_finish.set()
            keyboard.join(2)
            if pointer.ident is not None:
                pointer.join(2)
        self.assertFalse(keyboard.is_alive() or pointer.is_alive())
        self.assertEqual(self.events, [("press", MODE_DICTATION), ("cancel", MODE_DICTATION)])

    def test_pointer_listener_is_passive_and_liveness_and_stop_cover_both_hooks(self):
        with mock.patch("pynput.keyboard.Listener") as keyboard, mock.patch("pynput.mouse.Listener") as pointer:
            self.monitor.start()
            self.addCleanup(self.monitor.stop)
        self.assertNotIn("suppress", pointer.call_args.kwargs)
        self.assertTrue(self.monitor.is_alive())
        pointer.return_value.is_alive.return_value = False
        self.assertFalse(self.monitor.is_alive())

        self.monitor.stop()
        keyboard.return_value.stop.assert_called_once()
        pointer.return_value.stop.assert_called_once()
        self.assertFalse(self.monitor.is_alive())

    def test_keyboard_start_failure_stops_pointer_listener(self):
        with mock.patch("pynput.keyboard.Listener") as keyboard, mock.patch("pynput.mouse.Listener") as pointer:
            keyboard.return_value.start.side_effect = RuntimeError("keyboard hook failed")
            with self.assertRaisesRegex(RuntimeError, "keyboard hook failed"):
                self.monitor.start()

        pointer.return_value.start.assert_called_once()
        pointer.return_value.stop.assert_called_once()
        keyboard.return_value.stop.assert_called_once()
        self.assertFalse(self.monitor.is_alive())

    def test_left_control_for_altgr_and_already_held_key_do_not_arm(self):
        for key in (Key.ctrl_l, Key.alt_gr):
            self.monitor._handle_press(key)
        self.monitor._handle_release(Key.alt_gr)
        self.monitor._handle_release(Key.ctrl_l)
        self.monitor._handle_press(KeyCode.from_char("x"))
        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._handle_release(KeyCode.from_char("x"))
        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._handle_release(Key.ctrl_r)

        self.assertEqual(self.events, [])

    def test_interrupted_right_control_can_complete_a_regular_chord(self):
        for key in (Key.ctrl_r, Key.alt, Key.space):
            self.monitor._handle_press(key)
        self.monitor._handle_release(Key.ctrl_r)
        self.monitor._handle_release(Key.space)

        self.assertEqual(self.events, [
            ("press", MODE_DICTATION), ("cancel", MODE_DICTATION),
            ("press", MODE_COMMAND), ("release", MODE_COMMAND),
        ])

    def test_escape_cancels_both_the_solo_action_and_an_active_recording(self):
        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._handle_press(Key.esc)
        self.monitor._handle_release(Key.ctrl_r)

        self.assertEqual(self.events, [
            ("press", MODE_DICTATION), ("cancel", MODE_DICTATION), ("escape", None),
        ])

    def test_edit_epoch_ignores_a_right_control_press_held_across_blur(self):
        self.edit_state[:] = [1, True]
        self.monitor._handle_press(Key.ctrl_r)
        self.edit_state[:] = [2, False]
        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._handle_release(Key.ctrl_r)
        self.assertEqual(self.events, [])

        self.monitor._handle_press(Key.ctrl_r)
        self.monitor._handle_release(Key.ctrl_r)
        self.assertEqual(self.events, [("press", MODE_DICTATION), ("release", MODE_DICTATION)])

    def test_darwin_flags_distinguish_sides_when_both_control_keys_are_held(self):
        quartz = mock.Mock(
            kCGEventKeyDown=10, kCGEventKeyUp=11, kCGEventFlagsChanged=12,
            kCGKeyboardEventKeycode=9, kCGEventSourceUnixProcessID=41,
        )
        quartz.CGEventGetIntegerValueField.side_effect = lambda event, field: event.get(field, 0)
        quartz.CGEventGetFlags.side_effect = lambda event: event["flags"]
        control_flag = 0x40000

        def flags_changed(key, code, flags):
            # pynput reports the callback first using the aggregate Control flag.
            callback = self.monitor._darwin_press if flags & control_flag else self.monitor._darwin_release
            callback(key)
            event = {9: code, "flags": flags}
            self.assertIs(self.monitor._darwin_intercept(12, event), event)

        with mock.patch.dict(sys.modules, {"Quartz": quartz}):
            flags_changed(Key.ctrl_l, 0x3B, control_flag | 0x0001)
            flags_changed(Key.ctrl_r, 0x3E, control_flag | 0x2001)
            flags_changed(Key.ctrl_r, 0x3E, control_flag | 0x0001)
            flags_changed(Key.ctrl_l, 0x3B, 0)
            self.assertEqual(self.events, [])

            flags_changed(Key.ctrl_r, 0x3E, control_flag | 0x2000)
            flags_changed(Key.ctrl_r, 0x3E, 0)
            self.assertEqual(self.events, [("press", MODE_DICTATION), ("release", MODE_DICTATION)])


class EditPassthroughTests(unittest.TestCase):
    def _monitor(self, gate, events):
        return VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"), parse_chord("ctrl+alt+shift+space"),
            on_press=lambda mode: events.append(("press", mode)),
            on_release=lambda mode: events.append(("release", mode)),
            on_escape=lambda: events.append(("escape", None)),
            passthrough_state=lambda: tuple(gate))

    def test_edit_forwards_keys_without_callbacks_or_windows_suppression(self):
        from pynput.keyboard import Key
        gate, events = [0, False], []
        monitor = self._monitor(gate, events)
        monitor._listener = mock.Mock()
        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        gate[:] = [1, True]
        for key in (Key.space, Key.esc):
            monitor._handle_press(key)
            monitor._handle_release(key)
        data = mock.Mock(vkCode=0x20)
        self.assertTrue(monitor._win32_filter(0x100, data))
        self.assertTrue(monitor._win32_filter(0x101, data))
        monitor._listener.suppress_event.assert_not_called()
        self.assertEqual(events, [])
        self.assertFalse(monitor._held)
        self.assertFalse(monitor._pressed_keys)

    def test_mac_edit_intercept_returns_original_event_and_clears_pending_pair(self):
        gate, events = [0, False], []
        monitor = self._monitor(gate, events)
        monitor._passes_through()
        monitor._darwin_suppressed_key = "space"
        monitor._win32_suppressed_key = "space"
        gate[:] = [1, True]
        event = object()
        self.assertIs(monitor._darwin_intercept(10, event), event)
        self.assertIs(monitor._darwin_intercept(11, event), event)
        self.assertIsNone(monitor._darwin_suppressed_key)
        self.assertIsNone(monitor._win32_suppressed_key)
        self.assertEqual(events, [])

    def test_no_events_during_edit_still_clears_held_modifiers_on_blur(self):
        from pynput.keyboard import Key
        gate, events = [0, False], []
        monitor = self._monitor(gate, events)
        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        gate[:] = [2, False]  # Focus and blur occurred without a keyboard event.
        monitor._handle_press(Key.space)
        monitor._handle_press(Key.space)  # Auto repeat must not acquire an old chord.
        monitor._handle_release(Key.space)
        self.assertEqual(events, [])
        monitor._handle_press(Key.ctrl)
        monitor._handle_press(Key.alt)
        monitor._handle_press(Key.space)
        monitor._handle_release(Key.space)
        self.assertEqual(events, [("press", MODE_DICTATION), ("release", MODE_DICTATION)])

    def test_stale_release_and_escape_do_not_cross_an_edit_epoch(self):
        from pynput.keyboard import Key
        gate, events = [0, False], []
        monitor = self._monitor(gate, events)
        for key in (Key.ctrl, Key.alt, Key.space):
            monitor._handle_press(key)
        gate[:] = [1, True]
        monitor._handle_press(Key.esc)
        gate[:] = [2, False]
        monitor._handle_release(Key.space)
        monitor._handle_release(Key.alt)
        self.assertEqual(events, [("press", MODE_DICTATION)])
        self.assertIsNone(monitor._active_mode)


class SettingsTests(unittest.TestCase):
    def test_bad_profile_and_hotkey_fall_back(self):
        warnings = []
        resolved = resolve_voice_settings(
            {"voice_profile": "turbo", "voice_hotkey": "space"},
            warnings,
        )
        self.assertEqual(resolved.profile, "balanced")
        self.assertEqual(resolved.hotkey, DEFAULT_DICTATION_HOTKEY)
        self.assertEqual(len(warnings), 2)


if __name__ == "__main__":
    unittest.main()
