# Write to the mouse over HID++ instead of through ratbagd

LinGHub used to write profiles through ratbagd over the system D-Bus, and
read the active slot directly over HID++ (ADR-0010). That split cost more
than it bought:

- ratbagd enumerates hidraw nodes once at startup and never rescans, so a
  mouse that finished initializing late was invisible until a udev nudge
  through a root helper (#19). The helper, its polkit action, and the
  "ratbagd miss" diagnosis all existed to work around one upstream quirk.
- ratbagd's setters fail silently, so every write needed a read-back
  comparison through D-Bus property reads, plus `IsDirty` polling for
  commit completion.
- ratbagd's cached active-slot answer was wrong three times in one day,
  which is why reads moved to HID++ in the first place (ADR-0010).

## Decision

All hardware access goes over HID++ 2.0 (feature 0x8100) on the hidraw
node, from one worker thread in the daemon that solely owns the descriptor:

- Discovery scans sysfs for Logitech HID++ nodes by product id (cable,
  receiver node, then receiver by DeviceName). There is no enumeration
  race, so the retrigger helper is deleted.
- Writes are read-modify-write over the sector already on the mouse:
  decode, overlay the profile's fields, re-encode preserving unknown
  bytes, seal with CRC-16, write in 16-byte chunks, verify by reading
  back. The profile directory is written last on first init.
- The daemon needs a udev rule granting the logged-in user access to the
  hidraw node (`uaccess`), shipped in the package. A refused node is
  `MouseMisconfigured` naming that fix.
- Slot policy is unchanged (ADR-0001): desktop in slot 0, gaming profiles
  loaded into slot 1.

This supersedes ADR-0005 (capabilities now come from HID++ feature
replies — DPI list, report-rate bitmap, onboard description — rather than
ratbagd properties; the variant table returns as a PID-to-positions map,
because direct access needs it) and the write half of ADR-0010 (reads and
writes now share one path; the ratbagd fallback arbitration is gone).

## Consequences

- No ratbagd dependency: the daemon works on any desktop with the udev
  rule, and Piper/ratbagd must not run alongside LinGHub (they write the
  same onboard memory and would fight over it).
- Device coverage is now LinGHub's own table. Each model needs probing
  (button positions differ on the G502 X) and hardware verification
  before it is listed as supported.
- `doubleclick` has no firmware equivalent and is no longer offered;
  `second-mode` maps to the firmware G-Shift action directly.
- ADR-0003's workaround (never write ACTION_NONE) is moot: the firmware's
  own disabled binding (`80 00 FF FF`) is the documented no-action.
- ADR-0008 still applies: a single key can be sent as a key binding or as
  a macro, and games differ on which they honour. Both encodings are
  produced by the HID++ writer.
