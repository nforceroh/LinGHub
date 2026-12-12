"""Talk to the mouse over HID++ 2.0 (#2, ADR-0010; writes added later).

ratbagd answers "which profile is active" from what it has cached, and was
wrong three times in one day: once saying slot 1 while the mouse sat on 0,
and twice saying the disabled slot 2 after a KVM switch. This module asks the
mouse itself, using the onboard profiles feature (0x8100). `OnboardProfiles`
only reads the active slot; `Session` is the persistent, write-capable
connection the HID++ mouse adapter is built on.

The hidraw node is shared. ratbagd (software id 0x8) and the kernel (0x1)
send requests on it too, and every reader sees every reply, so a reply is
ours only if it carries our software id and answers the request we sent.

`OnboardProfiles` opens the node for each read and closes it straight after:
a KVM switch deletes it, and a file descriptor kept open on a deleted node
is exactly the stale-holder problem `diagnose` warns about. `Session` holds
its node open instead and treats any `OSError` as a lost mouse, so the
caller rediscovers rather than retrying on a dead descriptor.
"""

from __future__ import annotations

import os
import re
import select
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

# Ours, distinct from libratbag's 0x8 and the kernel's 0x1.
SOFTWARE_ID = 0x0A

ONBOARD_PROFILES = 0x8100
ADJUSTABLE_DPI = 0x2201
REPORT_RATE = 0x8060
COLOR_LED_EFFECTS = 0x8070
DEVICE_NAME = 0x0005
WIRED = 0xFF        # a mouse on its own USB cable answers at the node's own address
RECEIVER = 0x01     # a mouse paired to a receiver is device 1 behind it
ROM = 0x0100        # memory type 1: read-only factory profiles

_SHORT, _LONG = 0x10, 0x11
_SIZES = {_SHORT: 7, _LONG: 20}
_HIDPP10_ERROR = 0x8F
_HIDPP20_ERROR = 0xFF

ERR_BUSY = 0x08
ERR_HARDWARE = 0x04

_ROOT = 0x00
_GET_FEATURE = 0
_GET_PROTOCOL = 1
_GET_DESCRIPTION = 0
_SET_MODE = 1
_GET_ONBOARD_MODE = 2
_SET_CURRENT_PROFILE = 3
_GET_CURRENT_PROFILE = 4
_MEMORY_READ = 5
_MEMORY_ADDR_WRITE = 6
_MEMORY_WRITE = 7
_MEMORY_WRITE_END = 8
_GET_CURRENT_DPI_INDEX = 11
_SET_CURRENT_DPI_INDEX = 12
_HOST_MODE = 2
_ONBOARD_MODE = 1

_NODE_NAME = re.compile(r"^hidraw\d+$")
_LOGITECH = "0000046D"

# The kernel's name for a G502, as seen in sysfs. Used only when ratbagd
# reports no G502, to decide whether the mouse is really away or ratbagd
# missed it. The product ids are not spelled out: the kernel already names
# the device, and a list here would drift from the models in the field.
_G502_NAME = re.compile(r"Logitech G502\b")


class NoReply(Exception):
    """The mouse did not answer in time: asleep, out of range, or busy.

    Not a RuntimeError or OSError, which the daemon reads as a lost mouse.
    """


class HidppError(Exception):
    """The mouse, or the receiver in front of it, answered with an error."""

    def __init__(self, code: int, feature_index: int, function: int):
        self.code = code
        self.feature_index = feature_index
        self.function = function
        super().__init__(
            f"HID++ error 0x{code:02X} on feature index {feature_index} function {function}"
        )


class HostMode(Exception):
    """The mouse is in host mode, so no stored slot is active.

    LinGHub only works in onboard mode; host mode means another tool has
    taken the mouse over.
    """


class NodeMismatch(Exception):
    """The node the ratbagd path names cannot be confirmed as a Logitech device."""


class NodeGone(Exception):
    """The node the ratbagd path names no longer exists.

    ratbagd lags the kernel by about 2 s when a device goes, so for a moment
    it still lists a mouse whose node the kernel has removed. The mouse is
    gone, not unconfirmed. Deliberately not a NodeMismatch.
    """


