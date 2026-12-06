"""Where the Settings panel sits on the Timer screen (R55-D04).

Settings sit beside the timer while the page holds both at their least
widths. The window asks for that width when Settings open, but it stops at
the screen width. On a narrow screen at a large font the page was then too
narrow, and the controls column took the whole loss, so the primary button
cut its label. Settings now go under the timer instead, and the timer gets
the whole page width.

The least widths are measured: the round dial's minimum, the widest word
of every action label, the task picker row and the Settings content. The
choice does not depend on where Settings sit now, so it never flips back
and forth at one page width.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QBoxLayout

from .timer_view import ClockWidget

if TYPE_CHECKING:
    from .timer_screen import TimerScreen


def least_timer_width(screen: TimerScreen) -> int:
    """Least width of the timer side: the round dial and its controls.

    The compact readout shows only where its controls keep their labels
    whole, so the round dial's form bounds the timer side.
    """
    dial = ClockWidget.round_minimum().width()
    controls = screen.dial_form.least_controls_width()
    if not screen.landscape:
        return max(dial, controls)
    return dial + screen.left_layout.spacing() + controls


def side_by_side_width(screen: TimerScreen) -> int:
    """Least width of the page with Settings beside the timer."""
    margins = screen.content_layout.contentsMargins()
    settings = screen.settings_scroll.minimumWidth()
    spacing = screen.content_layout.spacing()
    timer = least_timer_width(screen)
    return margins.left() + margins.right() + timer + spacing + settings


def settings_beside(screen: TimerScreen) -> bool:
    """Whether shown Settings sit beside the timer now."""
    horizontal = screen.content_layout.direction() == QBoxLayout.Direction.LeftToRight
    return horizontal and not screen.settings_scroll.isHidden()


def place_settings(screen: TimerScreen) -> bool:
    """Put Settings beside the timer or under it; True when they moved."""
    shown = not screen.settings_scroll.isHidden()
    under = shown and screen.width() < side_by_side_width(screen)
    layout = screen.content_layout
    want = QBoxLayout.Direction.TopToBottom if under else QBoxLayout.Direction.LeftToRight
    if layout.direction() == want:
        return False
    layout.setDirection(want)
    return True
