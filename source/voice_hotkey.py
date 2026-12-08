"""Parse and observe push-to-talk chords without touching the expansion listener.

The expansion listener stays listen-only and must never swallow keys. Voice
uses a dedicated observer: OS filters suppress only the final key of a
configured chord so it does not type into the target. Each physical key press
is reported once; the controller decides whether release ends the recording.
Standalone Right Ctrl stays visible to the OS and cancels its voice action
when used with another key, a pointer button, or the scroll wheel.
"""

import threading

from pynput.keyboard import Key, KeyCode

from platform_support import current_os


DEFAULT_DICTATION_HOTKEY = "ctrl+alt+space"
DEFAULT_COMMAND_HOTKEY = "ctrl+alt+shift+space"

MODE_DICTATION = "dictation"
MODE_COMMAND = "command"
RIGHT_CONTROL_KEY = "ctrl_r"

_MODIFIER_ALIASES = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "option": "alt",
    "shift": "shift",
    "win": "win",
    "super": "win",
    "meta": "win",
    "cmd": "cmd",
    "command": "cmd",
}

_MODIFIER_KEYS = {
    Key.ctrl: "ctrl",
    Key.ctrl_l: "ctrl",
    Key.ctrl_r: RIGHT_CONTROL_KEY,
    Key.alt: "alt",
    Key.alt_l: "alt",
    Key.alt_r: "alt",
    Key.alt_gr: "alt",
    Key.shift: "shift",
    Key.shift_l: "shift",
    Key.shift_r: "shift",
    Key.cmd: "cmd",
    Key.cmd_l: "cmd",
    Key.cmd_r: "cmd",
}
_MODIFIER_NAMES = frozenset(_MODIFIER_ALIASES.values()) | {RIGHT_CONTROL_KEY}
_CONTROL_KEYS = frozenset({Key.ctrl, Key.ctrl_l, Key.ctrl_r})

# Pynput uses the aggregate Control flag for both sides on macOS. The
# device-specific IOKit flags identify the side that is still physically down.
_DARWIN_CONTROL_KEYS = {0x3B: (Key.ctrl_l, 0x0001), 0x3E: (Key.ctrl_r, 0x2000)}

# macOS event taps expose physical key codes rather than pynput ``Key``
# objects. These are the stable ANSI keyboard codes for the keys accepted by
# ``parse_chord``. Unicode extraction below fills in keys on other layouts
# when Quartz can provide it.
_DARWIN_KEYCODES = {
    0: "a",
    1: "s",
    2: "d",
    3: "f",
    4: "h",
    5: "g",
    6: "z",
    7: "x",
    8: "c",
    9: "v",
    11: "b",
    12: "q",
    13: "w",
    14: "e",
    15: "r",
    16: "y",
    17: "t",
    18: "1",
    19: "2",
    20: "3",
    21: "4",
    22: "6",
    23: "5",
    24: "=",
    25: "9",
    26: "7",
    27: "-",
    28: "8",
    29: "0",
    30: "]",
    31: "o",
    32: "u",
    33: "[",
    34: "i",
    35: "p",
    36: "enter",
    37: "l",
    38: "j",
    39: "'",
    40: "k",
    41: ";",
    42: "\\",
    43: ",",
    44: "/",
    45: "n",
    46: "m",
    47: ".",
    48: "tab",
    49: "space",
    50: "`",
    53: "esc",
    64: "f17",
    79: "f18",
    80: "f19",
    90: "f20",
    96: "f5",
    97: "f6",
    98: "f7",
    99: "f3",
    100: "f8",
    101: "f9",
    103: "f11",
    105: "f13",
    106: "f16",
    107: "f14",
    109: "f10",
    111: "f12",
    113: "f15",
    118: "f4",
    120: "f2",
    122: "f1",
}

_WIN32_VK_NAMES = {
    0x09: "tab",
    0x0D: "enter",
    0x1B: "esc",
    0x20: "space",
    **{0x30 + index: str(index) for index in range(10)},
    **{0x41 + index: chr(0x61 + index) for index in range(26)},
    **{0x60 + index: str(index) for index in range(10)},
    0x6D: "-",
    0x6E: ".",
    0x6F: "/",
    **{0x70 + index: f"f{index + 1}" for index in range(24)},
    0xBA: ";",
    0xBB: "=",
    0xBC: ",",
    0xBD: "-",
    0xBE: ".",
    0xBF: "/",
    0xC0: "`",
    0xDB: "[",
    0xDC: "\\",
    0xDD: "]",
    0xDE: "'",
}

