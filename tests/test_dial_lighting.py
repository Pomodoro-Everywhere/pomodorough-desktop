"""Sample the painted sky and diffuse shadows before Qt draws the timer labels."""

import math
from unittest.mock import patch

import pytest
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QFont, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QProxyStyle, QStyle

from pomodorough.railway_palette import TEXT_CONTRAST, contrast_ratio
from pomodorough.timer_view import ClockWidget, _ClockGeometry, _ClockRenderer, _SkyHandoff


class ContrastPainter(QPainter):
    def __init__(self, canvas):
        super().__init__(canvas)
        self.canvas = canvas
        self.ratios = {}

    def drawEllipse(self, center, *args):
        # Only the progress dots have a stroked circle in unscaled dial coordinates.
        if isinstance(center, QPointF) and self.transform().isIdentity() and self.pen().style() != Qt.PenStyle.NoPen:
            background = self.canvas.pixelColor(center.toPoint())
            self.ratios[center.x()] = contrast_ratio(self.pen().color(), background)
        super().drawEllipse(center, *args)

    def drawText(self, rect, flags, text):
        ink = self.pen().color()
        # Sample the actual glyphs. Empty corners of the layout box can reach snow.
        mask = QImage(self.canvas.size(), QImage.Format.Format_Alpha8)
        mask.fill(0)
        with QPainter(mask) as stencil:
            stencil.setFont(self.font())
            stencil.setPen(Qt.GlobalColor.white)
            stencil.drawText(rect, flags, text)
        pixels = mask.constBits()
        bounds = self.boundingRect(rect, flags, text).toAlignedRect().intersected(mask.rect())
        self.ratios[text] = min(
            contrast_ratio(ink, self.canvas.pixelColor(x, y))
            for y in range(bounds.top(), bounds.bottom() + 1)
            for x in range(bounds.left(), bounds.right() + 1)
            if pixels[y * mask.bytesPerLine() + x] >= 128
        )
        super().drawText(rect, flags, text)


def _paint_and_measure(
    phase: str, progress: float | None, font_family: str | None = None, *,
    handoff: _SkyHandoff | None = None,
) -> dict:
    canvas = QImage(320, 320, QImage.Format.Format_RGB32)
    if handoff and handoff.previous_phase == "focus":
        canvas.sunrise = 1.0
    geometry = _ClockGeometry(320, QRectF(0, 0, 320, 320), QPointF(160, 160), 160)
    painter = ContrastPainter(canvas)
    if font_family is not None:
        painter.setFont(QFont(font_family))
    status = "" if progress is None else "PAUSED / 100 MINUTES"
    effective_progress = 0.5 if progress is None else progress
    try:
        renderer = _ClockRenderer(
            painter, geometry, time_text="100:00", phase_text=phase, phase_id=phase,
            status_text=status, progress=effective_progress, dots=4,
        )
        background = None
        if handoff is not None:
            background = QPixmap(canvas.size())
            background.fill(Qt.GlobalColor.transparent)
            with QPainter(background) as painter_bg:
                _ClockRenderer(
                    painter_bg, geometry, time_text="", phase_text="", phase_id=phase,
                    status_text="", progress=effective_progress,
                ).paint_static_background()
        with patch.object(renderer, "_effective_progress", return_value=effective_progress):
            renderer.paint(background=background, handoff=handoff)
    finally:
        painter.end()
    assert len(painter.ratios) == (7 if status else 6)
    return painter.ratios


@pytest.mark.parametrize("phase", ["focus", "short_break", "long_break"])
@pytest.mark.parametrize("progress", [None, 0, 0.25, 0.5, 0.72, 0.8, 0.88, 0.94, 1])
def test_dial_labels_contrast_through_sunset_and_breaks(phase, progress):
    ratios = _paint_and_measure(phase, progress)
    assert min(ratios.values()) >= TEXT_CONTRAST, ratios


