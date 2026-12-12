"""Tests for the onboard profile codec: byte-exact round trips.

A synthetic sector with distinctive bytes in the gaps proves that decoding
and re-encoding preserves everything LinGHub does not model.
"""

import unittest

from linghub.hardware import hidpp, onboard


def synthetic_sector() -> bytes:
    """A 255-byte profile sector with a marker byte in every gap."""
    data = bytearray(b"\xA5" * 255)
    data[0] = 1            # 1000 Hz
    data[1] = 1            # default DPI index 1
    data[2] = 0            # shift DPI index 0
    for i, dpi in enumerate((400, 800, 1600, 3200, 0)):
        data[3 + 2 * i:5 + 2 * i] = dpi.to_bytes(2, "little")
    data[13:16] = bytes((10, 20, 30))
    data[17] = 1           # angle snapping on
    bindings = [
        bytes([0x80, 0x01, 0x00, 0x01]),   # left
        bytes([0x80, 0x01, 0x00, 0x02]),   # right
        bytes([0x80, 0x02, 0x01, 0x1C]),   # Ctrl+Y
        bytes([0x80, 0x03, 0x00, 0xE9]),   # volume up
        bytes([0x90, 0x07, 0xFF, 0xFF]),   # DPI shift, factory reserved bytes
        bytes([0x00, 0x09, 0x00, 0x40]),   # macro @ sector 9 offset 64
        bytes([0x80, 0x00, 0xFF, 0xFF]),   # disabled
        bytes([0xFF, 0xFF, 0xFF, 0xFF]),   # unassigned
    ]
    for i, b in enumerate(bindings):
        data[32 + 4 * i:36 + 4 * i] = b
    for i in range(8, 16):
        data[32 + 4 * i:36 + 4 * i] = b"\xff\xff\xff\xff"
    for i in range(16):
        data[96 + 4 * i:100 + 4 * i] = b"\xff\xff\xff\xff"
    data[96:100] = bytes([0x90, 0x03, 0x00, 0x00])  # G-Shift layer: DPI up
    data[160:208] = "Desktop".encode("utf-16-le").ljust(48, b"\0")
    # LED blocks: fixed red, breathing green, cycle, off
    data[208:219] = bytes([0x01, 255, 0, 0, 9, 9, 9, 9, 9, 9, 9])
    data[219:230] = bytes([0x0A, 0, 255, 0]) + (4000).to_bytes(2, "big") + bytes([0, 50, 9, 9, 9])
    data[230:241] = bytes([0x03, 0, 0, 0, 0, 0]) + (8000).to_bytes(2, "big") + bytes([0, 9, 9])
    data[241:252] = bytes(11)
    return hidpp.seal(bytes(data))


