from __future__ import annotations

from typing import Any

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .ui_motion import reveal
from .eliding_combo import ElidingComboBox
from .font_families import BRAND_CSS
from .localization import Strings
from .railway_palette import control_border, signal_accent
from .reflow_row import ReflowRow
from .wrapping_push_button import WrappingPushButton

PRIVACY_POLICY_URL = "https://pomodorough.egigoka.me/privacy"


def _app_font_scale() -> float:
    try:
        app = QApplication.instance()
        if app is not None and app.font().pointSizeF() > 0:
            return float(app.font().pointSizeF()) / 9.0
    except RuntimeError:
        pass
    return 1.0


def _coerce_count(value: Any) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _short_room_id(room: dict[str, Any]) -> str:
    raw = room.get("roomId")
    if isinstance(raw, str) and raw:
        return raw[:10].upper()
    return "?"


def _make_invite_field_growable(field: QPlainTextEdit) -> None:
    # Med: invite tickets vary in length; derive the minimum from font
    # metrics and let the layout grow the field instead of clipping.
    field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    try:
        frame = field.frameWidth() * 2
        margin = int(field.document().documentMargin() * 2)
        field.setMinimumHeight(
            field.fontMetrics().lineSpacing() * 3 + frame + margin
        )
    except RuntimeError:
        pass


def _panel_inset(panel: QFrame) -> int:
    """Width the panel's border and layout margins take from its rows."""
    border = panel.contentsMargins()
    margins = panel.layout().contentsMargins()
    return border.left() + border.right() + margins.left() + margins.right()


