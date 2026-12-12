"""Tests for the persistent HID++ Session: sector read/write over a fake device.

The fake holds sectors in memory and answers 0x8100 memory functions the way
firmware does, including the CRC check at write-end and the offset rule for
reads. No hardware, no /dev/hidraw.
"""

import unittest

from linghub.hardware import hidpp

SECTOR_SIZE = 255
SECTOR_COUNT = 16
FEATURES = {0x8100: 12, 0x2201: 10, 0x8060: 11, 0x0005: 4}


class FakeMouse:
    """A hidraw transport backed by in-memory sectors."""

    def __init__(self, address=hidpp.WIRED):
        self.address = address
        self.sectors = {n: bytearray(b"\xff" * SECTOR_SIZE) for n in range(SECTOR_COUNT)}
        self.sectors[hidpp.ROM] = bytearray(b"\xff" * SECTOR_SIZE)
        self.current = 1
        self.mode = 1
        self.dpi_index = 0
        self.name = b"G502 HERO Gaming Mouse"
        self.busy_writes = 0          # memoryWriteEnd answers BUSY this many times
        self.corrupt_readback = False
        self.closed = 0
        self.sent: list[bytes] = []
        self._pending: list[bytes] = []
        self._write_sector: int | None = None
        self._write_buf = bytearray()

    # --- transport -------------------------------------------------------

    def write(self, data: bytes) -> None:
        self.sent.append(bytes(data))
        self._pending.extend(self._answer(bytes(data)))

    def read(self, timeout: float) -> bytes | None:
        return self._pending.pop(0) if self._pending else None

    def close(self) -> None:
        self.closed += 1

    # --- the device ------------------------------------------------------

    def _reply(self, address, feature, function_sw, *params):
        return bytes([0x11, address, feature, function_sw, *params]).ljust(20, b"\0")

    def _error(self, address, feature, function_sw, code):
        return bytes([0x11, address, 0xFF, feature, function_sw, code]).ljust(20, b"\0")

    def _answer(self, data: bytes) -> list[bytes]:
        _, address, feature, function_sw = data[0], data[1], data[2], data[3]
        if address != self.address:
            return []
        function = function_sw >> 4

        if feature == 0x00 and function == 0:
            wanted = (data[4] << 8) | data[5]
            return [self._reply(address, feature, function_sw, FEATURES.get(wanted, 0))]
        if feature == 0x00 and function == 1:
            return [self._reply(address, feature, function_sw, 4, 2)]

        index_to_id = {v: k for k, v in FEATURES.items()}
        feature_id = index_to_id.get(feature)
        if feature_id is None:
            return []

        if feature_id == 0x0005:
            if function == 0:
                return [self._reply(address, feature, function_sw, len(self.name))]
            if function == 1:
                start = data[4]
                chunk = self.name[start:start + 16]
                return [self._reply(address, feature, function_sw, *chunk)]
            return []

        if feature_id == 0x2201 and function == 1:
            # 100, step 50, 25600, terminator (after the sensor byte)
            payload = b"".join(v.to_bytes(2, "big") for v in (100, 0xE032, 25600, 0))
            return [self._reply(address, feature, function_sw, 0, *payload)]

        if feature_id == 0x8060 and function == 0:
            return [self._reply(address, feature, function_sw, 0x8B)]

        if feature_id != 0x8100:
            return []

        if function == 0:
            desc = bytes([1, 2, 1, 5, 5, 11, SECTOR_COUNT]) + SECTOR_SIZE.to_bytes(2, "big") + bytes([0x0A, 0x01])
            return [self._reply(address, feature, function_sw, *desc)]
        if function == 2:
            return [self._reply(address, feature, function_sw, self.mode)]
        if function == 1:
            self.mode = data[4]
            return [self._reply(address, feature, function_sw)]
        if function == 4:
            return [self._reply(address, feature, function_sw, self.current >> 8, self.current & 0xFF)]
        if function == 3:
            self.current = (data[4] << 8) | data[5]
            return [self._reply(address, feature, function_sw)]
        if function == 11:
            return [self._reply(address, feature, function_sw, self.dpi_index)]
        if function == 12:
            self.dpi_index = data[4]
            return [self._reply(address, feature, function_sw)]
        if function == 5:
            sector = (data[4] << 8) | data[5]
            offset = (data[6] << 8) | data[7]
            if offset > SECTOR_SIZE - 16:
                return [self._error(address, feature, function_sw, 0x02)]
            chunk = bytes(self.sectors[sector][offset:offset + 16])
            if self.corrupt_readback and sector == self._write_sector:
                chunk = bytes([chunk[0] ^ 0xFF]) + chunk[1:]
            return [self._reply(address, feature, function_sw, *chunk)]
        if function == 6:
            self._write_sector = (data[4] << 8) | data[5]
            self._write_buf = bytearray()
            return [self._reply(address, feature, function_sw)]
        if function == 7:
            self._write_buf.extend(data[4:20])
            return [self._reply(address, feature, function_sw)]
        if function == 8:
            if self.busy_writes:
                self.busy_writes -= 1
                return [self._error(address, feature, function_sw, hidpp.ERR_BUSY)]
            image = bytes(self._write_buf[:SECTOR_SIZE])
            self.sectors[self._write_sector] = bytearray(image)
            if not hidpp.crc_ok(image):
                return [self._error(address, feature, function_sw, hidpp.ERR_HARDWARE)]
            return [self._reply(address, feature, function_sw)]
        return []