@pytest.mark.parametrize("font_family", ["Helvetica", "Georgia", "Verdana", "Arial", "Courier New"])
@pytest.mark.parametrize("phase", ["focus", "short_break", "long_break"])
@pytest.mark.parametrize("progress", [None, 0.5, 1])
def test_dial_labels_contrast_across_fallback_font_families(font_family, phase, progress):
    ratios = _paint_and_measure(phase, progress, font_family=font_family)
    assert min(ratios.values()) >= TEXT_CONTRAST, (font_family, phase, progress, ratios)


@pytest.mark.parametrize("phase", ["focus", "short_break", "long_break"])
@pytest.mark.parametrize("task_text", ["Write report", "Very long task title that must elide cleanly inside the foothills"])
def test_dial_task_caption_keeps_contrast_in_foothills_and_omits_when_empty(phase, task_text):
    canvas = QImage(320, 320, QImage.Format.Format_RGB32)
    geometry = _ClockGeometry(320, QRectF(0, 0, 320, 320), QPointF(160, 160), 160)
    painter = ContrastPainter(canvas)
    try:
        renderer = _ClockRenderer(
            painter, geometry, time_text="25:00", phase_text=phase, phase_id=phase,
            status_text="", progress=0.5, dots=2, task_text=task_text,
        )
        with patch.object(renderer, "_effective_progress", return_value=0.5):
            renderer.paint()
    finally:
        painter.end()
    # One extra text entry beyond the 6 empty-task entries (time, phase, 4 dots).
    assert len(painter.ratios) == 7, painter.ratios
    assert min(painter.ratios.values()) >= TEXT_CONTRAST, (phase, task_text, painter.ratios)


def test_dial_task_caption_changes_lower_band_pixels_and_compact_readout_includes_task():
    clock = ClockWidget()
    clock.resize(320, 320)
    try:
        clock.set_state("25:00", "Focus", "RUNNING", 0.5, 25, 2, phase_id="focus")
        without_task = clock.grab().toImage()
        clock.set_task_text("Prepare slides")
        with_task = clock.grab().toImage()
        assert without_task != with_task
        assert "Prepare slides" in clock.accessibleDescription()
        clock.set_compact_readout(True)
        tall = clock.sizeHint().height()
        clock.set_task_text("")
        short = clock.sizeHint().height()
        assert tall > short
    finally:
        clock.deleteLater()


@pytest.mark.parametrize("status, symbol", [("running", "▶︎"), ("paused", "⏸︎")])
def test_dial_speaks_the_status_behind_the_symbol(status, symbol):
    clock = ClockWidget()
    clock.set_state("17:00", "Focus", clock.strings.text(f"status.rail.{status}"), 0.32)
    assert clock._visible_status() == symbol
    assert clock._dial_labels() == (f"FOCUS {symbol}", "")
    assert status in clock.accessibleDescription()


@pytest.mark.parametrize("rest", ["short_break", "long_break"])
@pytest.mark.parametrize("fraction", [0, 0.25, 0.49, 0.50, 0.51, 0.75, 1])
def test_sky_transition_keeps_clock_and_dots_legible(rest, fraction):
    for previous, phase in [("focus", rest), (rest, "focus")]:
        handoff = _SkyHandoff(previous, 1.0, fraction)
        for progress in (0.0, None):
            ratios = _paint_and_measure(phase, progress, handoff=handoff)
            assert min(ratios.values()) >= TEXT_CONTRAST, (phase, progress, ratios)


@pytest.mark.parametrize("font_family", ["Helvetica", "Verdana", "Georgia"])
@pytest.mark.parametrize("rest", ["short_break", "long_break"])
@pytest.mark.parametrize("fraction", [0.25, 0.75])
def test_sky_transition_keeps_wide_font_clock_legible(font_family, rest, fraction):
    for previous, phase in [("focus", rest), (rest, "focus")]:
        handoff = _SkyHandoff(previous, 1.0, fraction)
        ratios = _paint_and_measure(phase, None, font_family=font_family, handoff=handoff)
        assert min(ratios.values()) >= TEXT_CONTRAST, (font_family, phase, ratios)


