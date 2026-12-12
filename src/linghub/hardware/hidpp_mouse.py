"""The mouse as the daemon sees it, over direct HID++ (0x8100).

Implements the daemon's `Mouse` protocol (`apply`, `active_slot`) and
`MouseConnector` (`connect`) without ratbagd: discovery scans sysfs hidraw
nodes, and every operation runs on one worker thread that solely owns the
hidraw descriptor. The asyncio loop submits work with `asyncio.to_thread`
and never blocks on the device.

Slot policy is unchanged (ADR-0001): the desktop profile lives in slot 0
(sector 1), gaming profiles are loaded into slot 1 (sector 2). Writes are
read-modify-write over the sector already on the mouse, verified by
reading back, with the profile directory written last on first init so an
interrupted copy leaves the factory profiles in use.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..domain.profile import Profile
from . import hidpp, mapping, onboard
from .failures import (
    LoadRefused, MouseAbsent, MouseFailure, MouseLost, MouseMisconfigured,
    SlotUnknown,
)
from .hidpp import HostMode, NoReply

logger = logging.getLogger(__name__)

NOT_FOUND = (
    "no G502 found; it may be switched to another machine (KVM), unplugged, "
    "or asleep. LinGHub will pick it up when it returns."
)

NO_PERMISSION = (
    "the G502 is there but this user may not open it; install the udev rule "
    "that grants access (see the LinGHub README) and replug the mouse"
)

# USB product ids, by how the mouse appears. Cables first, then the node the
# kernel gives a mouse behind its receiver, then receivers (found by name).
_CABLE_PIDS = (0xC08B, 0xC332, 0xC098, 0xC07D, 0xC08D, 0xC099, 0x4099, 0xC095)
_NODE_PIDS = (0x409F, 0x407F)
_RECEIVER_PIDS = (0xC547, 0xC53A, 0xC539)
_KNOWN_PIDS = _CABLE_PIDS + _NODE_PIDS + _RECEIVER_PIDS


@dataclass(frozen=True)
class WriteResult:
    """What a load changed, so the daemon can say so in its log."""

    changed: tuple[str, ...]


@dataclass(frozen=True)
class Connected:
    """A mouse that is ready to use, and what it can do."""

    mouse: "HidppMouse"
    report_rates: list[int]


def _translated_apply(fn):
    """Run a blocking apply body, translating failures to the Mouse seam."""
    try:
        return fn()
    except MouseFailure:
        raise
    except (mapping.BindingError, ValueError, hidpp.HidppError) as exc:
        raise LoadRefused(str(exc)) from exc
    except (OSError, EOFError) as exc:
        raise MouseLost(str(exc)) from exc


class HidppMouse:
    """One connected G502 over a persistent HID++ session.

    Built by `HidppConnector.connect`, which is the only place that decides
    whether a connection succeeds. All device calls are serialised behind
    one lock and run off the event loop.
    """

    def __init__(self, session: hidpp.Session, *, name: str, node: str):
        self._session = session
        self._name = name
        self._node = node
        # Re-entrant: apply holds it across the whole load, including the
        # active-slot confirmation at the end.
        self._lock = threading.RLock()
        self._macro_pages: dict[str, int] = {}

    @property
    def name(self) -> str:
        return self._name

    @property
    def node(self) -> str:
        return self._node

    def close(self) -> None:
        self._session.close()

    # ------------------------------------------------------------ protocol

    async def apply(self, profile: Profile, slot: int) -> WriteResult:
        """Write `profile` into `slot`, verify, and activate it.

        Raises LoadRefused if the mouse won't take it, MouseLost if it is gone.
        """
        return await asyncio.to_thread(self._apply_sync, profile, slot)

    async def active_slot(self) -> int | None:
        """The active slot, as the mouse reports it.

        Raises SlotUnknown when the mouse cannot say, MouseLost if it is gone.
        """
        try:
            return await asyncio.to_thread(self._active_slot_sync)
        except SlotUnknown:
            raise
        except MouseLost:
            raise
        except (NoReply, hidpp.HidppError, HostMode) as exc:
            raise SlotUnknown(str(exc)) from exc
        except (OSError, EOFError) as exc:
            raise MouseLost(str(exc)) from exc

    # ------------------------------------------------------------ blocking bodies

    def _active_slot_sync(self) -> int | None:
        with self._lock:
            if self._session.get_mode() == hidpp._HOST_MODE:
                raise HostMode("the mouse is in host mode")
            sector = self._session.get_current_profile()
            if sector >= hidpp.ROM:
                return None
            return sector - 1

    def _apply_sync(self, profile: Profile, slot: int) -> WriteResult:
        def body() -> WriteResult:
            with self._lock:
                return self._apply_locked(profile, slot)

        return _translated_apply(body)

    def _apply_locked(self, profile: Profile, slot: int) -> WriteResult:
        session = self._session
        if session.get_mode() != hidpp._ONBOARD_MODE:
            session.set_mode(hidpp._ONBOARD_MODE)

        info = session.onboard_info()
        if info.profile_format not in (1, 2, 3, 4, 5):
            raise LoadRefused(f"unsupported profile format {info.profile_format}")
        if info.macro_format != 1:
            raise LoadRefused(f"unsupported macro format {info.macro_format}")

        self._ensure_user_profiles(info)

        directory = onboard.Directory.decode(session.read_sector(0))
        assert directory is not None
        if not 0 <= slot < len(directory.entries):
            raise LoadRefused(f"device has no profile slot {slot}")
        sector = directory.entries[slot].sector

        changed: list[str] = []

        # Macro sectors first: a profile must never point at a sector that
        # does not hold its macro yet.
        for index, binding in sorted(profile.bindings.items()):
            if binding.type == "macro":
                page = self._store_macro(str(binding.value), info)
                self._macro_pages[str(binding.value)] = page
                changed.append(f"macro[{index}]")

        raw = session.read_sector(sector)
        current = onboard.Profile.decode(raw)
        self._overlay(current, profile)
        data = current.encode()
        if data != raw:
            session.write_sector(sector, data)
            changed.append("profile")

        self._activate(sector, directory)
        self._confirm_active(slot)
        return WriteResult(changed=tuple(changed))

    def _overlay(self, target: onboard.Profile, profile: Profile) -> None:
        """Copy a domain profile's fields onto a decoded onboard profile."""
        if profile.report_rate is not None:
            if profile.report_rate <= 0 or 1000 % profile.report_rate:
                raise LoadRefused(f"report rate {profile.report_rate} is not supported")
            target.report_interval_ms = 1000 // profile.report_rate

        if profile.resolutions:
            dpi_values: list[int] = []
            default_index = 0
            for i, resolution in enumerate(profile.resolutions[:5]):
                dpi = int(resolution.get("dpi", 0))
                if resolution.get("disabled"):
                    dpi = 0
                dpi_values.append(dpi)
                if resolution.get("default"):
                    default_index = i
            dpi_values += [0] * (5 - len(dpi_values))
            target.dpi = dpi_values
            target.default_dpi_index = default_index
            # Keep the shift index inside the enabled levels.
            enabled = [i for i, d in enumerate(dpi_values) if d not in (0, 0xFFFF)]
            if enabled and target.shift_dpi_index not in enabled:
                target.shift_dpi_index = enabled[0]

        for index, binding in profile.bindings.items():
            if not 0 <= index < len(target.buttons):
                raise LoadRefused(f"profile has no button {index}")
            if binding.type == "macro":
                page = self._macro_pages[str(binding.value)]
                target.buttons[index] = onboard.Macro(page=page, offset=0)
            else:
                target.buttons[index] = mapping.encode(binding)

        for led in profile.leds:
            index = int(led["index"])
            if not 0 <= index < len(target.leds):
                raise LoadRefused(f"profile has no LED {index}")
            target.leds[index] = self._led_effect(led, target.leds[index])
            target.alt_leds[index] = target.leds[index]

    @staticmethod
    def _led_effect(led: dict, existing: onboard.LedEffect) -> onboard.LedEffect:
        mode = led.get("mode", onboard.LED_EFFECTS.get(existing.effect, "off"))
        duration = int(led.get("duration", existing.period_ms or 8000))
        brightness = int(led.get("brightness", existing.brightness))
        # Config brightness is 0-255 (ratbagd's scale); the firmware wants percent.
        percent = max(1, min(100, round(brightness * 100 / 255))) if brightness > 100 else brightness
        color = tuple(led.get("color", existing.color))
        if mode == "off":
            return onboard.LedEffect.off()
        if mode == "on":
            return onboard.LedEffect.fixed(color)
        if mode == "breathing":
            return onboard.LedEffect.breathing(color, duration, percent)
        if mode == "cycle":
            return onboard.LedEffect.cycle(duration, percent)
        raise LoadRefused(f"unknown LED mode {mode!r}")

    def _store_macro(self, spec: str, info: hidpp.OnboardInfo) -> int:
        """Write a macro into a free sector and return its page number."""
        if spec in self._macro_pages:
            return self._macro_pages[spec]
        data = mapping.macro_bytes(spec)
        capacity = info.sector_size - 2
        if len(data) > capacity:
            raise LoadRefused("macro is too long for one sector")
        page = self._free_macro_sector(info)
        image = hidpp.seal(data + b"\xff" * (capacity - len(data)) + b"\0\0")
        self._session.write_sector(page, image)
        return page

    def _free_macro_sector(self, info: hidpp.OnboardInfo) -> int:
        directory = onboard.Directory.decode(self._session.read_sector(0))
        used = {e.sector for e in directory.entries} if directory else set()
        used.update(self._macro_pages.values())
        for sector in range(1, info.sector_count):
            if sector in used:
                continue
            raw = self._session.read_sector(sector)
            if raw == b"\xff" * len(raw):
                return sector
        raise LoadRefused("the mouse's memory has no room for another macro")

    def _ensure_user_profiles(self, info: hidpp.OnboardInfo) -> None:
        """Copy factory profiles into the user area on a never-configured mouse.

        The directory is written last, so an interrupted copy leaves the
        mouse running its factory profiles.
        """
        if onboard.Directory.decode(self._session.read_sector(0)) is not None:
            return
        rom = onboard.Directory.decode(self._session.read_sector(hidpp.ROM))
        if rom is None:
            raise LoadRefused("the mouse has no factory profiles to copy")
        entries = rom.entries[:info.profile_count]
        for n, entry in enumerate(entries, 1):
            self._session.write_sector(n, hidpp.seal(self._session.read_sector(entry.sector)))
        directory = onboard.Directory(
            [onboard.DirEntry(n, e.enabled) for n, e in enumerate(entries, 1)]
        )
        self._session.write_sector(0, directory.encode(info.sector_size))
        current = self._session.get_current_profile()
        for n, entry in enumerate(entries, 1):
            if entry.sector == current:
                self._session.set_current_profile(n)
                break

    def _activate(self, sector: int, directory: onboard.Directory) -> None:
        """Make `sector` active, reloading it if it already is.

        Selecting the already-active profile is a no-op in firmware, so hop
        to another enabled slot and back; with no other enabled slot, leave
        and re-enter onboard mode instead.
        """
        session = self._session
        current = session.get_current_profile()
        dpi_index = session.get_current_dpi_index()
        if current == sector:
            others = [e.sector for e in directory.entries if e.sector != sector and e.enabled]
            if others:
                session.set_current_profile(others[0])
                session.set_current_profile(sector)
            else:
                session.set_mode(hidpp._HOST_MODE)
                session.set_mode(hidpp._ONBOARD_MODE)
        else:
            session.set_current_profile(sector)
        # Loading resets to the default DPI level; keep the one in use.
        profile = onboard.Profile.decode(session.read_sector(sector))
        if dpi_index < len(profile.dpi_levels()):
            session.set_current_dpi_index(dpi_index)

    def _confirm_active(self, slot: int) -> None:
        """Refuse the load if the mouse says it is on a different slot.

        A mouse that cannot answer does not fail the load: the write itself
        was verified, and the next drift check asks again.
        """
        try:
            actual = self._active_slot_sync()
        except (NoReply, hidpp.HidppError, HostMode) as exc:
            logger.debug("cannot confirm slot %d from the mouse: %s", slot, exc)
            return
        if actual is not None and actual != slot:
            raise LoadRefused(f"the mouse is on slot {actual} after loading slot {slot}")


