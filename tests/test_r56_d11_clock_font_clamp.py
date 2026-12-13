"""Regression tests for R56-D11: _ClockRenderer tiny-size font clamp and height guard.

_ClockRenderer._paint_display() and _paint_labels() previously called
QFont.setPixelSize(round(side * factor)) without clamping to >= 1, emitting
Qt warnings (`QFont::setPixelSize: Pixel size <= 0 (0)`) for dial sizes with
side < 11, and _paint_display() divided by metrics.height() without a
max(1, ...) guard.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QRectF, QSize, qInstallMessageHandler
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPaintEvent, QTransform
from PySide6.QtWidgets import QApplication

from pomodorough.localization import Strings
from pomodorough.timer_view import ClockWidget, _ClockGeometry, _ClockRenderer


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    instance = QApplication.instance() or QApplication([])
    # Warm font family alias resolution once so per-test Qt log capture is clean.
    probe = QImage(16, 16, QImage.Format.Format_ARGB32)
    painter = QPainter(probe)
    try:
        painter.fontMetrics().height()
    finally:
        painter.end()
    yield instance


@contextmanager
def _capture_qt_messages() -> Iterator[list[str]]:
    messages: list[str] = []

    def handler(_mode: object, _context: object, message: str) -> None:
        messages.append(message)

    previous = qInstallMessageHandler(handler)
    try:
        yield messages
    finally:
        qInstallMessageHandler(previous)


def _geometry(side: float) -> _ClockGeometry:
    dial = QRectF(0.0, 0.0, side, side)
    return _ClockGeometry(side, dial, dial.center(), side / 2.0)


def _blank_image(size: int = 32) -> tuple[QImage, bytes]:
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(QColor("white"))
    return image, image.constBits().tobytes()


def _renderer(
    painter: QPainter,
    geometry: _ClockGeometry,
    *,
    phase_id: str = "focus",
    status_text: str = "RUNNING",
) -> _ClockRenderer:
    return _ClockRenderer(
        painter,
        geometry,
        time_text="25:00",
        phase_text="FOCUS",
        phase_id=phase_id,
        status_text=status_text,
        progress=0.5,
        tick_count=25,
        dots=2,
    )


class _TrackingPainter(QPainter):
    def __init__(self, device: QImage) -> None:
        super().__init__(device)
        self.saves = 0
        self.restores = 0
        self.recorded_pixel_sizes: list[int] = []

    def save(self) -> None:
        self.saves += 1
        super().save()

    def restore(self) -> None:
        self.restores += 1
        super().restore()

    def setFont(self, font: QFont) -> None:
        self.recorded_pixel_sizes.append(font.pixelSize())
        super().setFont(font)


@pytest.mark.parametrize("side", [0, 1, 4, 8, 10])
@pytest.mark.parametrize("phase_id", ["focus", "short_break", "long_break"])
def test_clock_renderer_tiny_sides_emit_no_font_warnings(
    app: QApplication, side: int, phase_id: str
) -> None:
    image, _ = _blank_image(max(16, side + 4))
    painter = _TrackingPainter(image)
    try:
        with _capture_qt_messages() as messages:
            _renderer(painter, _geometry(float(side)), phase_id=phase_id).paint()
        assert painter.saves == painter.restores
        assert all(size >= 1 for size in painter.recorded_pixel_sizes)
    finally:
        painter.end()
    assert not [m for m in messages if "setPixelSize" in m or "Pixel size" in m], messages
    assert not messages, messages


@pytest.mark.parametrize("side", [0.0, -5.0, float("nan"), float("inf")])
def test_clock_renderer_skips_non_positive_or_non_finite_sides(
    app: QApplication, side: float
) -> None:
    image, before = _blank_image(32)
    painter = _TrackingPainter(image)
    try:
        initial_transform = QTransform(painter.transform())
        with _capture_qt_messages() as messages:
            renderer = _renderer(painter, _geometry(side))
            renderer.paint()
            renderer.paint_static_background()
        assert painter.saves == painter.restores == 0
        assert painter.transform() == initial_transform
        assert not painter.recorded_pixel_sizes
    finally:
        painter.end()
    assert not messages, messages
    assert image.constBits().tobytes() == before


@pytest.mark.parametrize("side", [0, 1, 4, 8, 10])
def test_clock_renderer_display_and_labels_clamp_font_size_directly(
    app: QApplication, side: int
) -> None:
    image, _ = _blank_image(max(16, side + 4))
    painter = _TrackingPainter(image)
    try:
        with _capture_qt_messages() as messages:
            renderer = _renderer(painter, _geometry(float(side)))
            renderer._paint_display()
            renderer._paint_labels()
        assert painter.recorded_pixel_sizes
        assert all(size >= 1 for size in painter.recorded_pixel_sizes)
    finally:
        painter.end()
    assert not messages, messages


@pytest.mark.parametrize("side", [0.0, 1.0, 4.0, 200.0])
def test_clock_renderer_handles_zero_font_metrics_without_zero_division(
    app: QApplication, side: float
) -> None:
    image, _ = _blank_image(220)
    painter = _TrackingPainter(image)
    zero_metrics = SimpleNamespace(
        height=lambda: 0,
        horizontalAdvance=lambda _text: 0,
    )
    try:
        with (
            _capture_qt_messages() as messages,
            patch.object(painter, "fontMetrics", return_value=zero_metrics),
        ):
            renderer = _renderer(painter, _geometry(side))
            renderer._paint_display()
            renderer._paint_labels()
        assert painter.recorded_pixel_sizes
        assert all(size >= 1 for size in painter.recorded_pixel_sizes)
    finally:
        painter.end()
    assert not messages, messages


def test_clock_renderer_labels_skip_zero_width_division_when_negative_rect(
    app: QApplication,
) -> None:
    image, _ = _blank_image(32)
    painter = _TrackingPainter(image)
    try:
        with _capture_qt_messages() as messages:
            renderer = _ClockRenderer(
                painter,
                _geometry(-4.0),
                time_text="",
                phase_text="",
                phase_id="focus",
                status_text="",
                progress=0.0,
            )
            renderer._paint_labels()
        assert all(size >= 1 for size in painter.recorded_pixel_sizes)
    finally:
        painter.end()
    assert not messages, messages


@pytest.mark.parametrize("side", [0, 1, 4, 8, 10])
def test_clock_widget_renders_tiny_dial_sizes_without_warnings(
    app: QApplication, side: int
) -> None:
    clock = ClockWidget(Strings("en"))
    try:
        clock.setMinimumSize(QSize(0, 0))
        clock.set_state("25:00", "Focus", "RUNNING", 0.5, 25, 2, phase_id="focus")
        clock.resize(side, side)
        with _capture_qt_messages() as messages:
            if side == 0:
                clock.paintEvent(QPaintEvent(clock.rect()))
            else:
                image, _ = _blank_image(max(16, side + 4))
                painter = _TrackingPainter(image)
                try:
                    clock.render(painter, QPoint())
                    assert painter.saves == painter.restores
                finally:
                    painter.end()
        assert not [m for m in messages if "setPixelSize" in m or "Pixel size" in m], messages
    finally:
        clock.deleteLater()


def test_clock_renderer_preserves_normal_font_sizing_at_regular_sizes(
    app: QApplication,
) -> None:
    side = 360.0
    image, _ = _blank_image(400)
    painter = _TrackingPainter(image)
    try:
        with _capture_qt_messages() as messages:
            renderer = _renderer(painter, _geometry(side))
            renderer._paint_display()
            display_initial = painter.recorded_pixel_sizes[0]
            painter.recorded_pixel_sizes.clear()
            renderer._paint_labels()
            label_initial = painter.recorded_pixel_sizes[0]
        assert display_initial == round(side * 0.28)
        assert label_initial == round(side * 0.046)
    finally:
        painter.end()
    assert not messages, messages


def test_clock_widget_normal_size_renders_dial_pixels_cleanly(
    app: QApplication,
) -> None:
    clock = ClockWidget(Strings("en"))
    try:
        clock.resize(360, 360)
        clock.set_state("25:00", "Focus", "RUNNING", 0.35, 25, 2, phase_id="focus")
        with _capture_qt_messages() as messages:
            rendered = clock.grab().toImage()
        assert rendered.size() == QSize(360, 360)
        colors = {
            rendered.pixelColor(x, y).rgba()
            for x in range(60, 300, 30)
            for y in range(60, 300, 30)
        }
        assert len(colors) > 3
        assert not messages, messages
    finally:
        clock.deleteLater()