class Transport(Protocol):
    def write(self, data: bytes) -> None: ...

    def read(self, timeout: float) -> bytes | None: ...

    def close(self) -> None: ...


class HidrawTransport:
    """A hidraw node, opened for one read."""

    def __init__(self, path: Path):
        # PermissionError and FileNotFoundError surface from here unchanged:
        # the caller tells a refused node from a gone one.
        self._fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    def write(self, data: bytes) -> None:
        os.write(self._fd, data)

    def read(self, timeout: float) -> bytes | None:
        ready, _, _ = select.select([self._fd], [], [], max(timeout, 0))
        if not ready:
            return None
        try:
            return os.read(self._fd, 64)
        except BlockingIOError:
            return None

    def close(self) -> None:
        os.close(self._fd)


def _hid_fields(node: Path) -> dict[str, str]:
    """The `KEY=VALUE` lines of one hidraw node's uevent; empty if unreadable."""
    try:
        text = (node / "device" / "uevent").read_text()
    except OSError:
        return {}
    fields = {}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        fields[key] = value
    return fields


def g502_nodes(sys_root: Path = Path("/sys/class/hidraw")) -> list[Path]:
    """The hidraw nodes the kernel names as a Logitech G502.

    Only used to explain a ratbagd that found no mouse: it answers "is a G502
    present in the kernel at all?", which ratbagd's device list cannot. Never
    used to pick a device to write to (ADR-0010).
    """
    try:
        nodes = sorted(sys_root.iterdir())
    except OSError:
        return []
    found = []
    for node in nodes:
        if not _NODE_NAME.match(node.name):
            continue
        fields = _hid_fields(node)
        if _LOGITECH not in fields.get("HID_ID", "").upper():
            continue
        if _G502_NAME.search(fields.get("HID_NAME", "")):
            found.append(node)
    return found


def node_for(device_path: str, sys_root: Path = Path("/sys/class/hidraw")) -> Path:
    """The /dev node behind a ratbagd device path, checked to be Logitech.

    ratbagd names its device objects after the hidraw node. That is how it
    behaves, not a promise, so the node is checked: if the name ever stops
    meaning that, this refuses rather than reading another device.
    """
    name = device_path.rstrip("/").rsplit("/", 1)[-1]
    if not _NODE_NAME.match(name):
        raise NodeMismatch(f"{device_path} does not name a hidraw node")
    if not (sys_root / name).exists():
        raise NodeGone(f"{name} is no longer in sysfs")
    try:
        uevent = (sys_root / name / "device" / "uevent").read_text()
    except OSError as exc:
        raise NodeMismatch(f"cannot read {name} in sysfs: {exc}") from exc
    hid_id = next(
        (line.split("=", 1)[1] for line in uevent.splitlines() if line.startswith("HID_ID=")),
        "",
    )
    if _LOGITECH not in hid_id.upper().split(":"):
        raise NodeMismatch(f"{name} is not a Logitech device (HID_ID={hid_id or 'missing'})")
    return Path("/dev") / name


