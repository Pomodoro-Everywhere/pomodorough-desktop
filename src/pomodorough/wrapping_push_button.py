"""Push button that wraps its label when its width budget is short.

UX round 2 batch C M3: at large fonts the one-line labels of the Timer
buttons are wider than the page. The Timer screen measures the width it
can give each button and hands it over as a width budget. While the label
fits the budget on one line the button sizes and paints exactly like a
plain QPushButton. Otherwise the label breaks between words, and the
button asks for the height of the wrapped lines.

The accessible text stays the full one-line label; only painting and size
hints see the line breaks.

UX round 3 DSK-23: a style sheet min-height or min-width becomes an
explicit minimum size when the style polishes the button, and a layout
keeps an explicit minimum over the size hint. The wrapped labels then got
the one-line height and were cut at the top and bottom. The size hint
already includes the style sheet floor (the style adds it in
sizeFromContents), so the button drops the explicit minimum after each
polish and lets the hint decide.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QPaintEvent
from PySide6.QtWidgets import QPushButton, QStyle, QStyleOptionButton, QStylePainter

from .word_wrap import wrap_words


class WrappingPushButton(QPushButton):
    def __init__(self, text: str = "") -> None:
        super().__init__(text)
        self._width_budget: int | None = None

    def set_width_budget(self, budget: int | None) -> None:
        """Widest the button may ask to be; None keeps the one-line label."""
        if budget == self._width_budget:
            return
        self._width_budget = budget
        self.updateGeometry()
        self.update()

    def one_line_size_hint(self) -> QSize:
        """Size the button asks for with its label on one line, whatever the budget."""
        return super().sizeHint()

    def sizeHint(self) -> QSize:
        one_line = self.one_line_size_hint()
        if self._width_budget is None or one_line.width() <= self._width_budget:
            return one_line
        lines = self._wrapped_lines(self._width_budget - self._label_chrome())
        return self._hint_for("\n".join(lines))

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def hint_for_label(self, text: str, budget: int | None) -> QSize:
        """Size the button would ask for with this label in this width budget.

        DSK-12: measures a label or a budget the button does not have now,
        and leaves the button as it is. The size hint the button caches
        follows the border it had when it was measured, at rest or with
        the focus ring, so this is the larger of the two.

        R55-D01: the chrome around the label never comes from the cache,
        which followed the focus history, and so did the dial form chosen
        for one page. The button wraps its label with the chrome of its
        cached hint, at rest or with the focus ring, so the label wraps
        with each chrome and the larger size counts. One chrome alone
        wrapped onto other lines than the button did, and the controls
        got less width than the button asked for.
        """
        resting = self._hint_for(text)
        focused = self._hint_for(text, focused=True)
        if budget is None or resting.expandedTo(focused).width() <= budget:
            return resting.expandedTo(focused)
        return self._wrapped_hint(text, budget, resting).expandedTo(
            self._wrapped_hint(text, budget, focused)
        )

    def width_for_label(self, text: str, budget: int) -> int:
        """Least width at which this label, wrapped in this budget, paints whole.

        R55-D04: hint_for_label wraps the label with one chrome and measures
        it with both, so it can ask a pixel or two more than the budget. The
        button paints with the chrome it has, so each chrome counts here
        only with its own wrapping.
        """
        widths = []
        for focused in (False, True):
            one_line = self._hint_for(text, focused=focused)
            if one_line.width() <= budget:
                widths.append(one_line.width())
                continue
            chrome = one_line.width() - self._text_width(text)
            lines = wrap_words(text, budget - chrome, self._text_width)
            widths.append(self._hint_for("\n".join(lines), focused=focused).width())
        return max(widths)

    def _wrapped_hint(self, text: str, budget: int, one_line: QSize) -> QSize:
        """The larger hint of the label wrapped into the budget less the
        chrome that one_line has around the label."""
        chrome = one_line.width() - self._text_width(text)
        text = "\n".join(wrap_words(text, budget - chrome, self._text_width))
        return self._hint_for(text).expandedTo(self._hint_for(text, focused=True))

    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        # The style polishes inside QWidget.event for Polish, and before the
        # StyleChange event when a style sheet changes.
        if event.type() in (QEvent.Type.Polish, QEvent.Type.StyleChange):
            self.follow_size_hint()
        return handled

    def follow_size_hint(self) -> None:
        """Drop the explicit minimum a style sheet polish set.

        Call it after polishing the button directly through its style,
        which sends neither a Polish nor a StyleChange event.
        """
        if not self.minimumSize().isNull():
            self.setMinimumSize(0, 0)

    def paintEvent(self, event: QPaintEvent) -> None:
        if self.width() >= super().sizeHint().width():
            super().paintEvent(event)
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = "\n".join(self._wrapped_lines(self.width() - self._label_chrome()))
        QStylePainter(self).drawControl(QStyle.ControlElement.CE_PushButton, option)

    def _text_width(self, text: str) -> int:
        return self.fontMetrics().size(Qt.TextFlag.TextShowMnemonic, text).width()

    def _label_chrome(self) -> int:
        # Bevel, padding and border around the label, as the style measures them.
        return super().sizeHint().width() - self._text_width(self.text())

    def _hint_for(self, text: str, *, focused: bool = False) -> QSize:
        option = QStyleOptionButton()
        self.initStyleOption(option)
        # Style sheet rules for focus, hover and press may change the border.
        # QPushButton caches its hint, so it never follows those states; the
        # wrapped hint measures the resting button for the same reason.
        transient = (
            QStyle.StateFlag.State_HasFocus
            | QStyle.StateFlag.State_MouseOver
            | QStyle.StateFlag.State_Sunken
        )
        option.state &= ~transient
        if focused:
            option.state |= QStyle.StateFlag.State_HasFocus
        content = self.fontMetrics().size(Qt.TextFlag.TextShowMnemonic, text)
        option.rect.setSize(content)
        return self.style().sizeFromContents(
            QStyle.ContentsType.CT_PushButton, option, content, self
        )

    def _wrapped_lines(self, room: int) -> list[str]:
        return wrap_words(self.text(), room, self._text_width)
