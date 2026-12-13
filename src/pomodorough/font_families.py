"""Platform-appropriate font families that avoid missing-family alias scans."""

from __future__ import annotations

import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class FontFamilies:
    """Resolved CSS font stacks and QFont family names for one host platform."""

    ui_sans_css: str
    display_condensed_css: str
    display_condensed_family: str
    mono_css: str
    mono_family: str
    mono_fallback_families: tuple[str, ...] = ()


_MACOS_FAMILIES = FontFamilies(
    ui_sans_css='"Helvetica Neue", sans-serif',
    display_condensed_css='"Helvetica Neue", sans-serif',
    display_condensed_family="Helvetica Neue",
    mono_css='"Menlo", monospace',
    mono_family="Menlo",
    mono_fallback_families=("Monaco", "Courier New"),
)

_WINDOWS_FAMILIES = FontFamilies(
    ui_sans_css='"Segoe UI", sans-serif',
    display_condensed_css='"Bahnschrift", "Segoe UI", sans-serif',
    display_condensed_family="Bahnschrift",
    mono_css='"Consolas", "Courier New", monospace',
    mono_family="Consolas",
    mono_fallback_families=("Courier New", "Lucida Console"),
)

_LINUX_FAMILIES = FontFamilies(
    ui_sans_css='"Noto Sans", sans-serif',
    display_condensed_css='"DejaVu Sans Condensed", sans-serif',
    display_condensed_family="DejaVu Sans Condensed",
    mono_css='"DejaVu Sans Mono", monospace',
    mono_family="DejaVu Sans Mono",
    mono_fallback_families=("Liberation Mono", "Noto Sans Mono", "Courier New"),
)


def font_families_for(platform: str) -> FontFamilies:
    """Return platform-appropriate font stacks with generic CSS fallbacks."""
    if platform == "darwin":
        return _MACOS_FAMILIES
    if platform == "win32":
        return _WINDOWS_FAMILIES
    return _LINUX_FAMILIES


_CURRENT = font_families_for(sys.platform)

UI_SANS_CSS = _CURRENT.ui_sans_css
DISPLAY_CONDENSED_CSS = _CURRENT.display_condensed_css
DISPLAY_CONDENSED_FAMILY = _CURRENT.display_condensed_family
MONO_CSS = _CURRENT.mono_css
MONO_FAMILY = _CURRENT.mono_family
MONO_FALLBACK_FAMILIES = _CURRENT.mono_fallback_families
