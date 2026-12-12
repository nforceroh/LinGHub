"""Onboard macro format 1: the byte encoding stored in flash sectors.

A macro is a sequence of steps (key press/release with modifiers, delays,
mouse buttons, wheel) terminated by END. Instruction length is implied by
the opcode's top three bits. Macros live in whole sectors after the profile
sectors; a macro that outgrows its sector continues with a JUMP.
"""

from __future__ import annotations

OP_NOOP = 0x00
OP_WAIT_RELEASE = 0x01
OP_REPEAT_WHILE_PRESSED = 0x02
OP_REPEAT_FOREVER = 0x03
OP_WHEEL = 0x20
OP_HWHEEL = 0x21
OP_DELAY = 0x40
OP_BUTTON_DOWN = 0x41
OP_BUTTON_UP = 0x42
OP_KEY_DOWN = 0x43
OP_KEY_UP = 0x44
OP_CONSUMER_DOWN = 0x45
OP_CONSUMER_UP = 0x46
OP_JUMP = 0x60
OP_MOVE = 0x61
OP_END = 0xFF

_LENGTHS = {0x00: 1, 0x20: 2, 0x40: 3, 0x60: 5}
MAX_STEPS = 4096


def step_length(opcode: int) -> int:
    return 1 if opcode == OP_END else _LENGTHS[opcode & 0xE0]


def _signed(value: int, bits: int) -> int:
    return value - (1 << bits) if value >= 1 << (bits - 1) else value


def encode_step(step: tuple) -> bytes:
    """Encode one step tuple, e.g. ("key-down", mods, usage) or ("delay", ms)."""
    name, args = step[0], step[1:]
    if name == "noop":
        return bytes([OP_NOOP])
    if name == "wait-release":
        return bytes([OP_WAIT_RELEASE])
    if name == "repeat-while-pressed":
        return bytes([OP_REPEAT_WHILE_PRESSED])
    if name == "repeat-forever":
        return bytes([OP_REPEAT_FOREVER])
    if name == "wheel":
        return bytes([OP_WHEEL, args[0] & 0xFF])
    if name == "hwheel":
        return bytes([OP_HWHEEL, args[0] & 0xFF])
    if name == "delay":
        return bytes([OP_DELAY]) + args[0].to_bytes(2, "big")
    if name == "button-down":
        return bytes([OP_BUTTON_DOWN]) + args[0].to_bytes(2, "big")
    if name == "button-up":
        return bytes([OP_BUTTON_UP]) + args[0].to_bytes(2, "big")
    if name == "key-down":
        return bytes([OP_KEY_DOWN, args[0], args[1]])
    if name == "key-up":
        return bytes([OP_KEY_UP, args[0], args[1]])
    if name == "consumer-down":
        return bytes([OP_CONSUMER_DOWN]) + args[0].to_bytes(2, "big")
    if name == "consumer-up":
        return bytes([OP_CONSUMER_UP]) + args[0].to_bytes(2, "big")
    if name == "jump":
        return bytes([OP_JUMP, args[0], args[1]]) + args[2].to_bytes(2, "big")
    if name == "move":
        return bytes([OP_MOVE]) + (args[0] & 0xFFFF).to_bytes(2, "big") + (args[1] & 0xFFFF).to_bytes(2, "big")
    if name == "end":
        return bytes([OP_END])
    raise ValueError(f"unknown macro step {name!r}")


def decode_step(data: bytes) -> tuple:
    """Decode one step from the front of `data` (at least 5 bytes available)."""
    op = data[0]
    a = data[1:step_length(op)]
    if op == OP_NOOP:
        return ("noop",)
    if op == OP_WAIT_RELEASE:
        return ("wait-release",)
    if op == OP_REPEAT_WHILE_PRESSED:
        return ("repeat-while-pressed",)
    if op == OP_REPEAT_FOREVER:
        return ("repeat-forever",)
    if op == OP_WHEEL:
        return ("wheel", _signed(a[0], 8))
    if op == OP_HWHEEL:
        return ("hwheel", _signed(a[0], 8))
    if op == OP_DELAY:
        return ("delay", int.from_bytes(a, "big"))
    if op == OP_BUTTON_DOWN:
        return ("button-down", int.from_bytes(a, "big"))
    if op == OP_BUTTON_UP:
        return ("button-up", int.from_bytes(a, "big"))
    if op == OP_KEY_DOWN:
        return ("key-down", a[0], a[1])
    if op == OP_KEY_UP:
        return ("key-up", a[0], a[1])
    if op == OP_CONSUMER_DOWN:
        return ("consumer-down", int.from_bytes(a, "big"))
    if op == OP_CONSUMER_UP:
        return ("consumer-up", int.from_bytes(a, "big"))
    if op == OP_JUMP:
        return ("jump", a[0], a[1], int.from_bytes(a[2:4], "big"))
    if op == OP_MOVE:
        return (
            "move",
            _signed(int.from_bytes(a[0:2], "big"), 16),
            _signed(int.from_bytes(a[2:4], "big"), 16),
        )
    if op == OP_END:
        return ("end",)
    raise ValueError(f"unknown macro opcode 0x{op:02X}")


def encode(steps) -> bytes:
    """Encode steps into one byte string, appending END if missing."""
    steps = list(steps)
    if not steps or steps[-1][0] != "end":
        steps.append(("end",))
    return b"".join(encode_step(s) for s in steps)


def decode(read_sector, page: int, offset: int = 0) -> list[tuple]:
    """Decode a macro starting at (page, offset), following jumps across sectors.

    `read_sector(page)` returns the bytes of a flash sector.
    """
    steps: list[tuple] = []
    cache: dict[int, bytes] = {}
    while len(steps) < MAX_STEPS:
        if page not in cache:
            cache[page] = read_sector(page)
        data = cache[page]
        step = decode_step(data[offset:offset + 5])
        if step[0] == "jump":
            _, _mem, page, offset = step
            continue
        steps.append(step)
        if step[0] == "end":
            return steps
        offset += step_length(encode_step(step)[0])
    raise ValueError("macro does not terminate")
