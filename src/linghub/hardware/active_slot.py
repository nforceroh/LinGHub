"""Decide the active slot: the mouse's answer, and only the mouse's.

The rules from #2 (ADR-0010, as amended by the HID++ conversion):

- A node that is gone (OSError) is a lost mouse: it propagates, and the
  daemon reconnects.
- A mouse that is silent or answers with an error leaves the slot unknown:
  SlotUnknown, which is neither drift nor a lost mouse.
- A node the user may not open leaves the slot unknown, with one warning.
- Host mode leaves the slot unknown, with one warning.

There is no second source any more: writes and reads both go to the mouse
over HID++, so there is no cached belief to fall back to.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from dataclasses import dataclass
from typing import Protocol, assert_never

from . import hidpp
from .failures import SlotUnknown

logger = logging.getLogger(__name__)


class MouseSlot(Protocol):
    def active_slot(self) -> int: ...


class Reason(enum.Enum):
    """Why the mouse could not say which slot it is on."""

    UNCONFIRMED_NODE = "unconfirmed node"
    NO_PERMISSION = "no permission"
    HOST_MODE = "host mode"
    NO_ANSWER = "no answer"


@dataclass(frozen=True)
class NoReading:
    """The mouse could not say which slot it is on, and why."""

    reason: Reason
    detail: str = ""


@dataclass(frozen=True)
class SlotReadings:
    """What the mouse said about the active slot, without a verdict.

    `answer` is the mouse's slot, or a NoReading saying why it couldn't say.
    `believed` is kept for callers that still carry the field; it is always
    None now that there is no second source.
    """

    answer: int | NoReading
    believed: int | None = None


class ActiveSlotReader:
    """Reads the active slot once per check, applying the rules above."""

    def __init__(self, mouse: MouseSlot | None):
        """`mouse` is None when no node could be confirmed, leaving the
        slot unknown on every check."""
        self._mouse = mouse
        self._refused = False
        self._host_mode = False

    @property
    def can_read(self) -> bool:
        """True when there is a mouse to ask."""
        return self._mouse is not None

    async def readings(self) -> SlotReadings:
        """The mouse's answer, and why it couldn't give one if it couldn't.

        Decides nothing and logs nothing: `read` applies the daemon's rules
        on top, and `linghub status` shows the answer as it is (#5).
        A gone node still raises OSError: that is a lost mouse, not a reading.
        """
        if self._mouse is None:
            return SlotReadings(NoReading(Reason.UNCONFIRMED_NODE))
        try:
            # Off the event loop: a silent mouse costs a timeout, and the
            # daemon's D-Bus interface must keep answering meanwhile.
            actual = await asyncio.to_thread(self._mouse.active_slot)
        except PermissionError as exc:
            return SlotReadings(NoReading(Reason.NO_PERMISSION, str(exc)))
        except hidpp.HostMode as exc:
            return SlotReadings(NoReading(Reason.HOST_MODE, str(exc)))
        except (hidpp.NoReply, hidpp.HidppError) as exc:
            return SlotReadings(NoReading(Reason.NO_ANSWER, str(exc)))
        return SlotReadings(actual)

    async def read(self) -> int | None:
        """The active slot by the daemon's rules, logging each change once."""
        readings = await self.readings()

        if isinstance(readings.answer, NoReading):
            return self._without_an_answer(readings)

        self._refused = False
        self._host_mode = False
        return readings.answer

    def _without_an_answer(self, readings: SlotReadings) -> int | None:
        """The daemon's verdict when the mouse could not say, logging once."""
        no_reading = readings.answer
        assert isinstance(no_reading, NoReading)
        match no_reading.reason:
            case Reason.UNCONFIRMED_NODE:
                raise SlotUnknown("the device node could not be confirmed")
            case Reason.NO_PERMISSION:
                if not self._refused:
                    logger.warning(
                        "permission to read the mouse was refused (%s); "
                        "install the udev rule that grants access", no_reading.detail,
                    )
                    self._refused = True
                raise SlotUnknown("no permission to read the mouse")
            case Reason.HOST_MODE:
                if not self._host_mode:
                    logger.warning(
                        "the mouse is in host mode, so no slot is active; "
                        "another tool may have taken it over"
                    )
                    self._host_mode = True
                raise SlotUnknown("the mouse is in host mode")
            case Reason.NO_ANSWER:
                logger.debug("the mouse did not say which slot it is on: %s", no_reading.detail)
                raise SlotUnknown(no_reading.detail)
            case _:
                assert_never(no_reading.reason)
