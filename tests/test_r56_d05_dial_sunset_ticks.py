"""Regression tests for R56-D05: minute ticks stay visible over sunset and clouds.

v0.59.0 moved _paint_ticks() into paint_static_background() (_dial_bg_cache),
which painted before _paint_phase(). During focus sunset (progress >= 0.88) and
over daylight clouds, _paint_daylight() painted opaquely over the cached ticks,
erasing upper-hemisphere minute ticks.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterator
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from pomodorough.localization import Strings
from pomodorough.railway_palette import NON_TEXT_CONTRAST, STEEL, contrast_ratio
from pomodorough.timer_view import ClockWidget, _ClockGeometry, _ClockRenderer


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def _grab_with_and_without_ticks(
    clock: ClockWidget,
    *,
    phase_id: str,
    status: str,
    progress: float,
    tick_count: int = 25,
) -> tuple[QImage, QImage]:
    clock.set_state(
        "25:00",
        phase_id.replace("_", " ").title(),
        status,
        progress,
        tick_count,
        phase_id=phase_id,
    )
    with_ticks = clock.grab().toImage()
    with patch.object(_ClockRenderer, "_paint_ticks", lambda self: None):
        without_ticks = clock.grab().toImage()
    return with_ticks, without_ticks


def _tick_sample(
    geom: _ClockGeometry,
    with_ticks: QImage,
    without_ticks: QImage,
    tick: int,
    tick_count: int,
) -> tuple[float, QColor | None, QColor | None]:
    angle = math.radians(tick * 360.0 / tick_count - 90.0)
    inner_frac = 0.84 if tick % 5 == 0 else 0.88
    best_ratio = 0.0
    best_pair: tuple[QColor | None, QColor | None] = (None, None)
    for radial_frac in (inner_frac + 0.01, (inner_frac + 0.91) / 2.0, 0.90):
        cx = round(geom.center.x() + math.cos(angle) * geom.radius * radial_frac)
        cy = round(geom.center.y() + math.sin(angle) * geom.radius * radial_frac)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                tick_px = with_ticks.pixelColor(cx + dx, cy + dy)
                bg_px = without_ticks.pixelColor(cx + dx, cy + dy)
                if tick_px == bg_px:
                    continue
                ratio = contrast_ratio(tick_px, bg_px)
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_pair = (tick_px, bg_px)
    return best_ratio, best_pair[0], best_pair[1]


def _tick_y_fraction(tick: int, tick_count: int) -> float:
    angle = math.radians(tick * 360.0 / tick_count - 90.0)
    inner_frac = 0.84 if tick % 5 == 0 else 0.88
    mid_frac = (inner_frac + 0.91) / 2.0
    return 0.5 + 0.5 * mid_frac * math.sin(angle)


def _make_clock(size: int = 400) -> ClockWidget:
    clock = ClockWidget(Strings("en"))
    clock.resize(size, size)
    return clock


def test_paint_order_draws_ticks_after_phase_and_keeps_bg_cache_fast(
    app: QApplication,
) -> None:
    clock = _make_clock()
    try:
        order: list[str] = []
        orig_phase = _ClockRenderer._paint_phase
        orig_ticks = _ClockRenderer._paint_ticks

        def record_phase(self: _ClockRenderer) -> None:
            order.append("phase")
            orig_phase(self)

        def record_ticks(self: _ClockRenderer) -> None:
            order.append("ticks")
            orig_ticks(self)

        with (
            patch.object(_ClockRenderer, "_paint_phase", record_phase),
            patch.object(_ClockRenderer, "_paint_ticks", record_ticks),
        ):
            clock.set_state("25:00", "Focus", "RUNNING", 0.0, 25, phase_id="focus")
            clock.grab()
            first_cache = clock._dial_bg_cache
            assert first_cache is not None

            clock.set_state("01:00", "Focus", "RUNNING", 0.95, 25, phase_id="focus")
            clock.grab()
            assert clock._dial_bg_cache is not None
            assert clock._dial_bg_cache[1] is first_cache[1]

            clock.set_state("05:00", "Focus", "RUNNING", 0.5, 5, phase_id="focus")
            clock.grab()
            assert clock._dial_bg_cache[1] is first_cache[1]

            clock.set_state("05:00", "Short break", "RUNNING", 0.5, 5, phase_id="short_break")
            clock.grab()
            assert clock._dial_bg_cache[1] is not first_cache[1]

        assert order == ["phase", "ticks"] * 4
    finally:
        clock.deleteLater()


def test_direct_renderer_paint_without_background_draws_ticks_after_phase(
    app: QApplication,
) -> None:
    clock = _make_clock()
    try:
        geom = _ClockGeometry.for_widget(clock)
        image = QImage(400, 400, QImage.Format.Format_ARGB32)
        image.fill(0)
        order: list[str] = []
        orig_bg = _ClockRenderer.paint_static_background
        orig_phase = _ClockRenderer._paint_phase
        orig_ticks = _ClockRenderer._paint_ticks

        def rec_bg(self: _ClockRenderer) -> None:
            order.append("bg")
            orig_bg(self)

        def rec_phase(self: _ClockRenderer) -> None:
            order.append("phase")
            orig_phase(self)

        def rec_ticks(self: _ClockRenderer) -> None:
            order.append("ticks")
            orig_ticks(self)

        painter = QPainter(image)
        try:
            with (
                patch.object(_ClockRenderer, "paint_static_background", rec_bg),
                patch.object(_ClockRenderer, "_paint_phase", rec_phase),
                patch.object(_ClockRenderer, "_paint_ticks", rec_ticks),
            ):
                _ClockRenderer(
                    painter,
                    geom,
                    time_text="01:00",
                    phase_text="FOCUS",
                    phase_id="focus",
                    status_text="RUNNING",
                    progress=0.95,
                    tick_count=25,
                ).paint()
        finally:
            painter.end()
        assert order == ["bg", "phase", "ticks"]
    finally:
        clock.deleteLater()


@pytest.mark.parametrize("progress", [0.0, 0.5, 0.85, 0.95, 1.0])
def test_focus_ticks_keep_contrast_throughout_the_day(
    app: QApplication, progress: float
) -> None:
    clock = _make_clock()
    try:
        geom = _ClockGeometry.for_widget(clock)
        with_ticks, without_ticks = _grab_with_and_without_ticks(
            clock,
            phase_id="focus",
            status="RUNNING",
            progress=progress,
            tick_count=25,
        )
        failures: list[str] = []
        for tick in range(25):
            ratio, tick_px, bg_px = _tick_sample(
                geom, with_ticks, without_ticks, tick, 25
            )
            if ratio < NON_TEXT_CONTRAST:
                tname = tick_px.name() if tick_px else "unchanged"
                bname = bg_px.name() if bg_px else "unknown"
                failures.append(
                    f"tick {tick} (y={_tick_y_fraction(tick, 25):.2f}): "
                    f"{tname} on {bname} = {ratio:.2f}:1"
                )
        assert not failures, f"focus progress={progress}:\n" + "\n".join(failures)
        top_ratio, _, _ = _tick_sample(geom, with_ticks, without_ticks, 0, 25)
        assert top_ratio >= 5.0, f"top focus tick too faint: {top_ratio:.2f}:1"
    finally:
        clock.deleteLater()


@pytest.mark.parametrize("progress", [0.0, 0.5])
@pytest.mark.parametrize(
    ("tick_count", "cloud_ticks"),
    [(25, (21,)), (60, (11, 50))],
)
def test_daylight_clouds_do_not_obscure_upper_ticks(
    app: QApplication,
    progress: float,
    tick_count: int,
    cloud_ticks: tuple[int, ...],
) -> None:
    clock = _make_clock()
    try:
        geom = _ClockGeometry.for_widget(clock)
        with_ticks, without_ticks = _grab_with_and_without_ticks(
            clock,
            phase_id="focus",
            status="RUNNING",
            progress=progress,
            tick_count=tick_count,
        )
        for tick in cloud_ticks:
            ratio, tick_px, bg_px = _tick_sample(
                geom, with_ticks, without_ticks, tick, tick_count
            )
            assert tick_px is not None and bg_px is not None
            # Confirm the tick genuinely lands on a bright cloud pixel and stays dark on top.
            assert bg_px.lightnessF() > 0.85, (
                f"expected cloud backdrop at tick {tick}, got {bg_px.name()}"
            )
            assert ratio >= 10.0, (
                f"cloud obscured tick {tick} (n={tick_count}, p={progress}): "
                f"{tick_px.name()} on {bg_px.name()} = {ratio:.2f}:1"
            )
    finally:
        clock.deleteLater()


def test_idle_focus_dial_stays_daylight_with_visible_ticks(app: QApplication) -> None:
    clock = _make_clock()
    try:
        geom = _ClockGeometry.for_widget(clock)
        idle_status = Strings("en").text("status.rail.idle")
        with_ticks, without_ticks = _grab_with_and_without_ticks(
            clock,
            phase_id="focus",
            status=idle_status,
            progress=0.95,
            tick_count=25,
        )
        top_ratio, tick_px, bg_px = _tick_sample(geom, with_ticks, without_ticks, 0, 25)
        assert tick_px is not None and bg_px is not None
        # Idle stays on the bright daylight sky even when progress is 0.95.
        assert bg_px.lightnessF() > 0.55, f"expected daylight top sky, got {bg_px.name()}"
        assert top_ratio >= NON_TEXT_CONTRAST, (
            f"idle top tick contrast {top_ratio:.2f}:1 ({tick_px.name()} on {bg_px.name()})"
        )
    finally:
        clock.deleteLater()


@pytest.mark.parametrize(
    ("phase_id", "tick_count"),
    [("short_break", 5), ("long_break", 15)],
)
@pytest.mark.parametrize("progress", [0.0, 0.5, 1.0])
def test_break_dials_preserve_steel_ticks_on_top_of_phase_sky(
    app: QApplication, phase_id: str, tick_count: int, progress: float
) -> None:
    # Odd size aligns vertical 12-o'clock stroke onto a full pixel column.
    clock = _make_clock(size=401)
    try:
        geom = _ClockGeometry.for_widget(clock)
        with_ticks, without_ticks = _grab_with_and_without_ticks(
            clock,
            phase_id=phase_id,
            status="RUNNING",
            progress=progress,
            tick_count=tick_count,
        )
        for tick in range(tick_count):
            ratio, tick_px, bg_px = _tick_sample(
                geom, with_ticks, without_ticks, tick, tick_count
            )
            assert tick_px is not None and bg_px is not None
            assert ratio >= NON_TEXT_CONTRAST, (
                f"{phase_id} p={progress} tick {tick}: "
                f"{tick_px.name()} on {bg_px.name()} = {ratio:.2f}:1"
            )
        # Confirm break ticks still use the railway STEEL ink rather than switching to dark ink.
        _, bottom_px, _ = _tick_sample(
            geom, with_ticks, without_ticks, tick_count // 2, tick_count
        )
        assert bottom_px is not None
        assert contrast_ratio(bottom_px, QColor(STEEL)) < 1.35, (
            f"expected STEEL tick on {phase_id}, got {bottom_px.name()}"
        )
    finally:
        clock.deleteLater()


@pytest.mark.parametrize("phase", ["focus", "short_break", "long_break"])
@pytest.mark.parametrize("progress", [0.0, 0.5, 0.95, 1.0])
def test_focus_has_bright_sun_and_breaks_have_crescents(app, phase, progress):
    clock = _make_clock()
    try:
        clock.set_state("01:00", phase, "RUNNING", progress, 25, phase_id=phase)
        dial = _ClockGeometry.for_widget(clock).dial
        position = 2 * progress - 1
        x, y = 50 + 16 * position, 16 + 4 * position ** 2

        def pixel(image, u, v):
            return image.pixelColor(
                round(dial.left() + dial.width() * u / 100),
                round(dial.top() + dial.height() * v / 100),
            )

        skies = []
        for dusk in (False, True):
            clock.dusk = dusk
            with patch.object(_ClockRenderer, "_effective_progress", return_value=progress):
                scene = clock.grab().toImage()
                with patch.object(_ClockRenderer, "_paint_symbol", lambda self: None):
                    bare = clock.grab().toImage()
            sky = pixel(scene, 42, 9)
            skies.append(sky)
            assert sky.lightnessF() > 0.55 if phase == "focus" else sky.lightnessF() < 0.46
            # A sun fills both sides. The crescent leaves its upper right open.
            assert pixel(scene, x - 2.5, y) != pixel(bare, x - 2.5, y)
            filled = pixel(scene, x + 1.5, y - 1) != pixel(bare, x + 1.5, y - 1)
            assert filled == (phase == "focus")
        if phase == "focus":
            assert skies[0] != skies[1]
    finally:
        clock.deleteLater()
