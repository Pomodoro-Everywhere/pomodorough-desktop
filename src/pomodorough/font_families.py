"""Platform-appropriate font families that avoid missing-family alias scans.

The brand face is the rounded system face the web app names first
("Avenir Next", ui-rounded, system-ui). Qt has no ui-rounded or system-ui
alias, so each platform names the family its system-ui resolves to when
Avenir Next is not installed there. Naming only installed families keeps Qt
from scanning aliases for a missing one.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication


@dataclass(frozen=True)
class FontFamilies:
    """Resolved CSS font stacks and QFont family names for one host platform."""

    brand_css: str
    brand_family: str
    # Only for a countdown whose brand face has proportional digits.
    mono_family: str
    mono_fallback_families: tuple[str, ...] = ()


_MACOS_FAMILIES = FontFamilies(
    brand_css='"Avenir Next", sans-serif',
    brand_family="Avenir Next",
    mono_family="Menlo",
    mono_fallback_families=("Monaco",),
)

_WINDOWS_FAMILIES = FontFamilies(
    brand_css='"Segoe UI", sans-serif',
    brand_family="Segoe UI",
    mono_family="Consolas",
    mono_fallback_families=("Lucida Console",),
)

_LINUX_FAMILIES = FontFamilies(
    brand_css='"Noto Sans", sans-serif',
    brand_family="Noto Sans",
    mono_family="DejaVu Sans Mono",
    mono_fallback_families=("Liberation Mono", "Noto Sans Mono"),
)


def font_families_for(platform: str) -> FontFamilies:
    """Return platform-appropriate font stacks with generic CSS fallbacks."""
    if platform == "darwin":
        return _MACOS_FAMILIES
    if platform == "win32":
        return _WINDOWS_FAMILIES
    return _LINUX_FAMILIES


_CURRENT = font_families_for(sys.platform)

BRAND_CSS = _CURRENT.brand_css
BRAND_FAMILY = _CURRENT.brand_family
MONO_FAMILY = _CURRENT.mono_family
MONO_FALLBACK_FAMILIES = _CURRENT.mono_fallback_families


def apply_brand_typeface(app: QApplication) -> None:
    """Draw every widget and the dial in the brand face at the system size."""
    # The class-level font is the system font of the running application.
    font = QFont(QApplication.font())
    font.setFamilies([BRAND_FAMILY])
    app.setFont(font)
