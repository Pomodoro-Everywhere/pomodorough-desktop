"""Regression tests for R56-D03: compact readout zero-dimension paint guard.

ReadoutFace.paint() previously divided by `scale` without guarding empty or
degenerate panel/natural dimensions, raising ZeroDivisionError and leaving
QPainter.save() unbalanced when compact ClockWidget had zero width or height.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QRect, QRectF, QSize, QSizeF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPaintEvent, QTransform
from PySide6.QtWidgets import QApplication

from pomodorough.timer_readout_face import ReadoutFace, ReadoutState
from pomodorough.timer_view import ClockWidget


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


class _TrackingPainter(QPainter):
    """QPainter spy that verifies every save() has a matching restore()."""

    def __init__(self, device: QImage) -> None:
        super().__init__(device)
        self.saves = 0
        self.restores = 0

    def save(self) -> None:
        self.saves += 1
        super().save()

    def restore(self) -> None:
        self.restores += 1
        super().restore()


def _face(app: QApplication) -> ReadoutFace:
    state = ReadoutState("25:00", "Focus", "Running", 0.5, 2)
    return ReadoutFace(QFont(app.font()), state, Qt.LayoutDirection.LeftToRight)


def _blank_canvas(width: int = 120, height: int = 120) -> tuple[QImage, bytes]:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    return image, image.constBits().tobytes()


@pytest.mark.parametrize(
    "panel",
    [
        QRectF(0, 0, 0, 0),
        QRectF(0, 0, 100, 0),
        QRectF(0, 0, 0, 100),
        QRectF(0, 0, -10, 50),
        QRectF(0, 0, 50, -10),
        QRectF(0, 0, -10, -10),
        QRectF(0, 0, float("nan"), 100),
        QRectF(0, 0, 100, float("nan")),
        QRectF(0, 0, 1e-323, 100),
    ],
)
def test_readout_face_skips_degenerate_panels_without_unbalancing_painter(
    app: QApplication, panel: QRectF
) -> None:
    face = _face(app)
    image, before = _blank_canvas()
    painter = _TrackingPainter(image)
    try:
        initial_transform = QTransform(painter.transform())
        face.paint(painter, panel, app.palette())
        assert painter.saves == painter.restores == 0
        assert painter.transform() == initial_transform
    finally:
        painter.end()
    assert image.constBits().tobytes() == before


@pytest.mark.parametrize(
    "natural",
    [
        QSizeF(0, 100),
        QSizeF(100, 0),
        QSizeF(0, 0),
        QSizeF(-10, 100),
        QSizeF(100, -10),
        QSizeF(float("nan"), 100),
    ],
)
def test_readout_face_skips_non_positive_natural_size(
    app: QApplication, natural: QSizeF
) -> None:
    face = _face(app)
    image, before = _blank_canvas()
    painter = _TrackingPainter(image)
    try:
        initial_transform = QTransform(painter.transform())
        with patch.object(face, "natural_size", return_value=natural):
            face.paint(painter, QRectF(0, 0, 120, 120), app.palette())
        assert painter.saves == painter.restores == 0
        assert painter.transform() == initial_transform
    finally:
        painter.end()
    assert image.constBits().tobytes() == before


def test_readout_face_restores_painter_if_row_painting_raises(
    app: QApplication,
) -> None:
    face = _face(app)
    image, _ = _blank_canvas()
    painter = _TrackingPainter(image)
    try:
        initial_transform = QTransform(painter.transform())
        with (
            patch.object(face, "_paint_rows", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError, match="boom"),
        ):
            face.paint(painter, QRectF(0, 0, 120, 120), app.palette())
        assert painter.saves == 1
        assert painter.restores == 1
        assert painter.transform() == initial_transform
    finally:
        painter.end()


@pytest.mark.parametrize("panel", [QRectF(0, 0, 1, 1), QRectF(0, 0, 240, 180)])
def test_readout_face_paints_valid_panels_with_balanced_painter(
    app: QApplication, panel: QRectF
) -> None:
    face = _face(app)
    image, _ = _blank_canvas(240, 180)
    painter = _TrackingPainter(image)
    try:
        initial_transform = QTransform(painter.transform())
        face.paint(painter, panel, app.palette())
        assert painter.saves == painter.restores == 1
        assert painter.transform() == initial_transform
    finally:
        painter.end()


@pytest.mark.parametrize("size", [QSize(0, 0), QSize(100, 0), QSize(0, 100)])
def test_compact_clock_widget_paint_event_guards_empty_sizes(
    app: QApplication, size: QSize
) -> None:
    clock = ClockWidget()
    try:
        clock.set_compact_readout(True)
        clock.resize(size)
        assert clock.rect().isEmpty()
        with patch.object(clock, "hasFocus", return_value=True):
            clock.paintEvent(QPaintEvent(clock.rect()))
        image, before = _blank_canvas()
        painter = _TrackingPainter(image)
        try:
            clock.render(painter, QPoint())
            assert painter.saves == painter.restores
        finally:
            painter.end()
        assert image.constBits().tobytes() == before
    finally:
        clock.deleteLater()


@pytest.mark.parametrize(
    "rect",
    [
        QRect(0, 0, 0, 0),
        QRect(0, 0, 100, 0),
        QRect(0, 0, 0, 100),
        QRect(0, 0, -10, 50),
        QRect(0, 0, 50, -10),
        QRect(0, 0, -10, -10),
    ],
)
def test_compact_clock_widget_paint_event_guards_degenerate_rects(
    app: QApplication, rect: QRect
) -> None:
    clock = ClockWidget()
    try:
        clock.set_compact_readout(True)
        with (
            patch.object(clock, "rect", return_value=rect),
            patch.object(clock, "_readout_face") as readout_face,
        ):
            clock.paintEvent(QPaintEvent(rect))
            readout_face.assert_not_called()
    finally:
        clock.deleteLater()
