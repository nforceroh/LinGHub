"""The Mouse seam speaks one failure vocabulary (#8).

Whatever fails underneath (hidraw, the encoder, the firmware), the public
methods of HidppMouse raise only the family in `hardware.failures`, so the
daemon can match on meaning instead of on exception base classes.
"""

import unittest

from linghub.hardware import failures, hidpp
from linghub.hardware.failures import (
    LoadRefused, MouseAbsent, MouseFailure, MouseLost, MouseMisconfigured, SlotUnknown,
)
from linghub.hardware.hidpp_mouse import HidppMouse

from .test_hidpp_mouse import FakeDevice, desktop_profile, make_mouse


class FamilyTests(unittest.TestCase):
    def test_every_outcome_is_in_the_family(self):
        for outcome in (MouseAbsent, MouseMisconfigured, MouseLost, LoadRefused, SlotUnknown):
            with self.subTest(outcome=outcome.__name__):
                self.assertTrue(issubclass(outcome, MouseFailure))

    def test_the_family_is_not_what_lower_modules_raise(self):
        """Not RuntimeError or OSError, so nothing joins it by accident."""
        self.assertFalse(issubclass(MouseFailure, (RuntimeError, OSError, ValueError)))

    def test_slot_unknown_is_the_same_class_everywhere(self):
        from linghub.hardware import active_slot

        self.assertIs(active_slot.SlotUnknown, failures.SlotUnknown)


class FailingSession:
    """A session whose every call raises `error`."""

    def __init__(self, error):
        self.error = error

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise self.error
        return fail


class TranslationTests(unittest.TestCase):
    def _mouse(self, error) -> HidppMouse:
        return HidppMouse(FailingSession(error), name="G502", node="/dev/hidraw0")

    def test_a_gone_node_is_a_lost_mouse_on_apply(self):
        import asyncio
        mouse = self._mouse(OSError("gone"))
        with self.assertRaises(MouseLost):
            asyncio.run(mouse.apply(desktop_profile(), 0))

    def test_a_gone_node_is_a_lost_mouse_on_active_slot(self):
        import asyncio
        mouse = self._mouse(OSError("gone"))
        with self.assertRaises(MouseLost):
            asyncio.run(mouse.active_slot())

    def test_a_silent_mouse_is_slot_unknown_not_lost(self):
        import asyncio
        mouse = self._mouse(hidpp.NoReply("asleep"))
        with self.assertRaises(SlotUnknown):
            asyncio.run(mouse.active_slot())

    def test_a_firmware_error_on_apply_is_refused(self):
        import asyncio
        mouse = self._mouse(hidpp.HidppError(0x02, 12, 5))
        with self.assertRaises(LoadRefused):
            asyncio.run(mouse.apply(desktop_profile(), 0))

    def test_an_unencodable_binding_is_refused(self):
        import asyncio
        from linghub.domain.profile import Binding
        device = FakeDevice()
        mouse = make_mouse(device)
        profile = desktop_profile(bindings={0: Binding("special", "doubleclick")})
        with self.assertRaises(LoadRefused):
            asyncio.run(mouse.apply(profile, 0))


if __name__ == "__main__":
    unittest.main()
