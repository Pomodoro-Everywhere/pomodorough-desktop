"""Shows the round dial or the compact readout on the Timer screen (DSK-12).

The round dial keeps its size at every font. At large fonts the controls
beside it are taller than a wide window's page, so they scrolled and Stop
Sound fell below the fold. Like the Apple clients at accessibility text
sizes, the screen then shows the compact readout. The task picker moves
under the readout, so the controls column holds only the buttons, and the
column gets the width at which its actions fit.

The choice comes from timer_dial_fit on measured sizes: the page, the
round dial's minimum, and the size hints of the picker and the buttons.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QSize, QTimer
from PySide6.QtWidgets import QBoxLayout

from . import task_picker_row
from .task_picker_row import PickerFit
from .timer_action_labels import primary_labels, skip_labels
from .timer_dial_fit import (
    ColumnChrome,
    ControlSizes,
    Size,
    column_height_curve,
    compact_keeps_primary_whole,
    controls_beside_round_dial,
    least_fitting_room_in_curve,
    tallest_column,
    tallest_column_below_leading_rows,
)

if TYPE_CHECKING:
    from .timer_screen import TimerScreen


def _size(size: QSize) -> Size:
    return (size.width(), size.height())


class PickerStack(Enum):
    """When the label goes above the task picker under the readout."""

    # While the readout keeps its least height, or lacks it either way.
    FOR_ROOM = auto()
    # Always: the title shows whole, and the readout may scale down.
    FOR_TITLE = auto()


@dataclass(frozen=True)
class CompactArrangement:
    """The compact page with the readout's side at one least width.

    room is the content width of the controls beside the side, column the
    height of their tallest column. controls_in_view: that column shows
    without a scroll range. stop_sound_shows: Stop Sound shows once the
    controls scroll to it, which they do as far as the primary action
    stays whole. readout_holds: the readout keeps its least height above
    the task picker. serves_page: every label keeps its widest word, the
    primary action stays whole, and Stop Sound shows or sits no lower than
    beside the round dial.
    """

    side: int
    room: int
    column: int
    picker: PickerFit
    controls_in_view: bool
    stop_sound_shows: bool
    readout_holds: bool
    serves_page: bool

    def rank(
        self, shortest_column: int, line: int
    ) -> tuple[bool, bool, int, bool, int, bool]:
        """Controls in view first, then Stop Sound in view after the
        scroll, then a whole title, then a readout of least height.
        Python's max keeps the first of equal ranks: the row.

        shortest_column: the shortest column among the arrangements
        ranked together. line: the height of a line of text.

        R55-D01: where Stop Sound stays cut, the column counts. A column
        more than one line taller than the shortest loses before the
        title: a wider side for the title made the column taller and cut
        Stop Sound in states where the row showed it. Within one line the
        whole title wins, since a cut title hides the task. Among equal
        titles the shorter column comes before the readout's height, so
        the controls move no lower for the readout alone. The title comes
        before the readout's height: the readout scales down and stays
        readable, a cut title does not.
        """
        cut = not self.stop_sound_shows
        column = -self.column if cut else 0
        taller = cut and self.column - shortest_column > line
        return (
            self.controls_in_view,
            self.stop_sound_shows,
            column if taller else 0,
            self.picker.title_whole,
            column,
            self.readout_holds,
        )


class TimerDialForm(QObject):
    def __init__(self, screen: TimerScreen) -> None:
        super().__init__(screen)
        self._screen = screen
        # The page of the last settle. Measurements between a layout
        # change and the next layout pass use it, not an empty geometry.
        self._page = QSize()
        # Resize and font events arrive inside Qt event propagation, where
        # moving a widget to another layout is not safe. The switch waits
        # for the event loop, like the settings reflow.
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._settle_scheduled)
        self._pending_settle = False
        self._button_cache_key: tuple[object, ...] | None = None
        self._unwrapped_threshold = 0
        self._unwrapped_sizes: ControlSizes | None = None
        self._unwrapped_label_room = 0
        self._control_sizes_cache: dict[int, ControlSizes] = {}
        self._label_room_cache: dict[int, int] = {}
        self._column_curve_cache: dict[
            tuple[ColumnChrome, int], list[tuple[int, int]]
        ] = {}

    def schedule(self) -> None:
        if not self._screen.isVisible():
            self._pending_settle = True
            return
        self._pending_settle = False
        if not self._settle_timer.isActive():
            self._settle_timer.start()

    def settle_if_pending(self) -> None:
        if self._pending_settle:
            self._pending_settle = False
            if not self._settle_timer.isActive():
                self._settle_timer.start()

    def _settle_scheduled(self) -> None:
        if not self._screen.isVisible():
            self._pending_settle = True
            return
        self.settle()

    def settle(self) -> None:
        """Show the form that fits the page now."""
        screen = self._screen
        page = screen.left_layout.geometry().size()
        if page.isEmpty():
            # An invalidated layout forgets its geometry until Qt lays it
            # out again, and the event loop can run this before that
            # layout request. Lay the page out now so the form follows a
            # change of orientation instead of waiting for the next resize.
            screen.left_layout.activate()
            page = screen.left_layout.geometry().size()
        if page.isEmpty():
            # Not laid out yet: there is nothing to measure against.
            return
        self._page = page
        # R55-D01: every measurement below uses this page. The switch
        # invalidates the layout, which then forgets its geometry until Qt
        # lays the page out again.
        arrangement = self._compact_arrangement(page)
        compact = arrangement is not None
        if compact != screen.clock.compact_readout:
            screen.clock.set_compact_readout(compact)
            self._arrange(compact)
        if arrangement is None:
            screen.follow_dial_form(None)
            return
        screen.follow_dial_form(
            self._controls_width(arrangement.room), arrangement.column - page.height()
        )
        task_picker_row.set_stacked(
            screen.task_selector_panel, arrangement.picker.stacked
        )

    def _controls_width(self, room: int) -> int:
        """Width of the controls whose content is room wide."""
        bar = self._screen.controls_scroll.bar_allowance()
        return room + self._column_chrome().width + bar

    def _picker_under_readout(
        self, page: QSize, controls_room: int, stack: PickerStack
    ) -> PickerFit:
        """How the task picker sits under the compact readout beside
        controls whose content is controls_room wide.

        The title is the no-task choice, which the picker always holds:
        the form of the dial must not change with the selected task.
        """
        screen = self._screen
        beside = self._controls_width(controls_room)
        side = page.width() - screen.left_layout.spacing() - beside
        title = screen.strings.text("task.none")
        if stack is PickerStack.FOR_TITLE:
            return task_picker_row.stacked_fit(screen.task_selector_panel, side, title)
        return task_picker_row.fit_under_readout(
            screen.task_selector_panel,
            side,
            screen.room_below_readout(page.height()),
            title,
        )

    def compact_readout_suits(self, page: QSize) -> bool:
        """Whether this page shows the compact readout, not the round dial."""
        return self._compact_arrangement(page) is not None

    def _compact_arrangement(self, page: QSize) -> CompactArrangement | None:
        """The compact page that serves this page best; None keeps the
        round dial.

        R55-D01: the choice is a function of the page alone, never of the
        form shown now. The round dial stays while its controls fit the
        page. Otherwise the compact readout comes whenever one of its
        arrangements serves the page, perfect or not: it keeps the task
        picker on the page, and Stop Sound no lower than beside the round
        dial. The side's fit only picks among those arrangements.
        """
        if not self._screen.landscape:
            # In a tall window the dial sits above the controls. The
            # readout's height follows the font, and at the fonts where
            # the dial stops fitting it is about as tall as the dial's
            # minimum, so the swap would not bring Stop Sound back.
            return None
        round_dial = self._round_dial_column(page)
        if tallest_column(*round_dial) <= page.height():
            return None
        arrangements = self._arrangements(page, round_dial)
        if not any(arrangement.serves_page for arrangement in arrangements):
            return None
        return self._best_arrangement(page, round_dial, arrangements)

    def _best_arrangement(
        self,
        page: QSize,
        round_dial: tuple[ColumnChrome, ControlSizes, int],
        arrangements: list[CompactArrangement],
    ) -> CompactArrangement:
        """The serving arrangement of highest rank, the title stack among
        them; of all arrangements when none serves.

        The title stack only picks among arrangements: whether the compact
        readout shows at all stays with the arrangements at the side
        widths, so the form keeps its switch in a walk of the page.
        """
        candidates = [*arrangements, *self._title_stacks(page, round_dial)]
        serving = [arrangement for arrangement in candidates if arrangement.serves_page]
        ranked = serving or candidates
        shortest = min(arrangement.column for arrangement in ranked)
        line = self._screen.fontMetrics().height()
        return max(ranked, key=lambda arrangement: arrangement.rank(shortest, line))

    def _title_stacks(
        self, page: QSize, round_dial: tuple[ColumnChrome, ControlSizes, int]
    ) -> list[CompactArrangement]:
        """The label above the picker at the least side that shows the
        title whole, even where the readout then lacks its least height.

        R55-D01: where the stacked panel was taller than the room, the
        side kept the label beside the picker and cut the title. The
        readout scales down instead, by no more than one line of text.
        """
        screen = self._screen
        panel = screen.task_selector_panel
        title = screen.strings.text("task.none")
        readout = screen.clock.readout_minimum().width()
        side = max(readout, task_picker_row.whole_title_widths(panel, title)[0])
        lack = task_picker_row.stacked_height(panel, side) - (
            screen.room_below_readout(page.height())
        )
        if side >= page.width() - screen.left_layout.spacing():
            return []
        if lack > screen.fontMetrics().height():
            return []
        return [self._arrangement(page, side, round_dial, PickerStack.FOR_TITLE)]

    def _arrangements(
        self, page: QSize, round_dial: tuple[ColumnChrome, ControlSizes, int]
    ) -> list[CompactArrangement]:
        """The compact page at each least width of the readout's side: the
        label beside the picker, then the label above it."""
        return [
            self._arrangement(page, side, round_dial)
            for side in self._side_widths(page)
        ]

    def _side_widths(self, page: QSize) -> list[int]:
        """Least widths of the readout's side, the row's first.

        Then the least width with the picker's label above the picker, and
        the least widths at which the picker shows the title whole. The
        label goes above the picker only while the readout keeps its least
        height above them, or lacks it beside the row too. The widths
        follow the font and the page height; the page width only drops a
        side that leaves the controls no room.
        """
        screen = self._screen
        panel = screen.task_selector_panel
        readout = screen.clock.readout_minimum().width()
        row = max(readout, task_picker_row.row_width(panel, preferred=False))
        room = screen.room_below_readout(page.height())
        # The label goes above the picker in any side narrower than the
        # row asks for, so the search runs up to that width. A side only
        # under the row's least width missed a stacked picker a few pixels
        # wider than the row that showed the title whole (R55-D01).
        preferred = task_picker_row.row_width(panel, preferred=True)
        stacked = task_picker_row.least_stacked_width(panel, room, below=preferred)
        title = screen.strings.text("task.none")
        widest = page.width() - screen.left_layout.spacing()
        widths = [row]
        for width in (stacked, *task_picker_row.whole_title_widths(panel, title)):
            if width is None:
                continue
            side = max(readout, width)
            if side < row and not task_picker_row.suits_stacking(panel, side, room):
                # Narrower than the row, the label must go above the
                # picker; squeezed beside it, the row overflows its side.
                continue
            if side not in widths and side < widest:
                widths.append(side)
        return widths

    def _arrangement(
        self,
        page: QSize,
        side: int,
        round_dial: tuple[ColumnChrome, ControlSizes, int],
        stack: PickerStack = PickerStack.FOR_ROOM,
    ) -> CompactArrangement:
        """The compact page with a readout's side at least this wide."""
        screen = self._screen
        room, column, labels_whole, beside_readout = self._compact_fit(page, side)
        picker = self._picker_under_readout(page, room, stack)
        overflow = column - page.height()
        in_view = overflow <= 0 or screen.margins_absorb(overflow)
        # The primary action leads the column here, so the scroll can move
        # it up to the column's top chrome, and Stop Sound ends at the
        # bottom chrome.
        stop_sound_shows = in_view or overflow <= self._column_chrome().height
        primary_whole = compact_keeps_primary_whole(
            page.height(), beside_readout, round_dial[1]
        )
        no_lower = self._keeps_stop_sound_as_high(
            page, column, beside_readout, round_dial
        )
        return CompactArrangement(
            side=side,
            room=room,
            column=column,
            picker=picker,
            controls_in_view=in_view,
            stop_sound_shows=stop_sound_shows,
            readout_holds=picker.holds(screen.room_below_readout(page.height())),
            serves_page=labels_whole and primary_whole and (in_view or no_lower),
        )

    @staticmethod
    def _keeps_stop_sound_as_high(
        page: QSize,
        column: int,
        beside_readout: ControlSizes,
        round_dial: tuple[ColumnChrome, ControlSizes, int],
    ) -> bool:
        """Whether compact controls this tall keep Stop Sound no lower than
        beside the round dial.

        Both forms scroll here. Beside the round dial the task picker
        scrolls out of view above the primary action; under the compact
        readout it stays in view, so a swap that keeps Stop Sound as high
        still shows more of the page (R55-D01).

        Where Stop Sound stays below the fold beside the round dial too,
        the round dial's column counts with the labels as the compact
        buttons wrap them. Its buttons get a wider budget, which grows with
        the page width; one label that stopped wrapping there one page
        width before the compact buttons gained an action per line kept
        the round dial at that single width (R55-D01, Noto Sans).
        """
        chrome, sizes, round_room = round_dial
        below_picker = tallest_column_below_leading_rows(chrome, sizes, round_room)
        if below_picker <= page.height():
            return column <= below_picker
        same_labels = replace(beside_readout, leading_rows=sizes.leading_rows)
        return column <= tallest_column_below_leading_rows(
            chrome, same_labels, round_room
        )

    def _round_dial_column(self, page: QSize) -> tuple[ColumnChrome, ControlSizes, int]:
        """Chrome, sizes and content width of the controls column beside
        the round dial, with the task picker on top."""
        screen = self._screen
        dial = screen.dial_side_width_for(False)
        buttons = self._control_sizes(screen.button_budget_beside(dial))
        side_by_side = page.width() - screen.left_layout.spacing()
        chrome = self._column_chrome()
        # The controls must fit with the bar shown: a bar left over from a
        # smaller page narrows the column, and Qt keeps it while the
        # narrowed column still needs it.
        bar = screen.controls_scroll.bar_allowance()
        room = controls_beside_round_dial(side_by_side, dial) - chrome.width - bar
        return chrome, replace(buttons, leading_rows=[self._picker_size(room)]), room

    def compact_side_width(self, page: QSize | None = None) -> int:
        """Least width of the dial's side under the compact readout.

        page: the page to measure against; by default the page as laid out
        now, or the page of the last settle while the layout is invalid.
        The task picker's width counts from the moment it moves, before
        the layout shows it there.
        """
        if page is None:
            page = self._page_now()
        round_dial = self._round_dial_column(page)
        arrangements = self._arrangements(page, round_dial)
        return self._best_arrangement(page, round_dial, arrangements).side

    def _page_now(self) -> QSize:
        page = self._screen.left_layout.geometry().size()
        if page.isEmpty():
            return QSize(self._page)
        return page

    def _compact_fit(
        self, page: QSize, side: int
    ) -> tuple[int, int, bool, ControlSizes]:
        """Content width and tallest height of the controls column beside
        a compact readout's side this wide, and whether every label paints
        whole in that width.

        The width is the least at which every action stays on the page;
        the readout and the task picker get the rest. R55-D04: a page too
        narrow for the widest word of a label left the column narrower
        than that word, and the primary button cut its label.
        """
        screen = self._screen
        chrome = self._column_chrome()
        bar = screen.controls_scroll.bar_allowance()
        budget = screen.button_budget_beside(side)
        sizes = self._control_sizes(budget)
        beside = page.width() - screen.left_layout.spacing() - side
        most_room = beside - chrome.width - bar
        curve = self._column_curve(chrome, budget, sizes)
        room, height = least_fitting_room_in_curve(
            curve, chrome, sizes, page.height(), most_room
        )
        labels_whole = room >= self._label_room(budget)
        return room, height, labels_whole, sizes

    def _column_curve(
        self, chrome: ColumnChrome, budget: int, sizes: ControlSizes
    ) -> list[tuple[int, int]]:
        effective = (
            self._unwrapped_threshold
            if budget >= self._unwrapped_threshold
            else budget
        )
        key = (chrome, effective)
        cached = self._column_curve_cache.get(key)
        if cached is not None:
            return cached
        curve = column_height_curve(chrome, sizes)
        self._column_curve_cache[key] = curve
        return curve

    def _sync_button_caches(self) -> None:
        screen = self._screen
        buttons = (
            screen.primary_button,
            screen.finish_button,
            screen.cancel_button,
            screen.stop_sound_button,
            screen.skip_button,
        )
        for button in buttons:
            button._sync_metric_caches()
        key = (
            *(button._metric_generation for button in buttons),
            screen.finish_button.text(),
            screen.cancel_button.text(),
            screen.stop_sound_button.text(),
        )
        if key == self._button_cache_key:
            return
        self._button_cache_key = key
        self._control_sizes_cache.clear()
        self._label_room_cache.clear()
        self._column_curve_cache.clear()
        unwrapped = self._measure_control_sizes(None)
        self._unwrapped_sizes = unwrapped
        self._unwrapped_threshold = unwrapped.narrowest_room()
        self._unwrapped_label_room = self._unwrapped_threshold

    def _label_room(self, budget: int) -> int:
        """R55-D04: least column content width at which every label,
        wrapped in this budget, paints whole.

        Not the size hints: they mix the two chromes and can ask a pixel or
        two more than the budget, and the form then flipped for that one
        page width.
        """
        self._sync_button_caches()
        if budget >= self._unwrapped_threshold:
            return self._unwrapped_label_room
        cached = self._label_room_cache.get(budget)
        if cached is not None:
            return cached
        screen = self._screen
        strings = screen.strings
        actions = (screen.finish_button, screen.cancel_button, screen.stop_sound_button)
        labelled = [
            *((screen.primary_button, label) for label in primary_labels(strings)),
            *((button, button.text()) for button in actions),
            *((screen.skip_button, label) for label in skip_labels(strings)),
        ]
        result = max(
            button.width_for_label(label, budget) for button, label in labelled
        )
        self._label_room_cache[budget] = result
        return result

    def least_controls_width(self) -> int:
        """R55-D04: least width of the controls column beside the round dial.

        Every label wraps at its widest word there, and the task picker
        row takes its least width. A narrower column cuts a label.
        """
        panel = self._screen.task_selector_panel
        picker = task_picker_row.row_width(panel, preferred=False)
        widest_words = self._control_sizes(0).narrowest_room()
        return self._controls_width(max(widest_words, picker))

    def _control_sizes(self, budget: int) -> ControlSizes:
        """Sizes of every label the buttons can show in this width budget."""
        self._sync_button_caches()
        if budget >= self._unwrapped_threshold and self._unwrapped_sizes is not None:
            return self._unwrapped_sizes
        cached = self._control_sizes_cache.get(budget)
        if cached is not None:
            return cached
        sizes = self._measure_control_sizes(budget)
        self._control_sizes_cache[budget] = sizes
        return sizes

    def _measure_control_sizes(self, budget: int | None) -> ControlSizes:
        screen = self._screen
        primaries = [
            _size(screen.primary_button.hint_for_label(label, budget))
            for label in primary_labels(screen.strings)
        ]
        finish, cancel, stop = (
            _size(button.hint_for_label(button.text(), budget))
            for button in (
                screen.finish_button,
                screen.cancel_button,
                screen.stop_sound_button,
            )
        )
        skips = [
            _size(screen.skip_button.hint_for_label(label, budget))
            for label in skip_labels(screen.strings)
        ]
        # Stop Sound counts in every set: it shows whenever a sound plays.
        action_sets = [[finish, cancel, stop], *([skip, stop] for skip in skips)]
        return ControlSizes([], primaries, action_sets)

    def _column_chrome(self) -> ColumnChrome:
        column = self._screen.controls_column
        # The full margins: the fit decides how far the screen trims them.
        margins = self._screen.full_column_margins()
        frame = column.frameWidth() * 2
        return ColumnChrome(
            width=margins.left() + margins.right() + frame,
            height=margins.top() + margins.bottom() + frame,
            row_spacing=column.layout().spacing(),
            action_spacing=self._screen.secondary_actions.spacing(),
        )

    def _picker_size(self, room: int) -> Size:
        """The picker row in a column whose content is room wide."""
        return task_picker_row.row_size(self._screen.task_selector_panel, room)

    def _add_under_dial(self, readout: QBoxLayout) -> None:
        # The break suggestion and the clock role's task name stay under
        # the dial in both forms of the readout.
        readout.addWidget(self._screen.break_suggestion)
        readout.addWidget(self._screen.clock_task)

    def _arrange(self, compact: bool) -> None:
        screen = self._screen
        readout = screen.readout_layout
        picker = screen.task_selector_panel
        column = screen.controls_column.layout()
        while readout.count():
            readout.takeAt(0)
        if not compact:
            task_picker_row.set_stacked(picker, False)
            readout.addWidget(screen.clock, 1)
            self._add_under_dial(readout)
            column.insertWidget(0, picker)
            return
        # The readout and the picker sit together in the middle of their
        # side; each keeps the height its content asks for.
        column.removeWidget(picker)
        readout.addStretch(1)
        readout.addWidget(screen.clock)
        self._add_under_dial(readout)
        readout.addWidget(picker)
        readout.addStretch(1)
