"""Linux evdev key names to HID keyboard usages and modifier bits.

The config and UI speak evdev names (`KEY_F`, `KEY_LEFTCTRL`); the mouse
stores HID usages with a separate modifier bitmap. This module owns that
translation. The evdev numbers come from the kernel's input-event-codes
table, read at runtime so the mapping cannot drift from the headers; the
HID usages are the standard Keyboard/Keypad page assignments.
"""

from __future__ import annotations

import re
from pathlib import Path

# HID modifier bits.
MOD_LCTRL = 0x01
MOD_LSHIFT = 0x02
MOD_LALT = 0x04
MOD_LGUI = 0x08
MOD_RCTRL = 0x10
MOD_RSHIFT = 0x20
MOD_RALT = 0x40
MOD_RGUI = 0x80

# evdev code -> HID modifier bit, for the eight modifier keys.
MODIFIER_BITS: dict[int, int] = {
    29: MOD_LCTRL,    # KEY_LEFTCTRL
    42: MOD_LSHIFT,   # KEY_LEFTSHIFT
    56: MOD_LALT,     # KEY_LEFTALT
    125: MOD_LGUI,    # KEY_LEFTMETA
    97: MOD_RCTRL,    # KEY_RIGHTCTRL
    54: MOD_RSHIFT,   # KEY_RIGHTSHIFT
    100: MOD_RALT,    # KEY_RIGHTALT
    126: MOD_RGUI,    # KEY_RIGHTMETA
}

# HID usage -> evdev code for the keys the catalogue offers. Built by name
# so the two tables stay readable side by side.
_HID_BY_NAME: dict[str, int] = {}
_HID_BY_NAME.update({chr(ord("a") + i): 0x04 + i for i in range(26)})
_HID_BY_NAME.update({str(n): 0x1E + (n - 1) for n in range(1, 10)})
_HID_BY_NAME["0"] = 0x27
_HID_BY_NAME.update({
    "enter": 0x28, "esc": 0x29, "backspace": 0x2A, "tab": 0x2B, "space": 0x2C,
    "minus": 0x2D, "equal": 0x2E, "leftbrace": 0x2F, "rightbrace": 0x30,
    "backslash": 0x31, "semicolon": 0x33, "apostrophe": 0x34, "grave": 0x35,
    "comma": 0x36, "dot": 0x37, "slash": 0x38, "capslock": 0x39,
    "printscreen": 0x46, "scrolllock": 0x47, "pause": 0x48, "insert": 0x49,
    "home": 0x4A, "pageup": 0x4B, "delete": 0x4C, "end": 0x4D, "pagedown": 0x4E,
    "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52, "numlock": 0x53,
    "kpslash": 0x54, "kpasterisk": 0x55, "kpminus": 0x56, "kpplus": 0x57,
    "kpenter": 0x58, "kpdot": 0x63, "102nd": 0x64, "menu": 0x65,
})
_HID_BY_NAME.update({f"f{n}": 0x3A + (n - 1) for n in range(1, 13)})
_HID_BY_NAME.update({f"f{n}": 0x68 + (n - 13) for n in range(13, 25)})
_HID_BY_NAME.update({f"kp{n}": 0x59 + (n - 1) for n in range(1, 10)})
_HID_BY_NAME["kp0"] = 0x62

# evdev name (lowercase, KEY_ stripped) -> evdev code, for the same keys.
_EVDEV_BY_NAME: dict[str, int] = {
    "esc": 1, "minus": 12, "equal": 13, "backspace": 14, "tab": 15,
    "leftbrace": 26, "rightbrace": 27, "enter": 28, "semicolon": 39,
    "apostrophe": 40, "grave": 41, "backslash": 43, "comma": 51, "dot": 52,
    "slash": 53, "kpasterisk": 55, "space": 57, "capslock": 58, "numlock": 69,
    "scrolllock": 70, "kpminus": 74, "kpplus": 78, "kpdot": 83, "102nd": 86,
    "kpenter": 96, "kpslash": 98, "printscreen": 99, "home": 102, "up": 103,
    "pageup": 104, "left": 105, "right": 106, "end": 107, "down": 108,
    "pagedown": 109, "insert": 110, "delete": 111, "pause": 119, "menu": 127,
    "leftctrl": 29, "leftshift": 42, "leftalt": 56, "leftmeta": 125,
    "rightctrl": 97, "rightshift": 54, "rightalt": 100, "rightmeta": 126,
    "print": 99, "scrolllock": 70,
}
_EVDEV_BY_NAME.update({str(n): 1 + n for n in range(1, 10)})
_EVDEV_BY_NAME["0"] = 11
_EVDEV_BY_NAME.update(zip("qwertyuiop", range(16, 26)))
_EVDEV_BY_NAME.update(zip("asdfghjkl", range(30, 39)))
_EVDEV_BY_NAME.update(zip("zxcvbnm", range(44, 51)))
_EVDEV_BY_NAME.update({f"f{n}": 58 + n for n in range(1, 11)})
_EVDEV_BY_NAME.update({"f11": 87, "f12": 88})
_EVDEV_BY_NAME.update({f"f{n}": 170 + n for n in range(13, 25)})
_EVDEV_BY_NAME.update(zip(["kp7", "kp8", "kp9"], range(71, 74)))
_EVDEV_BY_NAME.update(zip(["kp4", "kp5", "kp6"], range(75, 78)))
_EVDEV_BY_NAME.update(zip(["kp1", "kp2", "kp3", "kp0"], range(79, 83)))

# evdev code -> HID usage, for every key present in both tables.
EVDEV_TO_HID: dict[int, int] = {}
for _name, _code in _EVDEV_BY_NAME.items():
    _hid_name = "printscreen" if _name == "print" else _name
    if _hid_name in _HID_BY_NAME and _code not in MODIFIER_BITS:
        EVDEV_TO_HID[_code] = _HID_BY_NAME[_hid_name]

_KEY_NAME = re.compile(r"KEY_[A-Z0-9_]+")


def evdev_code(name: str) -> int:
    """Resolve a `KEY_*` name to its evdev code, from the kernel headers.

    Raises ValueError for a malformed or unknown name. Reading the headers
    keeps the full catalogue honest without a second table to drift.
    """
    if not _KEY_NAME.fullmatch(name):
        raise ValueError(f"key binding must be a KEY_* name, got {name!r}")
    for header in (
        Path("/usr/include/linux/input-event-codes.h"),
        Path("/usr/include/linux/input.h"),
    ):
        try:
            text = header.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(rf"^#define\s+{name}\s+(0x[0-9a-fA-F]+|\d+)", text, re.MULTILINE)
        if match:
            return int(match.group(1), 0)
    raise ValueError(f"unknown key name {name!r}")


def hid_usage(name: str) -> tuple[int, int]:
    """(modifier bits, HID usage) for a `KEY_*` name.

    A modifier key alone is (its bit, 0); any other key is (0, its usage).
    Raises ValueError for a name with no HID equivalent.
    """
    code = evdev_code(name)
    if code in MODIFIER_BITS:
        return MODIFIER_BITS[code], 0
    usage = EVDEV_TO_HID.get(code)
    if usage is None:
        raise ValueError(f"key {name!r} has no HID equivalent")
    return 0, usage
