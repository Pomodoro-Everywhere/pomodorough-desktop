"""Short transitions for discrete view changes, using the platform's motion preference."""

from PySide6.QtCore import QEasingCurve, QPoint, Qt, QVariantAnimation
from PySide6.QtGui import QPainter, QPaintEvent, QPalette
from PySide6.QtWidgets import QGraphicsEffect, QStyle, QWidget


def motion_enabled(widget: QWidget) -> bool:
    return widget.isVisible() and bool(widget.style().styleHint(QStyle.StyleHint.SH_Widget_Animate))


class PageFade(QWidget):
    """Fade in a page without moving hit targets or reflowing scrollable forms."""

    def __init__(self, stack: QWidget) -> None:
        super().__init__(stack)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hide()
        self.animation = QVariantAnimation(self)
        self.animation.valueChanged.connect(self.update)
        self.animation.setDuration(200)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.setStartValue(0.2)
        self.animation.setEndValue(0.0)
        self.animation.finished.connect(self.hide)

    def paintEvent(self, event: QPaintEvent) -> None:
        with QPainter(self) as painter:
            painter.setOpacity(self.animation.currentValue())
            painter.fillRect(event.rect(), self.palette().color(QPalette.ColorRole.Window))

    def start(self) -> None:
        self.animation.stop()
        if not motion_enabled(self.parentWidget()):
            self.hide()
            return
        self.setGeometry(self.parentWidget().rect())
        self.show()
        self.raise_()
        self.animation.start()


class _Reveal(QGraphicsEffect):
    def __init__(self, widget: QWidget) -> None:
        super().__init__(widget)
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(200)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.setStartValue(1.0)
        self.animation.setEndValue(0.0)
        self.animation.valueChanged.connect(self.update)
        self.animation.finished.connect(self.finish)

    def draw(self, painter: QPainter) -> None:
        bounds = self.sourceBoundingRect()
        # Move by a fraction of a line without dimming text, borders or focus rings.
        height = min(self.parent().fontMetrics().height(), bounds.height())
        distance = height * self.animation.currentValue() / 3
        origin = QPoint()
        source = self.sourcePixmap(Qt.CoordinateSystem.LogicalCoordinates, origin, self.PixmapPadMode.NoPad)
        painter.save()
        painter.setClipRect(bounds, Qt.ClipOperation.IntersectClip)
        painter.drawPixmap(origin + QPoint(0, round(distance)), source)
        painter.restore()

    def finish(self) -> None:
        self.animation.stop()
        self.setEnabled(False)


def _inside_reveal(widget: QWidget) -> bool:
    parent = widget.parentWidget()
    while parent is not None:
        effect = parent.graphicsEffect()
        if isinstance(effect, _Reveal) and effect.isEnabled():
            return True
        parent = parent.parentWidget()
    return False


def reveal(widget: QWidget) -> None:
    """Animate live content without keeping outgoing controls or changing focus."""
    effect = widget.graphicsEffect()
    if not motion_enabled(widget):
        if isinstance(effect, _Reveal):
            effect.finish()
        return
    if effect is not None and not isinstance(effect, _Reveal):
        return

    # Qt cannot reliably paint nested graphics effects. A page transition
    # already includes any child updates from the same render.
    if _inside_reveal(widget):
        return
    for child in widget.findChildren(_Reveal):
        child.finish()

    if effect is None:
        effect = _Reveal(widget)
        widget.setGraphicsEffect(effect)
    effect.animation.stop()
    effect.setEnabled(True)
    effect.animation.start()