_WIN32_RIGHT_CONTROL = 0xA3
_WIN32_INJECTED_FLAGS = 0x12
_WIN32_KEYDOWN_MESSAGES = frozenset({0x0100, 0x0104})
_WIN32_KEYUP_MESSAGES = frozenset({0x0101, 0x0105})
_SUPPORTED_SINGLE_KEYS = frozenset(
    name for name in _WIN32_VK_NAMES.values() if len(name) == 1
)

try:
    _MODIFIER_KEYS[Key.cmd] = "cmd"
except AttributeError:
    pass


class Chord:
    """A modifier chord or standalone physical Right Ctrl."""

    __slots__ = ("modifiers", "key", "spec")

    def __init__(self, modifiers, key, spec):
        self.modifiers = frozenset(modifiers)
        self.key = key
        self.spec = spec

    def __eq__(self, other):
        return (
            isinstance(other, Chord)
            and self.modifiers == other.modifiers
            and self.key == other.key
        )

    def __hash__(self):
        return hash((self.modifiers, self.key))

    @property
    def is_standalone(self):
        return not self.modifiers


def parse_chord(spec):
    """Parse a shortcut such as ``ctrl+alt+space`` or ``ctrl_r``."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("empty hotkey")
    if spec.strip().lower() == RIGHT_CONTROL_KEY:
        return Chord((), RIGHT_CONTROL_KEY, RIGHT_CONTROL_KEY)
    parts = [part.strip().lower() for part in spec.split("+") if part.strip()]
    if len(parts) < 2:
        raise ValueError("hotkey needs a modifier and a key")
    key = parts[-1]
    if key == "escape":
        key = "esc"
    if key in _MODIFIER_ALIASES:
        raise ValueError("hotkey cannot end on a modifier")
    if (
        len(key) == 1
        and current_os() == "windows"
        and key not in _SUPPORTED_SINGLE_KEYS
    ):
        raise ValueError(f"unsupported hotkey key: {key}")
    if len(key) != 1 and key not in {"space", "enter", "tab", "esc", "escape"}:
        if (
            not key.startswith("f")
            or not key[1:].isdigit()
            or not 1 <= int(key[1:]) <= 24
        ):
            raise ValueError(f"unsupported hotkey key: {key}")
    modifiers = []
    for part in parts[:-1]:
        alias = _MODIFIER_ALIASES.get(part)
        if alias is None:
            raise ValueError(f"unsupported modifier: {part}")
        modifiers.append(alias)
    if not modifiers:
        raise ValueError("hotkey needs a modifier")
    return Chord(modifiers, key, "+".join([*modifiers, key]))


def _key_name(key):
    modifier = _MODIFIER_KEYS.get(key)
    if modifier is not None:
        return modifier
    if key in (Key.space,):
        return "space"
    if key in (Key.enter,):
        return "enter"
    if key in (Key.tab,):
        return "tab"
    if key in (Key.esc,):
        return "esc"
    char = getattr(key, "char", None)
    if isinstance(char, str) and char:
        if char == " ":
            return "space"
        return char.lower()
    vk = getattr(key, "vk", None)
    if vk == 0x20:
        return "space"
    name = getattr(key, "name", None)
    if isinstance(name, str) and name:
        lowered = name.lower()
        if lowered in _MODIFIER_ALIASES:
            return _MODIFIER_ALIASES[lowered]
        return lowered
    return None


def chord_is_held(chord, held_modifiers, key_name):
    """True when ``key_name`` completes ``chord`` given the held modifiers."""
    if chord.is_standalone:
        return key_name == chord.key and not held_modifiers
    if RIGHT_CONTROL_KEY in held_modifiers:
        held_modifiers = held_modifiers | {"ctrl"}
    return key_name == chord.key and held_modifiers >= chord.modifiers


class VoiceHotkeyMonitor:
    """Dedicated pynput listener that reports press/release of configured chords.

    Listener callbacks only update Python state and invoke the supplied
    press/release handlers. They never open devices, load models, or touch Tk.
    """

    def __init__(self, dictation_chord, command_chord, on_press, on_release, on_escape=None,
                 passthrough_state=None, *, on_cancel=None):
        self.dictation_chord = dictation_chord
        self.command_chord = command_chord
        self._on_press = on_press
        self._on_release = on_release
        self._on_escape = on_escape
        self._on_cancel = on_cancel
        self._event_lock = threading.RLock()
        self._held = set()
        self._keys_down = set()
        self._buttons_down = set()
        self._pressed_keys = set()
        self._standalone_mode = self._mode_for_key(RIGHT_CONTROL_KEY)
        self._active_mode = None
        self._darwin_suppressed_key = None
        self._win32_suppressed_key = None
        self._listener = None
        self._pointer_listener = None
        self._passthrough_state = passthrough_state
        self._passthrough_epoch = None

    def _passes_through(self):
        """A Tk-free ``(epoch, editing)`` snapshot gates callbacks and filters.

        An epoch changes on both edit edges, including an edit with no keyboard
        events. Stale modifiers, repeats and paired suppression never cross it.
        """
        if self._passthrough_state is None:
            return False
        with self._event_lock:
            epoch, editing = self._passthrough_state()
            if epoch != self._passthrough_epoch:
                self._held.clear()
                self._pressed_keys.clear()
                self._active_mode = None
                self._darwin_suppressed_key = None
                self._win32_suppressed_key = None
                self._passthrough_epoch = epoch
        return bool(editing)

    def start(self):
        from pynput import keyboard

        if self._listener is not None:
            return
        kwargs = {
            "on_press": self._handle_press,
            "on_release": self._handle_release,
        }
        system = current_os()
        if system == "windows":
            kwargs["win32_event_filter"] = self._win32_filter
            if self._standalone_mode is not None:
                kwargs["on_press"] = self._win32_press
                kwargs["on_release"] = self._win32_release
        elif system == "darwin":
            kwargs["on_press"] = self._darwin_press
            kwargs["on_release"] = self._darwin_release
            kwargs["darwin_intercept"] = self._darwin_intercept
        # Linux deliberately stays listen-only: it has no selective global
        # filter in pynput, and suppressing the whole listener would swallow
        # ordinary typing.
        try:
            self._listener = keyboard.Listener(**kwargs)
            if self._standalone_mode is not None:
                from pynput import mouse

                self._pointer_listener = mouse.Listener(
                    on_click=self._pointer_button, on_scroll=self._pointer_scroll,
                )
                self._pointer_listener.start()
            self._listener.start()
        except Exception:
            self.stop()
            raise

    def is_alive(self):
        listener = self._listener
        pointer_listener = self._pointer_listener
        return listener is not None and listener.is_alive() and (
            self._standalone_mode is None or pointer_listener is not None and pointer_listener.is_alive()
        )

    def stop(self):
        with self._event_lock:
            listeners = (self._listener, self._pointer_listener)
            self._listener = None
            self._pointer_listener = None
            self._held.clear()
            self._keys_down.clear()
            self._buttons_down.clear()
            self._pressed_keys.clear()
            self._active_mode = None
            self._darwin_suppressed_key = None
            self._win32_suppressed_key = None
        for listener in listeners:
            if listener is None:
                continue
            try:
                listener.stop()
            except Exception:
                pass

    def _mode_for_key(self, key_name):
        if key_name is None:
            return None
        matches = []
        if chord_is_held(self.command_chord, self._held, key_name):
            matches.append((len(self.command_chord.modifiers), MODE_COMMAND))
        if chord_is_held(self.dictation_chord, self._held, key_name):
            matches.append((len(self.dictation_chord.modifiers), MODE_DICTATION))
        if not matches:
            return None
        # A user may assign the longer chord to either action. Prefer the most
        # specific match; keep command as the deterministic tie-breaker.
        return max(matches, key=lambda item: (item[0], item[1] == MODE_COMMAND))[1]

    @staticmethod
    def _physical_key(key, name):
        if isinstance(key, Key):
            return key
        if current_os() == "linux" and name is not None:
            return name
        # Ctrl and Shift can change the character between a press and release.
        vk = getattr(key, "vk", None)
        return vk if vk is not None else name

    def _handle_press(self, key, injected=False):
        with self._event_lock:
            self._key_pressed(key, injected)

    def _key_pressed(self, key, injected, *, track_standalone=True):
        editing = self._passes_through()
        name = _key_name(key)
        if self._standalone_mode is not None and injected and name == RIGHT_CONTROL_KEY:
            return
        if track_standalone and self._standalone_mode is not None and not injected:
            self._track_standalone_press(self._physical_key(key, name), name == RIGHT_CONTROL_KEY, editing)
        if editing:
            return
        if name in {self.dictation_chord.key, self.command_chord.key, "esc", "escape"}:
            if name in self._pressed_keys:
                return
            self._pressed_keys.add(name)
        if name in {"esc", "escape"}:
            if self._active_mode is None:
                mode = self._mode_for_key("esc")
                if mode is not None:
                    self._active_mode = mode
                    self._darwin_suppressed_key = "esc"
                    self._on_press(mode)
                    return
            if self._on_escape is not None:
                self._on_escape()
            return
        if name in _MODIFIER_NAMES:
            self._held.add(name)
            return
        if self._active_mode is not None:
            return
        mode = self._mode_for_key(name)
        if mode is None:
            return
        self._active_mode = mode
        self._darwin_suppressed_key = self._chord_for_mode(mode).key
        self._on_press(mode)

    def _handle_release(self, key, injected=False):
        with self._event_lock:
            self._key_released(key, injected)

    def _key_released(self, key, injected, *, track_standalone=True):
        editing = self._passes_through()
        name = _key_name(key)
        if self._standalone_mode is not None and injected and name == RIGHT_CONTROL_KEY:
            return
        if track_standalone and self._standalone_mode is not None and not injected:
            self._track_standalone_release(self._physical_key(key, name), name == RIGHT_CONTROL_KEY, editing)
        if editing:
            return
        self._pressed_keys.discard(name)
        if name in _MODIFIER_NAMES:
            self._held.discard(name)
        if self._active_mode is None:
            return
        chord = self._chord_for_mode(self._active_mode)
        if chord.is_standalone:
            return
        modifier = "ctrl" if name == RIGHT_CONTROL_KEY else name
        modifier_released = modifier in chord.modifiers and modifier not in self._held
        if modifier == "ctrl" and RIGHT_CONTROL_KEY in self._held:
            modifier_released = False
        if name == chord.key or modifier_released:
            mode = self._active_mode
            self._active_mode = None
            self._on_release(mode)

    def _track_standalone_press(self, key, right_control, editing):
        solo = not self._keys_down and not self._buttons_down
        self._keys_down.add(key)
        if editing:
            return
        if right_control:
            if solo and self._active_mode is None:
                self._active_mode = self._standalone_mode
                self._on_press(self._active_mode)
        else:
            self._interrupt_standalone()

    def _track_standalone_release(self, key, right_control, editing):
        self._keys_down.discard(key)
        if not editing and right_control and self._active_mode == self._standalone_mode:
            mode = self._active_mode
            self._active_mode = None
            self._on_release(mode)

    def _interrupt_standalone(self):
        if self._active_mode is not None and self._active_mode == self._standalone_mode:
            mode = self._active_mode
            self._active_mode = None
            if self._on_cancel is not None:
                self._on_cancel(mode)

    def _pointer_button(self, _x, _y, button, pressed, injected=False):
        if injected:
            return
        with self._event_lock:
            if self._pointer_listener is None:
                return
            if pressed:
                self._buttons_down.add(button)
                if not self._passes_through():
                    self._interrupt_standalone()
            else:
                self._buttons_down.discard(button)

    def _pointer_scroll(self, _x, _y, _dx, _dy, injected=False):
        if injected:
            return
        with self._event_lock:
            if self._pointer_listener is not None and not self._passes_through():
                self._interrupt_standalone()

    def _chord_for_mode(self, mode):
        return self.command_chord if mode == MODE_COMMAND else self.dictation_chord

    def _darwin_press(self, key, injected=False):
        if key not in _CONTROL_KEYS:
            self._handle_press(key, injected)

    def _darwin_release(self, key, injected=False):
        if key not in _CONTROL_KEYS:
            self._handle_release(key, injected)

    def _darwin_control_event(self, event):
        from Quartz import (
            CGEventGetFlags,
            CGEventGetIntegerValueField,
            kCGEventSourceUnixProcessID,
            kCGKeyboardEventKeycode,
        )

        keycode = CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode)
        control = _DARWIN_CONTROL_KEYS.get(keycode)
        if control is not None:
            key, mask = control
            injected = bool(CGEventGetIntegerValueField(event, kCGEventSourceUnixProcessID))
            handler = self._handle_press if CGEventGetFlags(event) & mask else self._handle_release
            handler(key, injected)

    @staticmethod
    def _darwin_key_name(event):
        """Return the configured-key name represented by a Quartz event."""
        try:
            key_name = getattr(event, "key_name", None)
        except Exception:
            key_name = None
        if isinstance(key_name, str) and key_name:
            return key_name.lower()
        try:
            from Quartz import (
                CGEventGetIntegerValueField,
                CGEventKeyboardGetUnicodeString,
                kCGKeyboardEventKeycode,
            )

            keycode = int(
                CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode)
            )
        except (ImportError, AttributeError, TypeError, ValueError, OSError):
            return None
        name = _DARWIN_KEYCODES.get(keycode)
        if name is not None:
            return name
        try:
            result = CGEventKeyboardGetUnicodeString(event, 4, None, None)
            chars = result[1] if isinstance(result, tuple) else result
        except (AttributeError, TypeError, ValueError, OSError):
            return None
        if isinstance(chars, str) and chars:
            return _key_name(KeyCode.from_char(chars[0]))
        return None

    def _darwin_intercept(self, event_type, event):
        """Suppress only an armed chord's final key down/up on macOS."""
        editing = self._passes_through()
        try:
            from Quartz import kCGEventFlagsChanged, kCGEventKeyDown, kCGEventKeyUp
        except (ImportError, AttributeError):
            return event
        if event_type == kCGEventFlagsChanged:
            self._darwin_control_event(event)
            return event
        if editing or event_type not in (kCGEventKeyDown, kCGEventKeyUp):
            return event
        name = self._darwin_key_name(event)
        if name is None:
            return event
        if event_type == kCGEventKeyDown:
            if self._darwin_suppressed_key == name or self._mode_for_key(name):
                self._darwin_suppressed_key = name
                return None
            return event
        if self._darwin_suppressed_key == name:
            self._darwin_suppressed_key = None
            return None
        return event

    def _win32_filter(self, msg, data):
        # Swallow only the final key of an armed chord so it does not type.
        vk = getattr(data, "vkCode", None)
        if self._standalone_mode is not None and isinstance(vk, int):
            self._win32_track_standalone(msg, data, vk)
        if self._passes_through():
            return True
        name = _WIN32_VK_NAMES.get(vk) if isinstance(vk, int) else None
        listener = self._listener
        if listener is None or name is None:
            return True
        if self._win32_suppressed_key == name:
            try:
                listener.suppress_event()
            except Exception:
                pass
            if msg in _WIN32_KEYUP_MESSAGES:
                self._win32_suppressed_key = None
            return True
        if self._mode_for_key(name) is not None:
            self._win32_suppressed_key = name
            try:
                listener.suppress_event()
            except Exception:
                pass
        return True

    def _win32_press(self, key, injected=False):
        with self._event_lock:
            self._key_pressed(key, injected, track_standalone=False)

    def _win32_release(self, key, injected=False):
        with self._event_lock:
            self._key_released(key, injected, track_standalone=False)

    def _win32_track_standalone(self, msg, data, vk):
        # Pynput queues Windows keyboard callbacks but delivers mouse
        # callbacks in the OS hook. Observe solo gestures at that same stage,
        # while regular keyboard chords still use the ordered keyboard queue.
        if data.flags & _WIN32_INJECTED_FLAGS:
            return
        with self._event_lock:
            if self._listener is None:
                return
            editing = self._passes_through()
            right_control = vk == _WIN32_RIGHT_CONTROL
            if msg in _WIN32_KEYDOWN_MESSAGES:
                self._track_standalone_press(vk, right_control, editing)
            elif msg in _WIN32_KEYUP_MESSAGES:
                self._track_standalone_release(vk, right_control, editing)
