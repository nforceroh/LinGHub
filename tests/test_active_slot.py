"""Tests for deciding the active slot from the mouse's own answer.

There is no second source any more: the mouse is asked over HID++ and its
answer (or its silence) is the whole story.
"""

import unittest

from linghub.hardware import hidpp
from linghub.hardware.active_slot import ActiveSlotReader, NoReading, Reason
from linghub.hardware.failures import SlotUnknown


class FakeMouse:
    def __init__(self, slot=1):
        self.slot = slot
        self.error: Exception | None = None

    def active_slot(self):
        if self.error is not None:
            raise self.error
        return self.slot


def reader(mouse=None):
    return ActiveSlotReader(mouse if mouse is not None else FakeMouse())


class ReaderTests(unittest.TestCase):
    def test_the_mouse_answer_is_the_slot(self):
        import asyncio
        self.assertEqual(asyncio.run(reader().read()), 1)

    def test_can_read_says_whether_there_is_a_mouse_to_ask(self):
        self.assertTrue(reader().can_read)
        self.assertFalse(ActiveSlotReader(None).can_read)

    def test_a_silent_mouse_leaves_the_slot_unknown(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = hidpp.NoReply("asleep")
        with self.assertRaises(SlotUnknown):
            asyncio.run(reader(mouse).read())

    def test_an_erroring_mouse_leaves_the_slot_unknown(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = hidpp.HidppError(0x05, 12, 4)
        with self.assertRaises(SlotUnknown):
            asyncio.run(reader(mouse).read())

    def test_host_mode_leaves_the_slot_unknown_and_warns_once(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = hidpp.HostMode("host")
        r = reader(mouse)
        with self.assertLogs("linghub.hardware.active_slot", "WARNING") as logs:
            with self.assertRaises(SlotUnknown):
                asyncio.run(r.read())
            with self.assertRaises(SlotUnknown):
                asyncio.run(r.read())
        self.assertEqual(len(logs.output), 1)

    def test_a_refused_node_is_unknown_and_warns_once(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = PermissionError("denied")
        r = reader(mouse)
        with self.assertLogs("linghub.hardware.active_slot", "WARNING") as logs:
            with self.assertRaises(SlotUnknown):
                asyncio.run(r.read())
            with self.assertRaises(SlotUnknown):
                asyncio.run(r.read())
        self.assertEqual(len(logs.output), 1)

    def test_access_coming_back_rearms_the_warning(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = PermissionError("denied")
        r = reader(mouse)
        with self.assertRaises(SlotUnknown):
            asyncio.run(r.read())
        mouse.error = None
        self.assertEqual(asyncio.run(r.read()), 1)
        mouse.error = PermissionError("denied")
        with self.assertLogs("linghub.hardware.active_slot", "WARNING"):
            with self.assertRaises(SlotUnknown):
                asyncio.run(r.read())

    def test_without_a_mouse_reader_the_slot_is_unknown(self):
        import asyncio
        with self.assertRaises(SlotUnknown):
            asyncio.run(ActiveSlotReader(None).read())

    def test_a_gone_node_is_a_lost_mouse(self):
        """OSError propagates: the daemon reconnects, it does not guess."""
        import asyncio
        for error in (FileNotFoundError(2, "gone"), OSError(19, "no such device")):
            with self.subTest(error=error):
                mouse = FakeMouse()
                mouse.error = error
                with self.assertRaises(OSError):
                    asyncio.run(reader(mouse).read())


class ReadingsTests(unittest.TestCase):
    def test_the_mouse_answer(self):
        import asyncio
        readings = asyncio.run(reader(FakeMouse(slot=2)).readings())
        self.assertEqual(readings.answer, 2)
        self.assertIsNone(readings.believed)

    def test_no_answer(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = hidpp.NoReply("asleep")
        readings = asyncio.run(reader(mouse).readings())
        self.assertIsInstance(readings.answer, NoReading)
        self.assertEqual(readings.answer.reason, Reason.NO_ANSWER)

    def test_host_mode(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = hidpp.HostMode("host")
        readings = asyncio.run(reader(mouse).readings())
        self.assertEqual(readings.answer.reason, Reason.HOST_MODE)

    def test_no_permission(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = PermissionError("denied")
        readings = asyncio.run(reader(mouse).readings())
        self.assertEqual(readings.answer.reason, Reason.NO_PERMISSION)

    def test_an_unconfirmed_node(self):
        import asyncio
        readings = asyncio.run(ActiveSlotReader(None).readings())
        self.assertEqual(readings.answer.reason, Reason.UNCONFIRMED_NODE)

    def test_a_hidpp_error_is_no_answer(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = hidpp.HidppError(0x05, 12, 4)
        readings = asyncio.run(reader(mouse).readings())
        self.assertEqual(readings.answer.reason, Reason.NO_ANSWER)

    def test_a_gone_node_still_propagates(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = OSError("gone")
        with self.assertRaises(OSError):
            asyncio.run(reader(mouse).readings())

    def test_readings_log_nothing(self):
        import asyncio
        mouse = FakeMouse()
        mouse.error = hidpp.NoReply("asleep")
        with self.assertNoLogs("linghub.hardware.active_slot", "DEBUG"):
            asyncio.run(reader(mouse).readings())


if __name__ == "__main__":
    unittest.main()
