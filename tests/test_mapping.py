"""Tests for binding encoding into onboard bindings.

The expected bytes are the firmware's documented encodings (see
docs/protocol.md in g502-hub, itself sourced from libratbag/Solaar), so
these tests guard the translation tables rather than restating them.
"""

import unittest

from linghub.domain.profile import Binding
from linghub.hardware import mapping, onboard


class SpecialActionTests(unittest.TestCase):
    def test_resolution_down_is_dpi_down(self):
        encoded = mapping.encode(Binding("special", "resolution-down"))
        self.assertEqual(encoded, onboard.Special(onboard.SPECIAL_CODES["dpi-down"]))
        self.assertEqual(encoded.encode(), bytes([0x90, 0x04, 0xFF, 0xFF]))

    def test_resolution_up_is_dpi_up(self):
        encoded = mapping.encode(Binding("special", "resolution-up"))
        self.assertEqual(encoded.encode(), bytes([0x90, 0x03, 0xFF, 0xFF]))

    def test_profile_cycle_up_is_profile_cycle(self):
        encoded = mapping.encode(Binding("special", "profile-cycle-up"))
        self.assertEqual(encoded.encode(), bytes([0x90, 0x0A, 0xFF, 0xFF]))

    def test_second_mode_is_gshift(self):
        encoded = mapping.encode(Binding("special", "second-mode"))
        self.assertEqual(encoded.encode(), bytes([0x90, 0x0B, 0xFF, 0xFF]))

    def test_doubleclick_has_no_firmware_equivalent(self):
        with self.assertRaisesRegex(mapping.BindingError, "double-click"):
            mapping.encode(Binding("special", "doubleclick"))

    def test_unknown_special_action_raises(self):
        with self.assertRaisesRegex(mapping.BindingError, "unknown special action"):
            mapping.encode(Binding("special", "not-a-thing"))


class ButtonTests(unittest.TestCase):
    def test_button_maps_to_its_bit(self):
        encoded = mapping.encode(Binding("button", 4))
        self.assertEqual(encoded, onboard.MouseButton(1 << 3))
        self.assertEqual(encoded.encode(), bytes([0x80, 0x01, 0x00, 0x08]))

    def test_out_of_range_button_raises(self):
        with self.assertRaisesRegex(mapping.BindingError, "out of range"):
            mapping.encode(Binding("button", 99))


class DisabledTests(unittest.TestCase):
    def test_disabled_is_the_firmware_no_action(self):
        encoded = mapping.encode(Binding("disabled"))
        self.assertIsInstance(encoded, onboard.Disabled)
        self.assertEqual(encoded.encode(), bytes([0x80, 0x00, 0xFF, 0xFF]))


class KeyTests(unittest.TestCase):
    def test_key_resolves_to_hid_usage(self):
        # KEY_F is evdev 33, HID usage 0x09, no modifiers.
        encoded = mapping.encode(Binding("key", "KEY_F"))
        self.assertEqual(encoded, onboard.Key(0, 0x09))

    def test_a_modifier_key_alone_is_a_modifier_press(self):
        encoded = mapping.encode(Binding("key", "KEY_LEFTCTRL"))
        self.assertEqual(encoded, onboard.Key(0x01, 0))

    def test_key_rejects_non_key_names(self):
        with self.assertRaisesRegex(mapping.BindingError, r"must be a KEY_\* name"):
            mapping.encode(Binding("key", "F"))

    def test_unknown_key_raises(self):
        with self.assertRaisesRegex(mapping.BindingError, "unknown key name"):
            mapping.encode(Binding("key", "KEY_NOT_A_REAL_KEY"))


class MacroTests(unittest.TestCase):
    def test_single_key_becomes_press_and_release(self):
        steps = mapping.macro_steps("KEY_A")
        self.assertEqual(steps, [("key-down", 0, 0x04), ("key-up", 0, 0x04)])

    def test_chord_encodes_press_and_release_pairs(self):
        steps = mapping.macro_steps("+KEY_LEFTCTRL +KEY_C -KEY_C -KEY_LEFTCTRL")
        self.assertEqual(steps, [
            ("key-down", 0x01, 0),
            ("key-down", 0, 0x06),
            ("key-up", 0, 0x06),
            ("key-up", 0x01, 0),
        ])

    def test_wait_token_encodes_as_delay(self):
        steps = mapping.macro_steps("KEY_A t300")
        self.assertEqual(steps[-1], ("delay", 300))

    def test_empty_macro_raises(self):
        with self.assertRaisesRegex(mapping.BindingError, "at least one event"):
            mapping.macro_steps("   ")

    def test_macro_bytes_end_with_end(self):
        data = mapping.macro_bytes("KEY_A")
        self.assertEqual(data[-1], 0xFF)

    def test_encode_rejects_macro_bindings_with_guidance(self):
        with self.assertRaisesRegex(mapping.BindingError, "macro_steps"):
            mapping.encode(Binding("macro", "KEY_A"))


if __name__ == "__main__":
    unittest.main()
