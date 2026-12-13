"""Platform-appropriate font families that avoid missing-family alias scans."""

from __future__ import annotations

import sys

_IS_MACOS = sys.platform == "darwin"

UI_SANS_CSS = (
    '"Helvetica Neue"' if _IS_MACOS else '"Noto Sans", "Segoe UI", sans-serif'
)
DISPLAY_CONDENSED_CSS = (
    '"Helvetica Neue"' if _IS_MACOS else '"DejaVu Sans Condensed"'
)
DISPLAY_CONDENSED_FAMILY = (
    "Helvetica Neue" if _IS_MACOS else "DejaVu Sans Condensed"
)
MONO_CSS = '"Menlo"' if _IS_MACOS else '"DejaVu Sans Mono"'
MONO_FAMILY = "Menlo" if _IS_MACOS else "DejaVu Sans Mono"