class NetworkScreen(QFrame):
    replication_mode_requested = Signal(str)
    privacy_policy_requested = Signal()
    delete_account_requested = Signal()
    create_room_requested = Signal(str)
    join_room_requested = Signal(str)
    copy_invite_requested = Signal()
    refresh_invite_requested = Signal()
    sync_now_requested = Signal()
    leave_room_requested = Signal()

    def __init__(
        self,
        strings: Strings,
        replication_mode: str,
        *,
        embedded: bool = False,
    ) -> None:
        super().__init__()
        self.strings = strings
        self._embedded = embedded
        # First-room guidance inputs. They are kept so the guidance can
        # answer a route request at once, before the next render.
        self._rendered_mode = replication_mode
        self._first_room_missing = False
        self._iroh_route_requested = False
        self._render_signature: tuple[Any, ...] | None = None
        self._available_width: int | None = None
        self.setObjectName("ticket")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._scroll: QScrollArea | None = None
        if embedded:
            self._content = QWidget(self)
            outer.addWidget(self._content, 1)
        else:
            self._scroll = QScrollArea(self)
            self._scroll.setWidgetResizable(True)
            self._scroll.setFrameShape(QFrame.Shape.NoFrame)
            # DSK-04: the page is no Tab stop; focus goes to its controls.
            self._scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            outer.addWidget(self._scroll, 1)
            self._content = QWidget(self._scroll)
        layout = QVBoxLayout(self._content)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(10)
        layout.addLayout(self._build_header())
        layout.addLayout(self._build_mode_row(replication_mode))
        self._build_notices(layout)
        layout.addWidget(self._build_iroh_panel())
        self._build_footer(layout)
        if self._scroll is not None:
            self._scroll.setWidget(self._content)
            self._connect_focus_scroll()
            # DSK-13: rows reflow when the page width or the font changes.
            self._scroll.viewport().installEventFilter(self)
        self._content.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            self._reflow_rows()
        return super().eventFilter(watched, event)

    def set_available_width(self, width: int) -> None:
        self._available_width = max(0, width)
        self._reflow_rows()

    def _reflow_rows(self) -> None:
        margins = self._content.layout().contentsMargins()
        if self._scroll is not None:
            host_width = self._scroll.viewport().width()
        elif self._available_width is not None:
            host_width = self._available_width
        else:
            host_width = self._content.width()
        width = host_width - margins.left() - margins.right()
        self._fit_route_selector(width)
        for row in (self._header_row, self._mode_row, self._account_row):
            row.fit(width)
        if self.iroh_panel.isVisible():
            panel_width = width - _panel_inset(self.iroh_panel)
            self._room_actions_row.fit(panel_width)
            self._fit_room_buttons(panel_width)

    def _fit_room_buttons(self, width: int) -> None:
        # The grid shares its editor column across all three rows. Reserve
        # the widest editor minimum before wrapping the adjacent actions.
        grid = self.iroh_panel.layout()
        buttons = (
            self.create_room_button,
            self.join_room_button,
            self.copy_invite_button,
        )
        visible_rows = [
            row for row, button in enumerate(buttons) if not button.isHidden()
        ] or [0]
        editor_width = max(
            grid.itemAtPosition(row, 0).minimumSize().width()
            for row in visible_rows
        )
        budget = max(0, width - editor_width - grid.horizontalSpacing())
        for button in buttons:
            button.set_width_budget(budget)

    def _fit_route_selector(self, width: int) -> None:
        """A route name wider than the page ends with an ellipsis. The
        selector's least width otherwise widens the page, which then
        scrolls sideways (DSK-13)."""
        combo = self.replication_mode_combo
        least = min(combo.minimumSizeHint().width(), max(width, 0))
        if combo.minimumWidth() != least:
            combo.setMinimumWidth(least)

    def _connect_focus_scroll(self) -> None:
        try:
            app = QApplication.instance()
        except RuntimeError:
            return
        if app is None:
            return
        try:
            app.focusChanged.connect(self._ensure_focus_visible)
        except (RuntimeError, TypeError):
            pass

    def _ensure_focus_visible(self, _old: object, now: object) -> None:
        if now is None or not isinstance(now, QWidget) or self._scroll is None:
            return
        try:
            if not self.isAncestorOf(now):
                return
            self._scroll.ensureWidgetVisible(now)
        except RuntimeError:
            pass

    def _build_header(self) -> ReflowRow:
        header = self._header_row = ReflowRow()
        heading = QVBoxLayout()
        title = QLabel(self.strings.text("network.title"))
        title.setObjectName("sectionTitle")
        title.setWordWrap(True)
        self._header_title = title
        heading.addWidget(title)
        self.save_status = QLabel()
        self.save_status.setWordWrap(True)
        heading.addWidget(self.save_status)
        if self._embedded:
            title.hide()
            self.save_status.hide()
        header.addLayout(heading)
        header.addStretch()
        self.network_status = QLabel(self.strings.text("network.not_connected"))
        self.network_status.setObjectName("countBadge")
        self.network_status.setWordWrap(True)
        self.network_status.setAccessibleName(
            self.strings.text("network.status_accessible")
        )
        header.addWidget(self.network_status)
        return header

    def _build_mode_row(self, replication_mode: str) -> ReflowRow:
        row = self._mode_row = ReflowRow()
        label = QLabel(self.strings.text("network.route"))
        label.setObjectName("microLabel")
        self.replication_mode_combo = ElidingComboBox()
        self.replication_mode_combo.setAccessibleName(
            self.strings.text("network.mode_accessible")
        )
        for mode in ("offline", "iroh", "centralized"):
            self.replication_mode_combo.addItem(
                self.strings.text(f"network.mode.{mode}"), mode
            )
        self.set_replication_mode(replication_mode)
        self.replication_mode_combo.currentIndexChanged.connect(
            self._request_replication_mode
        )
        row.addWidget(label)
        row.addWidget(self.replication_mode_combo, 1)
        return row

    def _request_replication_mode(self, index: int) -> None:
        mode = self.replication_mode_combo.itemData(index)
        if not isinstance(mode, str):
            return
        # The Iroh route is refused until a room exists and the selector
        # snaps back. The guidance then explains the refusal on any route.
        self._iroh_route_requested = mode == "iroh"
        if self._iroh_route_requested:
            self.iroh_panel.setVisible(True)
        self._render_signature = None
        self._render_first_room_guidance()
        self.replication_mode_requested.emit(mode)

    def set_replication_mode(self, mode: str) -> None:
        combo = getattr(self, "replication_mode_combo", None)
        if combo is None:
            return
        self._render_signature = None
        previous = combo.blockSignals(True)
        combo.setCurrentIndex(max(0, combo.findData(mode)))
        combo.blockSignals(previous)

    def _build_account_row(self) -> ReflowRow:
        row = self._account_row = ReflowRow()
        label = QLabel(self.strings.text("account.heading"))
        label.setObjectName("microLabel")
        # D48: pseudo-locale strings at 1.5x exceed the 640px viewport;
        # wrap the heading so the row keeps both buttons inside the scroll
        # viewport (Qt will not horizontal-scroll them into view in RTL).
        label.setWordWrap(True)
        self.privacy_policy_button = QPushButton(
            self.strings.text("account.privacy_policy")
        )
        self.privacy_policy_button.setAccessibleDescription(PRIVACY_POLICY_URL)
        self.privacy_policy_button.clicked.connect(self.privacy_policy_requested)
        self.delete_account_button = QPushButton(self.strings.text("account.delete"))
        self.delete_account_button.setObjectName("dangerButton")
        self.delete_account_button.clicked.connect(self.delete_account_requested)
        row.addWidget(label)
        row.addStretch()
        row.addWidget(self.privacy_policy_button)
        row.addWidget(self.delete_account_button)
        return row

    def _build_notices(self, layout: QVBoxLayout) -> None:
        self.network_unavailable = QLabel("")
        self.network_unavailable.setObjectName("privacyNotice")
        self.network_unavailable.setWordWrap(True)
        self.network_unavailable.setAccessibleName(
            self.strings.text("network.iroh_unavailable_accessible")
        )
        layout.addWidget(self.network_unavailable)
        self.iroh_first_room_guidance = QLabel(
            self.strings.text("iroh.first_room_guidance")
        )
        self.iroh_first_room_guidance.setObjectName("privacyNotice")
        self.iroh_first_room_guidance.setWordWrap(True)
        self.iroh_first_room_guidance.setAccessibleName(
            self.strings.text("iroh.first_room_accessible")
        )
        layout.addWidget(self.iroh_first_room_guidance)

    def _build_iroh_panel(self) -> QFrame:
        self.iroh_panel = QFrame()
        self.iroh_panel.setObjectName("networkPanel")
        layout = QGridLayout(self.iroh_panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setHorizontalSpacing(8)
        layout.setVerticalSpacing(8)
        layout.setColumnStretch(0, 1)
        self._build_create_row(layout)
        self._build_join_row(layout)
        self._build_invite_row(layout)
        self._build_actions(layout)
        return self.iroh_panel

    def _build_create_row(self, layout: QGridLayout) -> None:
        self.room_name_input = QLineEdit()
        self.room_name_input.setPlaceholderText(
            self.strings.text("network.room_name_placeholder")
        )
        self.room_name_input.setMaxLength(64)
        self.room_name_input.setAccessibleName(
            self.strings.text("network.room_name_accessible")
        )
        self.create_room_button = WrappingPushButton(
            self.strings.text("network.create_room")
        )
        self.create_room_button.setObjectName("primaryButton")
        self.create_room_button.setAccessibleName(
            self.strings.text("network.create_room_accessible")
        )
        self.create_room_button.clicked.connect(
            lambda: self.create_room_requested.emit(self.room_name_input.text())
        )
        layout.addWidget(self.room_name_input, 0, 0)
        layout.addWidget(self.create_room_button, 0, 1)

    def _build_join_row(self, layout: QGridLayout) -> None:
        self.invite_input = QPlainTextEdit()
        self.invite_input.setPlaceholderText(
            self.strings.text("network.invite_placeholder")
        )
        self.invite_input.setAccessibleName(
            self.strings.text("network.invite_accessible")
        )
        _make_invite_field_growable(self.invite_input)
        # DSK-02: a multi-line editor takes Tab as text by default, which
        # traps keyboard focus before JOIN ROOM and every later control.
        # A pasted ticket still keeps any tab characters it contains.
        self.invite_input.setTabChangesFocus(True)
        self.join_room_button = WrappingPushButton(
            self.strings.text("network.join_room")
        )
        self.join_room_button.setAccessibleName(
            self.strings.text("network.join_room_accessible")
        )
        self.join_room_button.clicked.connect(
            lambda: self.join_room_requested.emit(self.invite_input.toPlainText())
        )
        layout.addWidget(self.invite_input, 1, 0)
        layout.addWidget(self.join_room_button, 1, 1)

    def _build_invite_row(self, layout: QGridLayout) -> None:
        self.invite_output = QPlainTextEdit()
        self.invite_output.setReadOnly(True)
        self.invite_output.setPlaceholderText(
            self.strings.text("network.invite_output_placeholder")
        )
        self.invite_output.setAccessibleName(
            self.strings.text("network.invite_output_accessible")
        )
        _make_invite_field_growable(self.invite_output)
        self.copy_invite_button = WrappingPushButton(
            self.strings.text("network.copy_invite")
        )
        self.copy_invite_button.setAccessibleName(
            self.strings.text("network.copy_invite_accessible")
        )
        self.copy_invite_button.clicked.connect(self.copy_invite_requested)
        layout.addWidget(self.invite_output, 2, 0)
        layout.addWidget(self.copy_invite_button, 2, 1)

    def _build_actions(self, layout: QGridLayout) -> None:
        # D48: one line of four buttons forces a ~580px grid minimum, which
        # overflows the 640px viewport at 1.5x pseudo-locale fonts and hides
        # the account row's buttons in RTL (the scroller will not reveal
        # them). Two lines keep every button fully visible via vertical
        # scroll on every platform.
        # DSK-13: at twice the font the first line alone can be wider than
        # the panel, so its buttons stack when they do not fit side by side.
        primary = self._room_actions_row = ReflowRow()
        self.refresh_invite_button = QPushButton(
            self.strings.text("network.refresh_ticket")
        )
        self.refresh_invite_button.clicked.connect(self.refresh_invite_requested)
        self.sync_iroh_button = QPushButton(self.strings.text("network.sync_now"))
        self.sync_iroh_button.clicked.connect(self.sync_now_requested)
        primary.addWidget(self.refresh_invite_button)
        primary.addWidget(self.sync_iroh_button)
        primary.addStretch()
        layout.addLayout(primary, 3, 0, 1, 2)
        danger = QHBoxLayout()
        self.leave_room_button = QPushButton(self.strings.text("network.leave_room"))
        self.leave_room_button.setObjectName("dangerButton")
        self.leave_room_button.clicked.connect(self.leave_room_requested)
        danger.addStretch()
        danger.addWidget(self.leave_room_button)
        layout.addLayout(danger, 4, 0, 1, 2)

    def _build_footer(self, layout: QVBoxLayout) -> None:
        self.network_details = QLabel(self.strings.text("network.no_room"))
        self.network_details.setObjectName("device")
        self.network_details.setWordWrap(True)
        self.network_details.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByKeyboard
            | Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.network_details.setAccessibleName(
            self.strings.text("network.details_accessible")
        )
        layout.addWidget(self.network_details)
        privacy = QLabel(self.strings.text("network.privacy"))
        privacy.setObjectName("privacyNotice")
        privacy.setWordWrap(True)
        privacy.setAccessibleName(self.strings.text("network.privacy_accessible"))
        layout.addWidget(privacy)
        layout.addStretch()
        # Account & Privacy sits last: it is the rarely used, destructive
        # end of the screen, with delete as the final control.
        layout.addLayout(self._build_account_row())

    def _signature(
        self,
        *,
        replication_mode: str,
        iroh_status: str,
        iroh_details: dict[str, Any],
        invite: str,
        room: dict[str, Any] | None,
        available: bool,
        unavailable_reason: str,
        cloud_authenticated: bool,
        cloud_deleting_account: bool,
    ) -> tuple[Any, ...]:
        details = iroh_details if isinstance(iroh_details, dict) else {}
        room_dict = room if isinstance(room, dict) else None
        room_key = (
            (
                room_dict.get("roomId"),
                room_dict.get("roomName"),
                room_dict.get("peerCount"),
                room_dict.get("operationCount"),
                bool(room_dict.get("conflict")),
            )
            if room_dict is not None
            else (room is not None)
        )
        return (
            replication_mode,
            iroh_status,
            bool(details.get("joinPending")),
            details.get("peerCount"),
            details.get("operationCount"),
            bool(details.get("conflict")),
            invite,
            room_key,
            available,
            unavailable_reason,
            cloud_authenticated,
            cloud_deleting_account,
            self._iroh_route_requested,
        )

    def set_save_status(self, message: str) -> None:
        if self.save_status.text() != message:
            self.save_status.setText(message)
            if not self._embedded:
                reveal(self.save_status)

    def render(
        self,
        *,
        replication_mode: str,
        iroh_status: str,
        iroh_details: dict[str, Any],
        invite: str,
        room: dict[str, Any] | None,
        available: bool,
        unavailable_reason: str,
        cloud_authenticated: bool,
        cloud_deleting_account: bool,
    ) -> None:
        signature = self._signature(
            replication_mode=replication_mode, iroh_status=iroh_status,
            iroh_details=iroh_details, invite=invite, room=room,
            available=available, unavailable_reason=unavailable_reason,
            cloud_authenticated=cloud_authenticated,
            cloud_deleting_account=cloud_deleting_account,
        )
        if (
            signature == self._render_signature
            and self.replication_mode_combo.currentData() == replication_mode
        ):
            return
        self.set_replication_mode(replication_mode)
        self._render_signature = signature
        reveal(self)
        self._render_status_and_account(
            replication_mode, iroh_status, cloud_authenticated, cloud_deleting_account
        )
        self._render_controls(
            replication_mode, room, available, unavailable_reason, invite,
            joining=bool(iroh_details.get("joinPending")),
        )
        if room is None:
            self._render_without_room(available, unavailable_reason)
        else:
            self._render_room(room, iroh_details)
        if iroh_details.get("joinPending"):
            self.leave_room_button.setText(self.strings.text("action.cancel"))
            self.leave_room_button.setAccessibleName(self.strings.text("action.cancel"))

    def _render_status_and_account(
        self,
        replication_mode: str,
        iroh_status: str,
        cloud_authenticated: bool,
        cloud_deleting_account: bool,
    ) -> None:
        status = {
            "offline": self.strings.text("network.status.on_device"),
            "centralized": self.strings.text("network.status.cloud_route"),
        }.get(replication_mode, iroh_status)
        self.network_status.setText(status)
        self.delete_account_button.setEnabled(
            cloud_authenticated and not cloud_deleting_account
        )
        self._explain_when_disabled(
            self.delete_account_button,
            self.strings.text(
                "account.delete_disabled_in_progress"
                if cloud_deleting_account
                else "account.delete_disabled_signed_out"
            ),
        )

    def _render_controls(
        self,
        replication_mode: str,
        room: dict[str, Any] | None,
        available: bool,
        unavailable_reason: str,
        invite: str,
        *, joining: bool = False,
    ) -> None:
        active = replication_mode == "iroh" and room is not None
        self.network_unavailable.setText(unavailable_reason)
        self.network_unavailable.setVisible(bool(unavailable_reason))
        self._rendered_mode = replication_mode
        self._first_room_missing = available and room is None
        if room is not None:
            self._iroh_route_requested = False
        self._render_first_room_guidance()
        show_iroh = (
            replication_mode == "iroh"
            or self._iroh_route_requested
            or joining
        )
        self.iroh_panel.setVisible(show_iroh)
        self.iroh_panel.setEnabled(available or joining)
        self._set_room_controls_visibility(active=active, joining=joining)
        self.create_room_button.setEnabled(available and not active and not joining)
        self.join_room_button.setEnabled(available and not active and not joining)
        self.refresh_invite_button.setEnabled(available and active and not joining)
        self.sync_iroh_button.setEnabled(available and active and not joining)
        self.leave_room_button.setEnabled(active or joining)
        self.leave_room_button.setText(self.strings.text("network.leave_room"))
        self.leave_room_button.setAccessibleName(self.strings.text("network.leave_room"))
        self.copy_invite_button.setEnabled(bool(invite))
        self._explain_disabled_room_controls(available, unavailable_reason, joining)
        if self.invite_output.toPlainText() != invite:
            self.invite_output.setPlainText(invite)

    def _set_room_controls_visibility(self, *, active: bool, joining: bool) -> None:
        for widget in (
            self.invite_output,
            self.copy_invite_button,
            self.refresh_invite_button,
            self.sync_iroh_button,
        ):
            widget.setVisible(active)
        self.leave_room_button.setVisible(active or joining)

    def _render_first_room_guidance(self) -> None:
        """Show how to reach the Iroh route while no usable room exists.

        On the Cloud route the guidance read as a warning about the route
        in use, so there it shows only after the user asks for the Iroh
        route.
        """
        guided = self._first_room_missing and (
            self._rendered_mode != "centralized" or self._iroh_route_requested
        )
        self.iroh_first_room_guidance.setVisible(guided)
        self.replication_mode_combo.setAccessibleDescription(
            self.strings.text("iroh.first_room_guidance") if guided else ""
        )

    def _explain_disabled_room_controls(
        self, available: bool, unavailable_reason: str, joining: bool
    ) -> None:
        if not available and not joining:
            unavailable = unavailable_reason or self.strings.text(
                "network.iroh_not_packaged"
            )
            room_reason = invite_reason = unavailable
        else:
            room_reason = self.strings.text(
                "network.room_controls_disabled_joining"
                if joining
                else "network.room_controls_disabled"
            )
            invite_reason = self.strings.text("network.copy_invite_disabled")
        for button in (
            self.refresh_invite_button,
            self.sync_iroh_button,
            self.leave_room_button,
        ):
            self._explain_when_disabled(button, room_reason)
        self._explain_when_disabled(self.copy_invite_button, invite_reason)

    def _explain_when_disabled(self, button: QPushButton, reason: str) -> None:
        """Say why a control is off, in its tooltip and to screen readers.

        Only the screen's own state counts. When an outer container disables
        the whole screen, the reason given here would not be the real one.
        """
        explanation = "" if button.isEnabledTo(self) else reason
        button.setToolTip(explanation)
        button.setAccessibleDescription(explanation)

    def _render_without_room(self, available: bool, unavailable_reason: str) -> None:
        self.network_details.setText(
            self.strings.text("network.no_room")
            if available
            else unavailable_reason or self.strings.text("network.service_not_packaged")
        )

    def _render_room(
        self,
        room: dict[str, Any],
        iroh_details: dict[str, Any],
    ) -> None:
        if not isinstance(room, dict):
            room = {}
        if not isinstance(iroh_details, dict):
            iroh_details = {}
        peer_count = _coerce_count(
            iroh_details.get("peerCount", room.get("peerCount", 0))
        )
        operation_count = _coerce_count(
            iroh_details.get("operationCount", room.get("operationCount", 0))
        )
        conflict = iroh_details.get("conflict", room.get("conflict"))
        self.leave_room_button.setText(
            self.strings.text(
                "network.leave_rotate_room" if conflict else "network.leave_room"
            )
        )
        self.leave_room_button.setAccessibleName(
            self.strings.text("network.leave_conflicted_accessible")
            if conflict
            else self.strings.text("network.leave_accessible")
        )
        raw_name = room.get("roomName")
        name = (
            raw_name
            if isinstance(raw_name, str) and raw_name
            else self.strings.text("network.unnamed_room")
        )
        details = self.strings.text(
            "network.room_details",
            name=name.upper(),
            room_id=_short_room_id(room),
            peers=peer_count,
            records=operation_count,
        )
        if conflict:
            details += self.strings.text("network.repair_required")
        self.network_details.setText(details)

    @staticmethod
    def stylesheet(palette: QPalette | None = None) -> str:
        scale = _app_font_scale()
        sheet = """
        QFrame#networkPanel { background: palette(base); border: 2px solid @border; }
        QLabel#privacyNotice { color: palette(text); background: palette(alternate-base); border-left: 4px solid @signal; padding: 8px; font-family: @brand; font-size: 9px; }
        """
        palette = palette or QApplication.palette()
        return (
            sheet.replace("@brand", BRAND_CSS)
            .replace("@signal", signal_accent(palette))
            .replace("@border", control_border(palette))
            .replace("font-size: 9px", f"font-size: {6.75 * scale:.1f}pt")
        )
