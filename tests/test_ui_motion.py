"""Exercise discrete Qt changes without depending on wall time or host settings."""

from PySide6.QtCore import QAbstractAnimation
from PySide6.QtWidgets import QGraphicsOpacityEffect, QProxyStyle, QPushButton, QScrollArea, QStyle, QWidget

from pomodorough.timer_dock import TimerDock
from pomodorough.ui_motion import reveal


class MotionStyle(QProxyStyle):
    enabled = True

    def styleHint(self, hint, *args):
        if hint == QStyle.StyleHint.SH_Widget_Animate:
            return int(self.enabled)
        return super().styleHint(hint, *args)


def test_reveal_reuses_effect_and_finishes_in_place():
    widget = QWidget()
    style = MotionStyle()
    widget.setStyle(style)
    reveal(widget)
    assert widget.graphicsEffect() is None
    widget.show()
    reveal(widget)
    effect = widget.graphicsEffect()
    start = effect.animation.currentValue()
    effect.animation.setCurrentTime(effect.animation.duration() // 2)
    assert 0 < effect.animation.currentValue() < start
    reveal(widget)
    assert widget.graphicsEffect() is effect
    assert effect.animation.currentTime() == 0
    effect.animation.setCurrentTime(effect.animation.duration())
    assert effect.animation.currentValue() == 0
    assert not effect.isEnabled()
    widget.close()


def test_live_content_moves_then_returns_to_its_original_pixels_and_geometry():
    page = QWidget()
    button = QPushButton("Resume", page)
    style = MotionStyle()
    button.setStyle(style)
    page.show()
    settled = page.grab().toImage()
    original = button.geometry()
    reveal(button)
    assert page.grab().toImage() != settled
    assert button.geometry() == original
    animation = button.graphicsEffect().animation
    animation.setCurrentTime(animation.duration())
    assert page.grab().toImage() == settled
    page.close()


def test_reduced_motion_cancels_in_flight_transition_and_leaves_other_effects_alone():
    widget = QWidget()
    style = MotionStyle()
    widget.setStyle(style)
    widget.show()
    reveal(widget)
    style.enabled = False
    reveal(widget)
    effect = widget.graphicsEffect()
    assert effect.animation.state() == QAbstractAnimation.State.Stopped
    assert not effect.isEnabled()
    other = QGraphicsOpacityEffect(widget)
    widget.setGraphicsEffect(other)
    style.enabled = True
    reveal(widget)
    assert widget.graphicsEffect() is other
    widget.close()


def test_page_reveal_includes_child_updates_without_nested_effects():
    page = QWidget()
    child = QWidget(page)
    style = MotionStyle()
    page.setStyle(style)
    child.setStyle(style)
    page.show()
    reveal(child)
    reveal(page)
    reveal(child)
    assert page.graphicsEffect().isEnabled()
    assert not child.graphicsEffect().isEnabled()
    page.graphicsEffect().animation.setCurrentTime(page.graphicsEffect().animation.duration())
    reveal(child)
    assert child.graphicsEffect().isEnabled()
    page.close()


def test_timer_dock_animates_a_pause_but_never_restarts_for_countdown_ticks():
    dock = TimerDock("Open")
    style = MotionStyle()
    dock.setStyle(style)
    primary = QPushButton("Pause")
    dock.show()
    dock.update_timer({}, "25:00", "Focus", primary)
    animation = dock.graphicsEffect().animation
    halfway = animation.duration() // 2
    animation.setCurrentTime(halfway)
    dock.update_timer({}, "24:59", "Focus", primary)
    assert animation.currentTime() == halfway
    primary.setText("Resume")
    dock.update_timer({}, "24:59", "Focus", primary)
    assert animation.currentTime() == 0
    assert dock.toggle.text() == "Resume"
    dock.close()


def test_fast_page_changes_return_every_page_to_its_layout_position():
    from pomodorough.ui_views import PageStack

    stack = PageStack()
    style = MotionStyle()
    first, second = QWidget(), QScrollArea()
    second.setWidget(QPushButton("Add task"))
    stack.setStyle(style)
    stack.addWidget(first)
    stack.addWidget(second)
    stack.show()
    origin = first.pos()
    stack.show_page(1)
    assert stack.fade.isVisible()
    tinted = stack.grab().toImage()
    assert second.pos() == origin
    stack.show_page(0)
    assert stack.fade.isVisible()
    style.enabled = False
    stack.show_page(1)
    assert not stack.fade.isVisible()
    assert stack.grab().toImage() != tinted
    assert first.pos() == second.pos() == origin
    stack.close()
