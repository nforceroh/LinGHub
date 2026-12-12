"""Encoding of domain bindings into onboard profile bindings.

The config and UI speak LinGHub's Binding vocabulary (`button`, `key`,
`special`, `macro`, `disabled`); the mouse stores 4-byte bindings in its
profile sectors. This module owns the translation, and stays the authority
config loading validates against: a binding it rejects never reaches the
config file.

`encode` returns an `onboard.Binding` for every type except `macro`, which
needs a flash sector of its own: use `macro_steps` for the steps and let the
mouse adapter allocate the sector and build the `onboard.Macro` pointer.
"""

from __future__ import annotations

from ..domain.profile import Binding
from . import keys, macro_format, onboard


class BindingError(ValueError):
    """A binding cannot be expressed as an onboard binding."""


# LinGHub special names -> firmware special codes (onboard.SPECIAL).
SPECIAL_ACTIONS: dict[str, str] = {
    "resolution-up": "dpi-up",
    "resolution-down": "dpi-down",
    "resolution-cycle-up": "dpi-cycle",
    "resolution-cycle-down": "dpi-cycle",  # firmware cycles both ways; see below
    "resolution-alternate": "dpi-shift",
    "resolution-default": "dpi-default",
    "wheel-left": "tilt-left",
    "wheel-right": "tilt-right",
    "wheel-up": "scroll-up",
    "wheel-down": "scroll-down",
    "profile-cycle-up": "profile-cycle",
    "profile-cycle-down": "profile-prev",
    "profile-up": "profile-next",
    "profile-down": "profile-prev",
    "second-mode": "gshift",
    "battery-level": "battery",
    "ratchet-mode-switch": "mode-switch",
}

# Names with no firmware equivalent. Kept explicit so the error says why,
# rather than a bare "unknown special action".
_UNMAPPABLE = {
    "doubleclick": "the firmware has no double-click action; "
                   "use a macro with two clicks instead",
    "resolution-cycle-down": None,  # mapped above; placeholder removed below
}
_UNMAPPABLE.pop("resolution-cycle-down")


def encode(binding: Binding) -> onboard.Binding:
    """Translate a domain Binding into an onboard binding.

    Raises BindingError for anything the mouse cannot express. A `macro`
    binding raises too: it needs a sector, which only the adapter allocates
    (see `macro_steps`).
    """
    if binding.type == "disabled":
        # The firmware's own no-action. ADR-0003's ratbag workaround (never
        # write ACTION_NONE) does not apply to direct sector writes: 0x80 0x00
        # is the documented disabled binding.
        return onboard.Disabled()

    if binding.type == "button":
        number = int(binding.value)
        if not 1 <= number <= 16:
            raise BindingError(f"button number {number} is out of range")
        return onboard.MouseButton(1 << (number - 1))

    if binding.type == "special":
        name = str(binding.value)
        if name in _UNMAPPABLE:
            raise BindingError(f"special action {name!r} cannot be used: {_UNMAPPABLE[name]}")
        firmware = SPECIAL_ACTIONS.get(name)
        if firmware is None:
            raise BindingError(f"unknown special action {name!r}")
        return onboard.Special(onboard.SPECIAL_CODES[firmware])

    if binding.type == "key":
        try:
            modifiers, usage = keys.hid_usage(str(binding.value))
        except ValueError as exc:
            raise BindingError(str(exc)) from exc
        return onboard.Key(modifiers, usage)

    if binding.type == "macro":
        # Validated here so config loading rejects a bad spec at load time;
        # the sector itself is allocated by the mouse adapter at write time.
        macro_steps(str(binding.value))
        raise BindingError(
            "a macro binding needs a flash sector; "
            "the mouse adapter encodes it via macro_steps()"
        )

    raise BindingError(f"unsupported binding type {binding.type!r}")


def macro_steps(spec: str) -> list[tuple]:
    """Translate a macro spec into onboard macro steps.

    The spec is a space-separated sequence of tokens:
      `KEY_A`   press and release
      `+KEY_A`  press only
      `-KEY_A`  release only
      `t300`    wait 300 ms

    Modifier keys become modifier-only presses (usage 0), matching how the
    firmware represents chords.
    """
    steps: list[tuple] = []
    for token in spec.split():
        if token.startswith("t") and token[1:].isdigit():
            steps.append(("delay", int(token[1:])))
            continue
        if token.startswith("+"):
            name, kind = token[1:], "key-down"
        elif token.startswith("-"):
            name, kind = token[1:], "key-up"
        else:
            name, kind = token, None
        try:
            modifiers, usage = keys.hid_usage(name)
        except ValueError as exc:
            raise BindingError(str(exc)) from exc
        if kind is None:
            steps.append(("key-down", modifiers, usage))
            steps.append(("key-up", modifiers, usage))
        else:
            steps.append((kind, modifiers, usage))

    if not steps:
        raise BindingError("macro must contain at least one event")
    if len(steps) > 256:
        raise BindingError("macro exceeds the 256-event limit")
    return steps


def macro_bytes(spec: str) -> bytes:
    """The macro spec as onboard format-1 bytes, END included."""
    return macro_format.encode(macro_steps(spec))