class OnboardProfiles:
    """The onboard profiles feature of one mouse, reached through a node.

    The device address and the feature's index are found on the first read
    and kept: they hold for as long as this connection to the mouse does.
    """

    def __init__(self, open_transport: Callable[[], Transport], timeout: float = 0.5):
        self._open = open_transport
        self._timeout = timeout
        self._address: int | None = None
        self._feature: int | None = None

    def active_slot(self) -> int:
        """The slot the mouse is on.

        Raises NoReply, HidppError or HostMode when the mouse cannot say,
        and OSError when the node cannot be opened or used.
        """
        transport = self._open()
        try:
            if self._address is None:
                self._address, self._feature = self._find(transport)
            mode = self._request(transport, self._address, self._feature, _GET_ONBOARD_MODE)[0]
            if mode == _HOST_MODE:
                raise HostMode("the mouse is in host mode")
            reply = self._request(transport, self._address, self._feature, _GET_CURRENT_PROFILE)
        finally:
            transport.close()
        number = (reply[0] << 8) | reply[1]
        return number - 1

    def _find(self, transport: Transport) -> tuple[int, int]:
        """Which address answers, and where it keeps the 0x8100 feature."""
        failure: Exception = NoReply("no address answered")
        for address in (WIRED, RECEIVER):
            try:
                params = self._request(
                    transport, address, _ROOT, _GET_FEATURE,
                    bytes([ONBOARD_PROFILES >> 8, ONBOARD_PROFILES & 0xFF]),
                )
            except (NoReply, HidppError) as exc:
                failure = exc
                continue
            if params[0] == 0:
                raise HidppError(0x09, _ROOT, _GET_FEATURE)
            return address, params[0]
        raise failure

    def _request(
        self, transport: Transport, address: int, feature: int, function: int,
        params: bytes = b"",
    ) -> bytes:
        """Send one request and return its reply's parameters."""
        function_sw = (function << 4) | SOFTWARE_ID
        transport.write(bytes([_LONG, address, feature, function_sw, *params]).ljust(20, b"\0"))
        deadline = time.monotonic() + self._timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining < 0:
                raise NoReply(f"no reply from address {address:#04x}")
            report = transport.read(remaining)
            if report is None:
                raise NoReply(f"no reply from address {address:#04x}")
            if len(report) < 6 or report[0] not in (_SHORT, _LONG) or report[1] != address:
                continue
            if report[2] in (_HIDPP20_ERROR, _HIDPP10_ERROR):
                if report[3] == feature and report[4] == function_sw:
                    raise HidppError(report[5], feature, function)
                continue
            if report[2] == feature and report[3] == function_sw:
                return report[4:]


def crc16(data: bytes, crc: int = 0xFFFF) -> int:
    """CRC-16/CCITT-FALSE, as used by onboard memory (check: b"123456789" -> 0x29B1)."""
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
        crc &= 0xFFFF
    return crc


def crc_ok(sector: bytes) -> bool:
    return crc16(sector[:-2]) == int.from_bytes(sector[-2:], "big")


def seal(sector: bytes) -> bytes:
    """Return the sector with a fresh big-endian CRC in its last two bytes."""
    out = bytearray(sector)
    out[-2:] = crc16(bytes(out[:-2])).to_bytes(2, "big")
    return bytes(out)


@dataclass(frozen=True)
class OnboardInfo:
    """The 0x8100 getDescription reply: the mouse's memory geometry."""

    memory_model: int
    profile_format: int
    macro_format: int
    profile_count: int
    rom_profile_count: int
    button_count: int
    sector_count: int
    sector_size: int
    mechanical_layout: int
    various_info: int

    @property
    def has_gshift(self) -> bool:
        return self.mechanical_layout & 0x03 == 2

    @property
    def has_dpi_shift(self) -> bool:
        return (self.mechanical_layout & 0x0C) >> 2 == 2


def parse_dpi_list(payload: bytes) -> tuple[int, int, int]:
    """(min, max, step) from a 0x2201 DPI list reply (BE16 values, 0-terminated).

    A value with the top three bits set marks a range step between its
    neighbours; the low 13 bits are the step.
    """
    values = [int.from_bytes(payload[i:i + 2], "big") for i in range(0, len(payload) - 1, 2)]
    values = values[:values.index(0)] if 0 in values else values
    steps = [v & 0x1FFF for v in values if v >> 13 == 0b111]
    plain = [v for v in values if v >> 13 != 0b111]
    if not plain:
        raise HidppError(0x09, 0, 0)
    return min(plain), max(plain), (steps[0] if steps else 1)