# ---------------------------------------------------------------- discovery


def _hid_fields(node: Path) -> dict[str, str]:
    try:
        text = (node / "device" / "uevent").read_text()
    except OSError:
        return {}
    fields = {}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        fields[key] = value
    return fields


def _product_id(fields: dict[str, str]) -> int | None:
    hid_id = fields.get("HID_ID", "")
    parts = hid_id.split(":")
    if len(parts) != 3:
        return None
    try:
        return int(parts[2], 16)
    except ValueError:
        return None


def _phys_index(phys: str) -> int:
    tail = phys.rsplit("/", 1)[-1]
    if ":" in tail:
        try:
            index = int(tail.rsplit(":", 1)[1])
        except ValueError:
            return hidpp.WIRED
        if 1 <= index <= 6:
            return index
    return hidpp.WIRED


def _hidpp_nodes(sys_root: Path) -> list[tuple[Path, int, str]]:
    """(node, product id, HID_PHYS) for every Logitech HID++ node."""
    try:
        nodes = sorted(sys_root.iterdir())
    except OSError:
        return []
    found = []
    for node in nodes:
        if not node.name.startswith("hidraw"):
            continue
        fields = _hid_fields(node)
        if "0000046D" not in fields.get("HID_ID", "").upper():
            continue
        try:
            descriptor = (node / "device" / "report_descriptor").read_bytes()
        except OSError:
            continue
        if b"\x06\x00\xff" not in descriptor or b"\x85\x11" not in descriptor:
            continue
        pid = _product_id(fields)
        if pid is not None:
            found.append((node, pid, fields.get("HID_PHYS", "")))
    return found