class RoundTripTests(unittest.TestCase):
    def test_an_unmodified_profile_reencodes_byte_for_byte(self):
        sector = synthetic_sector()
        profile = onboard.Profile.decode(sector)
        self.assertEqual(profile.encode(), sector)

    def test_fields_decode(self):
        p = onboard.Profile.decode(synthetic_sector())
        self.assertEqual(p.report_rate_hz, 1000)
        self.assertEqual(p.default_dpi_index, 1)
        self.assertEqual(p.dpi, [400, 800, 1600, 3200, 0])
        self.assertEqual(p.dpi_levels(), [(0, 400), (1, 800), (2, 1600), (3, 3200)])
        self.assertEqual(p.color, (10, 20, 30))
        self.assertEqual(p.angle_snapping, 1)
        self.assertEqual(p.name, "Desktop")
        self.assertEqual(p.label, "Desktop")

    def test_bindings_decode(self):
        p = onboard.Profile.decode(synthetic_sector())
        self.assertEqual(p.buttons[0], onboard.MouseButton(1))
        self.assertEqual(p.buttons[2], onboard.Key(0x01, 0x1C))
        self.assertEqual(p.buttons[3], onboard.Consumer(0xE9))
        self.assertEqual(p.buttons[4], onboard.Special(0x07, arg=0xFF, reserved=0xFF))
        self.assertEqual(p.buttons[5], onboard.Macro(9, 64))
        self.assertIsInstance(p.buttons[6], onboard.Disabled)
        self.assertIsInstance(p.buttons[7], onboard.Unassigned)
        self.assertEqual(p.gshift[0], onboard.Special(0x03, arg=0, reserved=0))

    def test_an_edit_preserves_unknown_bytes_and_reseals(self):
        sector = synthetic_sector()
        p = onboard.Profile.decode(sector)
        p.dpi[0] = 500
        p.buttons[0] = onboard.MouseButton(2)
        out = p.encode()
        self.assertTrue(hidpp.crc_ok(out))
        # Gaps LinGHub does not model keep their marker bytes.
        self.assertEqual(out[18:32], sector[18:32])
        self.assertEqual(out[252], sector[252])
        again = onboard.Profile.decode(out)
        self.assertEqual(again.dpi[0], 500)
        self.assertEqual(again.buttons[0], onboard.MouseButton(2))

    def test_led_effects_decode_and_encode(self):
        p = onboard.Profile.decode(synthetic_sector())
        self.assertEqual(p.leds[0].describe(), "fixed #ff0000")
        self.assertEqual(p.leds[1].period_ms, 4000)
        self.assertEqual(p.leds[1].brightness, 50)
        self.assertEqual(p.alt_leds[0].period_ms, 8000)
        self.assertEqual(p.alt_leds[0].brightness, 100)

    def test_changing_an_led_effect_type_drops_stale_bytes(self):
        p = onboard.Profile.decode(synthetic_sector())
        p.leds[0] = onboard.LedEffect.breathing((0, 0, 255), 2000, 80)
        out = p.encode()
        again = onboard.Profile.decode(out)
        self.assertEqual(again.leds[0].effect, 0x0A)
        self.assertEqual(again.leds[0].color, (0, 0, 255))
        self.assertEqual(again.leds[0].brightness, 80)

    def test_unnamed_and_ghub_placeholder_names(self):
        sector = bytearray(synthetic_sector())
        sector[160:208] = b"\xff" * 48
        p = onboard.Profile.decode(hidpp.seal(bytes(sector)))
        self.assertIsNone(p.name)
        self.assertIsNone(p.label)
        sector[160:208] = onboard.GHUB_DEFAULT_NAME.encode("utf-16-le").ljust(48, b"\0")
        p = onboard.Profile.decode(hidpp.seal(bytes(sector)))
        self.assertIsNone(p.label)


class DirectoryTests(unittest.TestCase):
    def _directory_sector(self, entries) -> bytes:
        data = bytearray(b"\xff" * 255)
        block = b"".join(e.encode() for e in entries) + b"\xff\xff\x00\x00"
        data[:len(block)] = block
        return hidpp.seal(bytes(data))

    def test_round_trip(self):
        entries = [onboard.DirEntry(1, True), onboard.DirEntry(2, True), onboard.DirEntry(3, False)]
        sector = self._directory_sector(entries)
        decoded = onboard.Directory.decode(sector)
        self.assertEqual(decoded.entries, entries)
        self.assertEqual(decoded.encode(255), sector)

    def test_an_erased_sector_is_no_directory(self):
        self.assertIsNone(onboard.Directory.decode(b"\xff" * 255))
        self.assertIsNone(onboard.Directory.decode(b"\x00" * 255))

    def test_disabling_an_entry_rewrites_only_its_byte(self):
        entries = [onboard.DirEntry(1, True), onboard.DirEntry(2, True)]
        sector = self._directory_sector(entries)
        decoded = onboard.Directory.decode(sector)
        decoded.entries[1].enabled = False
        out = decoded.encode(255)
        self.assertTrue(hidpp.crc_ok(out))
        self.assertEqual(onboard.Directory.decode(out).entries[1].enabled, False)
        self.assertEqual(out[6], 0)  # second entry's enabled byte (entries are 4 bytes)


if __name__ == "__main__":
    unittest.main()