def session(mouse: FakeMouse) -> hidpp.Session:
    return hidpp.Session(mouse, mouse.address, timeout=0.05, retries=1)


class CrcTests(unittest.TestCase):
    def test_check_value(self):
        self.assertEqual(hidpp.crc16(b"123456789"), 0x29B1)

    def test_seal_round_trips(self):
        sector = hidpp.seal(b"\x01\x02\x03" + b"\xff" * 252)
        self.assertTrue(hidpp.crc_ok(sector))
        self.assertEqual(len(sector), 255)


class SectorTests(unittest.TestCase):
    def test_a_sector_round_trips_through_write_and_read(self):
        mouse = FakeMouse()
        s = session(mouse)
        data = hidpp.seal(bytes(range(253)) + b"\x00\x00")
        s.write_sector(2, data)
        self.assertEqual(s.read_sector(2), data)
        self.assertEqual(bytes(mouse.sectors[2]), data)

    def test_read_realigns_the_last_chunk(self):
        mouse = FakeMouse()
        mouse.sectors[3] = bytearray(bytes(range(255)))
        s = session(mouse)
        self.assertEqual(s.read_sector(3), bytes(range(255)))

    def test_a_bad_crc_is_refused_before_writing(self):
        mouse = FakeMouse()
        s = session(mouse)
        with self.assertRaises(ValueError):
            s.write_sector(2, b"\xff" * SECTOR_SIZE)

    def test_a_bad_crc_sector_can_be_written_when_allowed(self):
        """Erased sectors are restored as they were, CRC and all."""
        mouse = FakeMouse()
        s = session(mouse)
        s.write_sector(2, b"\xff" * SECTOR_SIZE, allow_bad_crc=True)
        self.assertEqual(bytes(mouse.sectors[2]), b"\xff" * SECTOR_SIZE)

    def test_rom_and_out_of_range_sectors_are_refused(self):
        s = session(FakeMouse())
        data = hidpp.seal(b"\x00" * 253 + b"\x00\x00")
        for sector in (hidpp.ROM, hidpp.ROM + 1, SECTOR_COUNT):
            with self.subTest(sector=sector), self.assertRaises(ValueError):
                s.write_sector(sector, data)

    def test_a_wrong_length_is_refused(self):
        s = session(FakeMouse())
        with self.assertRaises(ValueError):
            s.write_sector(2, b"\x00" * 100)

    def test_a_busy_write_is_retried(self):
        mouse = FakeMouse()
        mouse.busy_writes = 1
        s = session(mouse)
        data = hidpp.seal(b"\x07" * 253 + b"\x00\x00")
        s.write_sector(2, data)
        self.assertEqual(bytes(mouse.sectors[2]), data)

    def test_a_readback_mismatch_is_an_os_error(self):
        mouse = FakeMouse()
        mouse.corrupt_readback = True
        s = session(mouse)
        data = hidpp.seal(b"\x07" * 253 + b"\x00\x00")
        with self.assertRaises(OSError):
            s.write_sector(2, data)


class InfoTests(unittest.TestCase):
    def test_onboard_info_is_parsed_and_cached(self):
        mouse = FakeMouse()
        s = session(mouse)
        info = s.onboard_info()
        self.assertEqual((info.profile_format, info.sector_size, info.sector_count), (2, 255, 16))
        self.assertTrue(info.has_gshift)
        sent = len(mouse.sent)
        s.onboard_info()
        self.assertEqual(len(mouse.sent), sent)

    def test_feature_indexes_are_resolved_once(self):
        mouse = FakeMouse()
        s = session(mouse)
        self.assertEqual(s.feature_index(0x8100), 12)
        sent = len(mouse.sent)
        self.assertEqual(s.feature_index(0x8100), 12)
        self.assertEqual(len(mouse.sent), sent)
        self.assertIsNone(s.feature_index(0x9999))

    def test_mode_and_current_profile(self):
        mouse = FakeMouse()
        s = session(mouse)
        self.assertEqual(s.get_mode(), 1)
        s.set_mode(2)
        self.assertEqual(mouse.mode, 2)
        self.assertEqual(s.get_current_profile(), 1)
        s.set_current_profile(3)
        self.assertEqual(mouse.current, 3)

    def test_device_name_is_read_in_chunks(self):
        s = session(FakeMouse())
        self.assertEqual(s.device_name(), "G502 HERO Gaming Mouse")

    def test_dpi_range_and_report_intervals(self):
        s = session(FakeMouse())
        self.assertEqual(s.dpi_range(), (100, 25600, 50))
        self.assertEqual(s.report_intervals(), [1, 2, 4, 8])

    def test_close_closes_the_transport_once(self):
        mouse = FakeMouse()
        s = session(mouse)
        s.close()
        s.close()
        self.assertEqual(mouse.closed, 1)


if __name__ == "__main__":
    unittest.main()