class Session:
    """One persistent HID++ connection to one mouse, for reads and writes.

    Owns its transport for the connection's lifetime and serialises every
    request behind a lock, so callers on different threads cannot interleave
    a multi-request sector write. Blocking: call it from a worker thread
    (`asyncio.to_thread`), never from the event loop.

    Any `OSError` from the transport means the node is gone (KVM switch,
    unplug): it propagates unchanged, and the caller should close the
    session and rediscover. `NoReply`/`HidppError` mean the mouse is there
    but silent or refusing.
    """

    def __init__(
        self,
        transport: Transport,
        address: int,
        timeout: float = 1.0,
        retries: int = 2,
    ):
        self._transport = transport
        self._address = address
        self._timeout = timeout
        self._retries = retries
        # Re-entrant: sector reads/writes hold it across several requests,
        # each of which resolves its feature index through the same lock.
        self._lock = threading.RLock()
        self._features: dict[int, int | None] = {_ROOT: 0}
        self._info: OnboardInfo | None = None
        self._closed = False

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._transport.close()

    # ------------------------------------------------------------ framing

    def request(
        self,
        feature_index: int,
        function: int,
        params: bytes = b"",
        timeout: float | None = None,
        retries: int | None = None,
    ) -> bytes:
        """Send one request and return the reply's parameter bytes (16)."""
        params = bytes(params)
        report = _SHORT if len(params) <= 3 else _LONG
        function_sw = (function << 4) | SOFTWARE_ID
        message = bytes([report, self._address, feature_index, function_sw]) + params
        message = message.ljust(_SIZES[report], b"\0")
        attempts = self._retries if retries is None else retries
        wait = self._timeout if timeout is None else timeout
        for attempt in range(attempts + 1):
            self._transport.write(message)
            deadline = time.monotonic() + wait
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining < 0:
                        raise NoReply(
                            f"no reply for feature index {feature_index} function {function}"
                        )
                    data = self._transport.read(remaining)
                    if data is None:
                        raise NoReply(
                            f"no reply for feature index {feature_index} function {function}"
                        )
                    if len(data) < 5 or data[0] not in _SIZES or data[1] != self._address:
                        continue
                    if data[2] in (_HIDPP20_ERROR, _HIDPP10_ERROR):
                        if data[3] == feature_index and data[4] == function_sw:
                            raise HidppError(data[5], feature_index, function)
                        continue
                    if data[2] == feature_index and data[3] == function_sw:
                        return bytes(data[4:]).ljust(16, b"\0")
            except HidppError as exc:
                if exc.code != ERR_BUSY or attempt == attempts:
                    raise
            time.sleep(0.01)
        raise NoReply(f"no reply for feature index {feature_index} function {function}")

    def feature_index(self, feature_id: int) -> int | None:
        """Resolve a feature id to its index on this device, or None."""
        with self._lock:
            if feature_id not in self._features:
                reply = self.request(_ROOT, _GET_FEATURE, feature_id.to_bytes(2, "big"))
                self._features[feature_id] = reply[0] or None
            return self._features[feature_id]

    def _call(self, feature_id: int, function: int, params: bytes = b"", **kw) -> bytes:
        index = self.feature_index(feature_id)
        if index is None:
            raise HidppError(0x09, feature_id, function)
        return self.request(index, function, params, **kw)

    def protocol_version(self, **kw) -> tuple[int, int]:
        reply = self.request(_ROOT, _GET_PROTOCOL, bytes([0, 0, 0x5A]), **kw)
        return reply[0], reply[1]

    def device_name(self) -> str:
        """The DeviceName (0x0005) string, read in chunks."""
        length = self._call(DEVICE_NAME, 0)[0]
        name = b""
        while len(name) < length:
            name += self._call(DEVICE_NAME, 1, bytes([len(name)]))
        return name[:length].decode(errors="replace")

    # ------------------------------------------------------------ onboard memory

    def onboard_info(self) -> OnboardInfo:
        if self._info is None:
            r = self._call(ONBOARD_PROFILES, _GET_DESCRIPTION)
            self._info = OnboardInfo(
                r[0], r[1], r[2], r[3], r[4], r[5], r[6],
                int.from_bytes(r[7:9], "big"), r[9], r[10],
            )
        return self._info

    def get_mode(self) -> int:
        return self._call(ONBOARD_PROFILES, _GET_ONBOARD_MODE)[0]

    def set_mode(self, mode: int) -> None:
        if mode not in (_ONBOARD_MODE, _HOST_MODE):
            raise ValueError("mode must be 1 (onboard) or 2 (host)")
        self._call(ONBOARD_PROFILES, _SET_MODE, bytes([mode]))

    def get_current_profile(self) -> int:
        """The active profile's sector (1-based page; ROM sectors are >= 0x0100)."""
        r = self._call(ONBOARD_PROFILES, _GET_CURRENT_PROFILE)
        return (r[0] << 8) | r[1]

    def set_current_profile(self, sector: int) -> None:
        self._call(ONBOARD_PROFILES, _SET_CURRENT_PROFILE, sector.to_bytes(2, "big"))

    def get_current_dpi_index(self) -> int:
        return self._call(ONBOARD_PROFILES, _GET_CURRENT_DPI_INDEX)[0]

    def set_current_dpi_index(self, index: int) -> None:
        if not 0 <= index <= 4:
            raise ValueError("DPI index must be 0-4")
        self._call(ONBOARD_PROFILES, _SET_CURRENT_DPI_INDEX, bytes([index]))

    def read_sector(self, sector: int) -> bytes:
        """Read a full sector in 16-byte chunks, re-aligning the last chunk."""
        with self._lock:
            size = self.onboard_info().sector_size
            data = bytearray(size)
            for offset in range(0, size, 16):
                start = min(offset, size - 16)
                r = self._call(
                    ONBOARD_PROFILES, _MEMORY_READ,
                    sector.to_bytes(2, "big") + start.to_bytes(2, "big"),
                )
                data[start:start + 16] = r[:16]
            return bytes(data)

    def write_sector(self, sector: int, data: bytes, *, allow_bad_crc: bool = False) -> None:
        """Write a full sector and verify it by reading it back.

        Refuses ROM and out-of-range sectors and (unless `allow_bad_crc`)
        sectors whose CRC does not verify. A whole-sector write is safe to
        repeat, so a busy or silent mouse gets two more tries.
        """
        with self._lock:
            info = self.onboard_info()
            if sector >= ROM or sector >= info.sector_count:
                raise ValueError(f"sector 0x{sector:04X} is not writable")
            if len(data) != info.sector_size:
                raise ValueError(f"sector data must be {info.sector_size} bytes")
            sealed = crc_ok(data)
            if not sealed and not allow_bad_crc:
                raise ValueError("refusing to write a sector with a bad CRC")
            for attempt in range(3):
                try:
                    self._write_once(sector, data, sealed)
                    break
                except (NoReply, HidppError) as exc:
                    if attempt == 2 or (isinstance(exc, HidppError) and exc.code != ERR_BUSY):
                        raise
                    time.sleep(0.05)
            if self.read_sector(sector) != bytes(data):
                raise OSError(f"read-back of sector 0x{sector:04X} does not match what was written")

    def _write_once(self, sector: int, data: bytes, sealed: bool) -> None:
        self._call(
            ONBOARD_PROFILES, _MEMORY_ADDR_WRITE,
            sector.to_bytes(2, "big") + b"\0\0" + len(data).to_bytes(2, "big"),
            retries=0,
        )
        for offset in range(0, len(data), 16):
            self._call(
                ONBOARD_PROFILES, _MEMORY_WRITE,
                bytes(data[offset:offset + 16]).ljust(16, b"\xff"),
                retries=0,
            )
        try:
            self._call(ONBOARD_PROFILES, _MEMORY_WRITE_END, retries=0)
        except HidppError as exc:
            if exc.code != ERR_HARDWARE:
                raise
            if sealed:
                raise OSError(f"mouse rejected the CRC of sector 0x{sector:04X}") from exc

    # ------------------------------------------------------------ DPI and rate

    def dpi_range(self, sensor: int = 0) -> tuple[int, int, int]:
        """(min, max, step) from the sensor's DPI list (0x2201)."""
        return parse_dpi_list(self._call(ADJUSTABLE_DPI, 1, bytes([sensor]))[1:])

    def report_intervals(self) -> list[int]:
        """Supported report intervals in ms (0x8060 bitmap)."""
        mask = self._call(REPORT_RATE, 0)[0]
        return [n + 1 for n in range(8) if mask & (1 << n)]