def _paired_index(path: Path, names: set[str]) -> int | None:
    """The device index behind a receiver whose mouse name is in `names`."""
    try:
        transport = hidpp.HidrawTransport(path)
    except OSError:
        return None
    try:
        for index in range(1, 7):
            probe = hidpp.Session(transport, index, timeout=0.3, retries=0)
            try:
                if probe.protocol_version(timeout=0.3, retries=0)[0] < 2:
                    continue
                if probe.device_name() in names:
                    return index
            except (hidpp.HidppError, NoReply, TypeError, ValueError):
                continue
            finally:
                probe._features = {hidpp._ROOT: 0}
        return None
    finally:
        transport.close()


def _dev_node(sys_path: Path) -> Path:
    """The /dev node for a sysfs hidraw entry (`.../hidraw11` -> `/dev/hidraw11`)."""
    return Path("/dev") / sys_path.name


def _find_mouse(
    sys_root: Path,
    open_transport: Callable[[Path], hidpp.Transport],
) -> tuple[Path, int, int]:
    """(device node, product id, device index) of the first supported G502."""
    nodes = _hidpp_nodes(sys_root)
    for pid in _CABLE_PIDS + _NODE_PIDS:
        for path, product, phys in nodes:
            if product == pid:
                return _dev_node(path), pid, _phys_index(phys)
    for path, product, phys in nodes:
        if product in _RECEIVER_PIDS and _phys_index(phys) == hidpp.WIRED:
            index = _paired_index(_dev_node(path), _G502_NAMES)
            if index:
                return _dev_node(path), product, index
    raise MouseAbsent(NOT_FOUND)


