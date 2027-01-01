"""What this device is for (DESIGN 6). Stored on the device, never synced."""

from __future__ import annotations

ROLES = ("full", "dial", "remote")
DEFAULT_ROLE = "full"
# A tap on the clock shows its controls for this long.
CLOCK_CONTROLS_MS = 5_000


def device_role(value: object) -> str:
    """Read a stored role; anything unknown falls back to the whole app."""
    return value if isinstance(value, str) and value in ROLES else DEFAULT_ROLE
