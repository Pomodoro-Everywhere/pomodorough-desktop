"""Sample the painted sky and diffuse shadows before Qt draws the timer labels."""

from unittest.mock import patch

import pytest
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QImage, QPainter

from pomodorough.railway_palette import TEXT_CONTRAST, contrast_ratio
from pomodorough.timer_view import _ClockGeometry, _ClockRenderer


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


@pytest.mark.parametrize("phase", ["focus", "short_break", "long_break"])
@pytest.mark.parametrize("progress", [None, 0, 0.25, 0.5, 0.72, 0.8, 0.88, 0.94, 1])
def test_dial_labels_contrast_through_sunset_and_breaks(phase, progress):
    canvas = QImage(320, 320, QImage.Format.Format_RGB32)
    geometry = _ClockGeometry(320, QRectF(0, 0, 320, 320), QPointF(160, 160), 160)
    painter = ContrastPainter(canvas)
    status = "" if progress is None else "PAUSED / 100 MINUTES"
    progress = 0.5 if progress is None else progress
    try:
        renderer = _ClockRenderer(
            painter, geometry, time_text="100:00", phase_text=phase, phase_id=phase,
            status_text=status, progress=progress, dots=4,
        )
        with patch.object(renderer, "_effective_progress", return_value=progress):
            renderer.paint()
    finally:
        painter.end()
    assert len(painter.ratios) == (7 if status else 6)
    assert min(painter.ratios.values()) >= TEXT_CONTRAST, painter.ratios