@pytest.mark.parametrize("phase", ["focus", "short_break", "long_break"])
def test_steady_day_and_night_paint_zero_backlight_shadow(phase):
    canvas = QImage(320, 320, QImage.Format.Format_RGB32)
    geometry = _ClockGeometry(320, QRectF(0, 0, 320, 320), QPointF(160, 160), 160)
    painter = QPainter(canvas)
    try:
        renderer = _ClockRenderer(
            painter, geometry, time_text="100:00", phase_text=phase, phase_id=phase,
            status_text="", progress=0.5, dots=4,
        )
        with patch.object(renderer, "_backlight_boxes", side_effect=AssertionError("steady shadow painted")):
            renderer.paint()
    finally:
        painter.end()


def test_immersive_wide_break_digits_stay_clear_of_snow_with_zero_shadow():
    canvas = QImage(500, 500, QImage.Format.Format_RGB32)
    canvas.immersive = True
    geometry = _ClockGeometry(500, QRectF(0, 0, 500, 500), QPointF(250, 250), 250)
    painter = ContrastPainter(canvas)
    painter.setFont(QFont("Arial"))
    try:
        renderer = _ClockRenderer(
            painter, geometry, time_text="100:02", phase_text="short_break",
            phase_id="short_break", status_text="RUNNING", progress=0.5, dots=4,
        )
        with patch.object(renderer, "_effective_progress", return_value=0.5):
            renderer.paint()
    finally:
        painter.end()
    assert min(painter.ratios.values()) >= TEXT_CONTRAST, painter.ratios


class MotionStyle(QProxyStyle):
    def __init__(self, widget, enabled):
        super().__init__()
        self.setParent(widget)
        self.enabled = enabled

    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.StyleHint.SH_Widget_Animate:
            return int(self.enabled)
        return super().styleHint(hint, option, widget, returnData)


def show_phase(clock, phase, progress=0):
    clock.set_state("05:00", phase, "RUNNING", progress, phase_id=phase)


def painted_lights(clock):
    """Record the visible symbols in dial coordinates after all painter transforms."""
    lights = {}
    dial = _ClockGeometry.for_widget(clock)

    def record(renderer):
        painter = renderer.painter
        if painter.opacity() > 0:
            center = painter.worldTransform().map(QPointF())
            offset = (center - dial.center) / dial.radius
            lights[renderer.phase_id] = offset.x(), offset.y(), painter.opacity()

    with patch.object(_ClockRenderer, "_paint_symbol", record):
        clock.grab()
    return lights


