"""Tests for HidppMouse against an in-memory sector device.

The fake transport holds sectors and answers 0x8100 the way firmware does,
so apply() can be exercised end to end without hardware.
"""

import asyncio
import unittest

from linghub.domain.profile import Binding, Profile
from linghub.hardware import hidpp, onboard
from linghub.hardware.failures import LoadRefused, MouseLost, SlotUnknown
from linghub.hardware.hidpp_mouse import HidppMouse

SECTOR_SIZE = 255


def blank_profile_sector() -> bytes:
    data = bytearray(b"\xff" * SECTOR_SIZE)
    data[0] = 1
    data[1] = 0
    data[2] = 0
    for i, dpi in enumerate((400, 800, 1600, 3200, 6400)):
        data[3 + 2 * i:5 + 2 * i] = dpi.to_bytes(2, "little")
    for i in range(16):
        data[32 + 4 * i:36 + 4 * i] = b"\xff\xff\xff\xff"
        data[96 + 4 * i:100 + 4 * i] = b"\xff\xff\xff\xff"
    data[32:36] = bytes([0x80, 0x01, 0x00, 0x01])
    data[208:219] = bytes([0x03, 0, 0, 0, 0, 0]) + (8000).to_bytes(2, "big") + bytes([0, 0, 0])
    data[219:230] = bytes([0x03, 0, 0, 0, 0, 0]) + (8000).to_bytes(2, "big") + bytes([0, 0, 0])
    data[230:241] = data[208:219]
    data[241:252] = data[219:230]
    return hidpp.seal(bytes(data))


def directory_sector(entries) -> bytes:
    data = bytearray(b"\xff" * SECTOR_SIZE)
    block = b"".join(e.encode() for e in entries) + b"\xff\xff\x00\x00"
    data[:len(block)] = block
    return hidpp.seal(bytes(data))


class FakeDevice:
    """In-memory sectors behind a hidraw-shaped transport."""

    FEATURES = {0x8100: 12, 0x2201: 10, 0x8060: 11, 0x0005: 4}

    def __init__(self, *, erased=False):
        self.sectors = {n: bytearray(b"\xff" * SECTOR_SIZE) for n in range(16)}
        self.sectors[hidpp.ROM] = bytearray(directory_sector(
            [onboard.DirEntry(0x0101 + i, True, 0xFF) for i in range(5)]
        ))
        for i in range(5):
            self.sectors[hidpp.ROM + 1 + i] = bytearray(blank_profile_sector())
        if not erased:
            self.sectors[0] = bytearray(directory_sector(
                [onboard.DirEntry(n, True) for n in range(1, 6)]
            ))
            for n in range(1, 6):
                self.sectors[n] = bytearray(blank_profile_sector())
        self.current = 1
        self.mode = 1
        self.dpi_index = 0
        self.name = b"G502 HERO Gaming Mouse"
        self.closed = 0
        self._pending: list[bytes] = []
        self._write_sector = None
        self._write_buf = bytearray()

    def write(self, data: bytes) -> None:
        self._pending.extend(self._answer(bytes(data)))

    def read(self, timeout: float) -> bytes | None:
        return self._pending.pop(0) if self._pending else None

    def close(self) -> None:
        self.closed += 1

    def _reply(self, feature, function_sw, *params):
        return bytes([0x11, hidpp.WIRED, feature, function_sw, *params]).ljust(20, b"\0")

    def _error(self, feature, function_sw, code):
        return bytes([0x11, hidpp.WIRED, 0xFF, feature, function_sw, code]).ljust(20, b"\0")

    def _answer(self, data: bytes) -> list[bytes]:
        _, _, feature, function_sw = data[0], data[1], data[2], data[3]
        function = function_sw >> 4
        if feature == 0x00 and function == 0:
            wanted = (data[4] << 8) | data[5]
            return [self._reply(feature, function_sw, self.FEATURES.get(wanted, 0))]
        if feature == 0x00 and function == 1:
            return [self._reply(feature, function_sw, 4, 2)]
        index_to_id = {v: k for k, v in self.FEATURES.items()}
        feature_id = index_to_id.get(feature)
        if feature_id == 0x0005:
            if function == 0:
                return [self._reply(feature, function_sw, len(self.name))]
            start = data[4]
            return [self._reply(feature, function_sw, *self.name[start:start + 16])]
        if feature_id == 0x2201 and function == 1:
            payload = b"".join(v.to_bytes(2, "big") for v in (100, 0xE032, 25600, 0))
            return [self._reply(feature, function_sw, 0, *payload)]
        if feature_id == 0x8060 and function == 0:
            return [self._reply(feature, function_sw, 0x8B)]
        if feature_id != 0x8100:
            return []
        if function == 0:
            desc = bytes([1, 2, 1, 5, 5, 11, 16]) + SECTOR_SIZE.to_bytes(2, "big") + bytes([0x0A, 0x01])
            return [self._reply(feature, function_sw, *desc)]
        if function == 2:
            return [self._reply(feature, function_sw, self.mode)]
        if function == 1:
            self.mode = data[4]
            return [self._reply(feature, function_sw)]
        if function == 4:
            return [self._reply(feature, function_sw, self.current >> 8, self.current & 0xFF)]
        if function == 3:
            self.current = (data[4] << 8) | data[5]
            return [self._reply(feature, function_sw)]
        if function == 11:
            return [self._reply(feature, function_sw, self.dpi_index)]
        if function == 12:
            self.dpi_index = data[4]
            return [self._reply(feature, function_sw)]
        if function == 5:
            sector = (data[4] << 8) | data[5]
            offset = (data[6] << 8) | data[7]
            if offset > SECTOR_SIZE - 16:
                return [self._error(feature, function_sw, 0x02)]
            chunk = bytes(self.sectors[sector][offset:offset + 16])
            return [self._reply(feature, function_sw, *chunk)]
        if function == 6:
            self._write_sector = (data[4] << 8) | data[5]
            self._write_buf = bytearray()
            return [self._reply(feature, function_sw)]
        if function == 7:
            self._write_buf.extend(data[4:20])
            return [self._reply(feature, function_sw)]
        if function == 8:
            image = bytes(self._write_buf[:SECTOR_SIZE])
            self.sectors[self._write_sector] = bytearray(image)
            if not hidpp.crc_ok(image):
                return [self._error(feature, function_sw, hidpp.ERR_HARDWARE)]
            return [self._reply(feature, function_sw)]
        return []


