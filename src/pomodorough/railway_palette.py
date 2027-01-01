"""Railway identity colors shared by the window chrome and the dial painter.

The hex values come from the shared dial spec, so every platform reads as
the same product. Qt palette roles still drive everything that must follow
the OS theme; these constants only paint the brand surfaces (header band,
navigation, primary action, departure board, progress arc).
"""

from PySide6.QtGui import QColor, QPalette

from . import dial_spec as spec

# The brand palette lives in the shared dial spec; these names keep the
# window chrome's vocabulary.
SKY = spec.BRAND_SKY
PLATFORM = spec.BRAND_PLATFORM
PLATFORM_DEEP = spec.BRAND_PLATFORM_DEEP
SIGNAL = spec.BRAND_SIGNAL
# Coral for light palette surfaces, where SIGNAL stays below 3:1 (2.6:1 on
# a light window). 4.8:1 on a light window, 5.5:1 on a white base, 3.7:1
# against TICKET and 3.2:1 against TRACK.
SIGNAL_DEEP = spec.BRAND_SIGNAL_DEEP
TICKET = spec.BRAND_TICKET
PORCELAIN = spec.BRAND_PORCELAIN
TRACK = spec.BRAND_TRACK
STEEL = spec.BRAND_STEEL
MUTED = spec.BRAND_MUTED
DANGER = spec.BRAND_DANGER
# History blocks per break phase. The dial spec has no history colours, so
# the breaks take the web history's teal and violet; focus takes the signal
# accent for the palette (see signal_accent).
HISTORY_BREAK_COLORS = {"short_break": "#13756b", "long_break": "#6754b4"}
# WCAG 1.4.11 minimum for graphical objects next to each other.
NON_TEXT_CONTRAST = 3.0
# WCAG 1.4.3 minimum for normal-size text.
TEXT_CONTRAST = 4.5
_TRACK_STEPS = 10
_DANGER_STEPS = 20
_BORDER_STEPS = 20
_PLACEHOLDER_STEPS = 20
# Qt draws placeholder text at half the text colour's alpha by default.
_PLACEHOLDER_START = 0.5


def band_colors(palette: QPalette) -> tuple[str, str]:
    """Pair the header and dock fill with legible ink for the system theme."""
    if palette.color(QPalette.ColorRole.Window).lightnessF() < 0.5:
        return PLATFORM, PORCELAIN
    return SKY, PLATFORM


def signal_accent(palette: QPalette) -> str:
    """The coral with the stronger contrast against the palette's window.

    Focus rings and coral accents sit on palette surfaces, so a light OS
    theme gets SIGNAL_DEEP and a dark one keeps SIGNAL.
    """
    window = palette.color(QPalette.ColorRole.Window)
    return max(
        (SIGNAL, SIGNAL_DEEP), key=lambda coral: contrast_ratio(QColor(coral), window)
    )


def danger_text(palette: QPalette) -> str:
    """The danger red for a label on the palette's button, at least 4.5:1.

    DANGER reads at 4.5:1 on a light button but at 2.1:1 on a dark one. The
    red moves toward the button text colour in twentieths until it clears
    the WCAG text limit, so it stays as red as the palette allows. The last
    step is the button text colour itself.
    """
    button = palette.color(QPalette.ColorRole.Button)
    text = palette.color(QPalette.ColorRole.ButtonText)
    danger = QColor(DANGER)
    for step in range(_DANGER_STEPS + 1):
        candidate = _blend(danger, text, step / _DANGER_STEPS)
        if contrast_ratio(candidate, button) >= TEXT_CONTRAST:
            return candidate.name()
    return text.name()


def progress_track(palette: QPalette, arc: QColor) -> QColor:
    """The dial's track ring, kept at least 3:1 from the progress arc on it.

    The palette Mid tone sits too close to the coral arc (2.8:1 in a light
    palette, 2.3:1 in a dark one), so the ring is lightened toward the dial
    face in tenths until the arc clears the WCAG non-text limit. The arc and
    the focus accent keep their coral; only the unfilled ring gives way.
    """
    mid = palette.color(QPalette.ColorRole.Mid)
    face = palette.color(QPalette.ColorRole.AlternateBase)
    for step in range(_TRACK_STEPS + 1):
        track = _blend(mid, face, step / _TRACK_STEPS)
        if contrast_ratio(arc, track) >= NON_TEXT_CONTRAST:
            return track
    return face


def control_border(palette: QPalette) -> str:
    """The border of inputs, lists, tables and panels, at least 3:1.

    Palette Mid is 1.6:1 to 2.4:1 against the window and the field
    backgrounds in common palettes, so field and panel edges are hard to
    find. The border moves from Mid toward the text colour in twentieths
    until it clears the WCAG non-text limit against the window, base and
    alternate-base surfaces it separates. The last step is the text colour.

    A focused button draws its ring in the text colour and can sit right
    against a table border, so the first step that also leaves the ring
    3:1 against the border wins. The button colour is not a counted
    surface: only table header dividers sit on it, and in dark palettes a
    border that clears 3:1 there comes within 3:1 of the ring.
    """
    mid = palette.color(QPalette.ColorRole.Mid)
    text = palette.color(QPalette.ColorRole.Text)
    surfaces = [
        palette.color(role)
        for role in (
            QPalette.ColorRole.Window,
            QPalette.ColorRole.Base,
            QPalette.ColorRole.AlternateBase,
        )
    ]
    visible = [
        candidate
        for candidate in (
            _blend(mid, text, step / _BORDER_STEPS) for step in range(_BORDER_STEPS + 1)
        )
        if all(contrast_ratio(candidate, s) >= NON_TEXT_CONTRAST for s in surfaces)
    ]
    for candidate in visible:
        if contrast_ratio(text, candidate) >= NON_TEXT_CONTRAST:
            return candidate.name()
    return visible[0].name() if visible else text.name()


def placeholder_text(palette: QPalette) -> str:
    """Placeholder text for fields on the palette's base, at least 4.5:1.

    Qt's default placeholder is the text colour at half alpha, 3.9:1 on a
    white base. This starts from the same half-way colour and moves toward
    the text colour in twentieths until it clears the WCAG text limit, so
    the placeholder stays as light as the palette allows.
    """
    base = palette.color(QPalette.ColorRole.Base)
    text = palette.color(QPalette.ColorRole.Text)
    for step in range(_PLACEHOLDER_STEPS + 1):
        share = _PLACEHOLDER_START + (1 - _PLACEHOLDER_START) * step / _PLACEHOLDER_STEPS
        candidate = _blend(base, text, share)
        if contrast_ratio(candidate, base) >= TEXT_CONTRAST:
            return candidate.name()
    return text.name()


def contrast_ratio(first: QColor, second: QColor) -> float:
    """WCAG contrast ratio of two opaque colors."""
    darker, lighter = sorted(
        (_relative_luminance(first), _relative_luminance(second))
    )
    return (lighter + 0.05) / (darker + 0.05)


def _blend(start: QColor, end: QColor, share: float) -> QColor:
    return QColor.fromRgbF(
        start.redF() + (end.redF() - start.redF()) * share,
        start.greenF() + (end.greenF() - start.greenF()) * share,
        start.blueF() + (end.blueF() - start.blueF()) * share,
    )


def _relative_luminance(color: QColor) -> float:
    """WCAG relative luminance of an sRGB color."""

    def linear(channel: float) -> float:
        if channel <= 0.04045:
            return channel / 12.92
        return ((channel + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * linear(color.redF())
        + 0.7152 * linear(color.greenF())
        + 0.0722 * linear(color.blueF())
    )