@pytest.mark.parametrize("rest", ["short_break", "long_break"])
@pytest.mark.parametrize("sunrise", [False, True])
@pytest.mark.parametrize("start, finish", [(1, 0), (0.5, 0.5), (0, 0.75)])
def test_both_lights_move_clockwise_on_circular_arcs(rest, sunrise, start, finish):
    previous, phase = (rest, "focus") if sunrise else ("focus", rest)
    clock = ClockWidget()
    clock.setStyle(MotionStyle(clock, True))
    clock.resize(480, 360)
    clock.show()
    try:
        show_phase(clock, previous, start)
        initial = painted_lights(clock)
        show_phase(clock, phase, finish)
        frames = []
        for i in range(21):
            clock._sky_fade.setCurrentTime(clock._sky_fade.duration() * i // 20)
            frames.append(painted_lights(clock))
        assert frames[0] == initial
        assert set(frames[-1]) == {phase}
        assert frames[10][previous][0] > 0.5
        assert frames[10][phase][0] < -0.5
        for light in (previous, phase):
            points = [frame[light] for frame in frames if light in frame]
            assert len(points) >= 10
            radius = math.hypot(*points[0][:2])
            for (x0, _, _), (x, y, _) in zip(points, points[1:]):
                assert x > x0 and y < 0
                assert math.hypot(x, y) == pytest.approx(radius)
        assert frames[-1][phase][0] == pytest.approx((2 * finish - 1) * 0.32)
    finally:
        clock.close()


def test_cancelling_a_switch_keeps_both_lights_on_their_arcs():
    clock = ClockWidget()
    clock.setStyle(MotionStyle(clock, True))
    clock.show()
    try:
        show_phase(clock, "focus", 1)
        show_phase(clock, "short_break")
        clock._sky_fade.setCurrentTime(clock._sky_fade.duration() // 2)
        midpoint = painted_lights(clock)
        for phase, progress in [("focus", 1), ("short_break", 0), ("focus", 1)]:
            show_phase(clock, phase, progress)
            for light in midpoint:
                assert painted_lights(clock)[light] == pytest.approx(midpoint[light])
        clock._sky_fade.setCurrentTime(clock._sky_fade.duration())
        show_phase(clock, "long_break")
        clock._sky_fade.setCurrentTime(clock._sky_fade.duration() // 2)
        assert painted_lights(clock)["focus"][0] > 0
        assert painted_lights(clock)["long_break"][0] < 0
    finally:
        clock.close()


@pytest.mark.parametrize("phase", ["short_break", "long_break", "focus"])
def test_expiry_lands_exactly_where_the_next_countdown_starts(phase):
    clock = ClockWidget()
    style = MotionStyle(clock, True)
    clock.setStyle(style)
    clock.show()
    try:
        previous = "short_break" if phase == "focus" else "focus"
        show_phase(clock, previous, 1)
        idle = clock.strings.text("status.rail.idle")
        clock.set_state("05:00", phase, idle, 0, phase_id=phase, ended=True)
        clock._sky_fade.setCurrentTime(clock._sky_fade.duration())
        ready = painted_lights(clock)
        assert ready[phase][0] == pytest.approx(-0.32)
        show_phase(clock, phase)
        assert painted_lights(clock) == ready
        clock.setStyle(MotionStyle(clock, False))
        assert painted_lights(clock)[phase][0] == pytest.approx(0)
    finally:
        clock.close()


def test_compact_and_hidden_clocks_skip_both_completion_effects():
    clock = ClockWidget()
    clock.setStyle(MotionStyle(clock, True))
    try:
        show_phase(clock, "focus", 1)
        clock.set_state("05:00", "Break", "Ready", 0, phase_id="short_break", dots=1)
        clock.celebrate_focus()
        for effect in (clock._sky_fade, clock._light):
            assert effect.state() == effect.State.Stopped
        show_phase(clock, "focus")
        clock.show()
        clock.set_state("05:00", "Break", "Ready", 0, phase_id="short_break", dots=1)
        clock.celebrate_focus()
        for effect in (clock._sky_fade, clock._light):
            assert effect.state() == effect.State.Running
        clock.set_compact_readout(True)
        show_phase(clock, "focus")
        for effect in (clock._sky_fade, clock._light):
            assert effect.state() == effect.State.Stopped
    finally:
        clock.close()


@pytest.mark.parametrize("rest", ["short_break", "long_break"])
def test_sky_only_moves_on_handoff_and_can_reverse_mid_fade(rest):
    clock = ClockWidget()
    clock.setStyle(MotionStyle(clock, True))
    clock.resize(360, 360)
    clock.show()
    try:
        fade = clock._sky_fade
        show_phase(clock, "focus", 1)
        assert fade.state() == fade.State.Stopped
        show_phase(clock, rest)
        assert fade.state() == fade.State.Running
        fade.setCurrentTime(fade.duration() // 3)
        first = clock.grab().toImage()
        show_phase(clock, rest, 0.1)
        assert fade.currentTime() == fade.duration() // 3
        show_phase(clock, "focus")
        assert fade.currentTime() == 2 * fade.duration() // 3
        fade.setCurrentTime(fade.duration())
        assert fade.state() == fade.State.Stopped
        assert clock.grab().toImage() != first
        show_phase(clock, rest)
        clock.setStyle(MotionStyle(clock, False))
        assert fade.state() == fade.State.Stopped
        show_phase(clock, "focus")
        assert fade.state() == fade.State.Stopped
    finally:
        clock.close()