def make_mouse(device: FakeDevice) -> HidppMouse:
    session = hidpp.Session(device, hidpp.WIRED, timeout=0.05, retries=1)
    return HidppMouse(session, name="G502 HERO Gaming Mouse", node="/dev/hidraw0")


def desktop_profile(**kw) -> Profile:
    base = dict(
        name="desktop",
        report_rate=1000,
        resolutions=({"dpi": 800, "default": True}, {"dpi": 1600}),
        bindings={0: Binding("button", 1), 3: Binding("key", "KEY_F")},
        leds=({"index": 0, "mode": "on", "color": [255, 0, 0]},
              {"index": 1, "mode": "on", "color": [255, 0, 0]}),
    )
    base.update(kw)
    return Profile(**base)


class ApplyTests(unittest.TestCase):
    def test_apply_writes_profile_and_activates_slot(self):
        device = FakeDevice()
        mouse = make_mouse(device)
        result = asyncio.run(mouse.apply(desktop_profile(), 0))
        self.assertEqual(device.current, 1)
        written = onboard.Profile.decode(bytes(device.sectors[1]))
        self.assertEqual(written.dpi[:2], [800, 1600])
        self.assertEqual(written.buttons[3], onboard.Key(0, 0x09))
        self.assertEqual(written.leds[0].effect, 0x01)
        self.assertIn("profile", result.changed)

    def test_apply_to_gaming_slot(self):
        device = FakeDevice()
        mouse = make_mouse(device)
        profile = desktop_profile(name="game", games=())
        # is_desktop is about games; slot is the caller's choice regardless.
        asyncio.run(mouse.apply(profile, 1))
        self.assertEqual(device.current, 2)

    def test_a_macro_binding_stores_a_sector_and_points_at_it(self):
        device = FakeDevice()
        mouse = make_mouse(device)
        profile = desktop_profile(bindings={4: Binding("macro", "KEY_A")})
        asyncio.run(mouse.apply(profile, 0))
        written = onboard.Profile.decode(bytes(device.sectors[1]))
        self.assertIsInstance(written.buttons[4], onboard.Macro)
        page = written.buttons[4].page
        self.assertGreaterEqual(page, 6)
        self.assertTrue(hidpp.crc_ok(bytes(device.sectors[page])))

    def test_an_erased_mouse_gets_factory_profiles_copied_first(self):
        device = FakeDevice(erased=True)
        mouse = make_mouse(device)
        asyncio.run(mouse.apply(desktop_profile(), 0))
        directory = onboard.Directory.decode(bytes(device.sectors[0]))
        self.assertIsNotNone(directory)
        self.assertEqual(len(directory.entries), 5)
        self.assertEqual(device.current, 1)

    def test_an_unencodable_binding_is_refused(self):
        device = FakeDevice()
        mouse = make_mouse(device)
        profile = desktop_profile(bindings={0: Binding("special", "doubleclick")})
        with self.assertRaises(LoadRefused):
            asyncio.run(mouse.apply(profile, 0))

    def test_active_slot_reads_the_mouse(self):
        device = FakeDevice()
        device.current = 2
        mouse = make_mouse(device)
        self.assertEqual(asyncio.run(mouse.active_slot()), 1)

    def test_host_mode_is_slot_unknown(self):
        device = FakeDevice()
        device.mode = 2
        mouse = make_mouse(device)
        with self.assertRaises(SlotUnknown):
            asyncio.run(mouse.active_slot())


if __name__ == "__main__":
    unittest.main()