_G502_NAMES = {
    "G502 HERO Gaming Mouse",
    "G502 Proteus Spectrum",
    "G502 X LIGHTSPEED",
    "G502 LIGHTSPEED",
    "G502",
}


def _connect_sync(
    sys_root: Path,
    open_transport: Callable[[Path], hidpp.Transport],
) -> Connected:
    path, pid, index = _find_mouse(sys_root, open_transport)
    try:
        transport = open_transport(path)
    except PermissionError as exc:
        raise MouseMisconfigured(NO_PERMISSION) from exc
    except OSError as exc:
        raise MouseAbsent(NOT_FOUND) from exc

    session = hidpp.Session(transport, index)
    try:
        if index != hidpp.WIRED:
            try:
                session.protocol_version(timeout=0.5, retries=0)
            except (NoReply, hidpp.HidppError) as exc:
                raise MouseAbsent(
                    "the wireless mouse is asleep or out of range; move it to wake it up"
                ) from exc
        name = session.device_name()
        info = session.onboard_info()
        if info.profile_format not in (1, 2, 3, 4, 5) or info.macro_format != 1:
            raise MouseMisconfigured(
                f"unsupported onboard format (profile {info.profile_format}, "
                f"macro {info.macro_format})"
            )
        rates = [1000 // ms for ms in session.report_intervals()] if ms_ok(session) else []
    except MouseFailure:
        session.close()
        raise
    except PermissionError as exc:
        session.close()
        raise MouseMisconfigured(NO_PERMISSION) from exc
    except (OSError, EOFError) as exc:
        session.close()
        raise MouseAbsent(NOT_FOUND) from exc
    except (NoReply, hidpp.HidppError) as exc:
        session.close()
        raise MouseAbsent(str(exc)) from exc

    mouse = HidppMouse(session, name=name, node=str(path))
    logger.info("found %s at %s (report rates %s)", name, path, rates)
    return Connected(mouse, rates)


def ms_ok(session: hidpp.Session) -> bool:
    return session.feature_index(hidpp.REPORT_RATE) is not None


class HidppConnector:
    """Connects to the mouse over HID++, off the event loop.

    The production adapter for the daemon's mouse connection. Discovery and
    capability reads run in a worker thread; the session it returns is owned
    by the `HidppMouse` it builds.
    """

    def __init__(
        self,
        sys_root: Path = Path("/sys/class/hidraw"),
        open_transport: Callable[[Path], hidpp.Transport] = hidpp.HidrawTransport,
    ):
        self._sys_root = sys_root
        self._open_transport = open_transport
        self._mouse: HidppMouse | None = None

    async def connect(self) -> Connected:
        connected = await asyncio.to_thread(
            _connect_sync, self._sys_root, self._open_transport
        )
        self._mouse = connected.mouse
        return connected

    def disconnect(self) -> None:
        if self._mouse is not None:
            self._mouse.close()
            self._mouse = None
