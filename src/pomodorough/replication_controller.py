from __future__ import annotations

import secrets
import sqlite3
import threading
from dataclasses import dataclass
from functools import wraps
from typing import Any, Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

from .controller_outcomes import (
    ControllerOutcome,
    EmitFailure,
    EmitNotice,
    LoadState,
    Render,
    RenderNetwork,
    ShowStatus,
    done,
    returning,
)
from .destructive_confirmation import confirm_destructive_action
from .failure_notice import describe_failure
from .iroh_protocol import (
    IrohProtocolError,
    UnsupportedInviteVersionError,
    room_id_for_secret,
)
from .iroh_v3_join import parse_room_invite
from .sentry_monitoring import (
    add_domain_breadcrumb,
    capture_exception,
    normalize_sync_mode,
    set_sync_mode,
)
from .shared_core import SharedCoreError


def _workspace_transition(action: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(action)
    def serialized(self: ReplicationController, *args: Any, **kwargs: Any) -> Any:
        context = self._context()
        lock = getattr(context.iroh, "workspace_lock", self._workspace_lock)
        with lock:
            if self._context().closed:
                self._cancel_iroh_join()
                return done()
            if self._transition_busy:
                return done(EmitNotice(context.strings.text("network.wait_join")))
            self._transition_busy = True
            try:
                return action(self, *args, **kwargs)
            finally:
                self._transition_busy = False
    return serialized


@dataclass(frozen=True, slots=True)
class ReplicationContext:
    store: Any
    cloud: Any
    iroh: Any | None
    strings: Any
    closed: bool


@dataclass(frozen=True, slots=True)
class ReplicationPorts:
    context: Callable[[], ReplicationContext]
    apply_outcome: Callable[[ControllerOutcome[Any]], None]
    dialog_parent: Callable[[], QWidget]
    replication_mode_data: Callable[[int], Any]
    set_replication_mode: Callable[[str], None]
    show_screen: Callable[[int, bool], None]
    focus_create_room: Callable[[Qt.FocusReason], None]
    room_name_text: Callable[[], str]
    invite_text: Callable[[], str]
    clear_invite_input: Callable[[], None]
    iroh_failure: Callable[[str], None]
    room_completions: Callable[[str], list[dict[str, Any]]]


class ReplicationController:
    """Owns replication route and Iroh room connection state."""

    def __init__(self, ports: ReplicationPorts) -> None:
        self._ports = ports
        self.mode = "offline"
        self.iroh_status = ""
        self.iroh_details: dict[str, Any] = {}
        self.iroh_invite = ""
        self.cloud_restore_after_iroh_stop = False
        self.iroh_join_pending = False
        self._workspace_lock = threading.RLock()
        self._transition_busy = False
        self._join_generation = 0
        self._joining_room_id: str | None = None

    def _context(self) -> ReplicationContext:
        return self._ports.context()

    @property
    def iroh_details(self) -> dict[str, Any]:
        if self.iroh_join_pending:
            return {**self._iroh_details, "joinPending": True}
        return self._iroh_details

    @iroh_details.setter
    def iroh_details(self, details: dict[str, Any]) -> None:
        self._iroh_details = details

    @_workspace_transition
    def restore_replication(self) -> ControllerOutcome[None]:
        context = self._context()
        if context.closed or self.iroh_join_pending:
            return done()
        set_sync_mode(self.mode)
        if self.mode == "centralized":
            context.cloud.restore()
            return done()
        context.cloud.cancel_restore()
        if self.mode != "iroh":
            return done(RenderNetwork())
        room_id = context.store.active_iroh_room_id
        if context.iroh is None or room_id is None:
            self.iroh_status = context.strings.text("network.unavailable")
            self._ports.iroh_failure(
                context.strings.text("network.iroh_saved_unavailable")
            )
            return done()
        available, _reason = context.iroh.availability()
        if not available:
            self.iroh_status = context.strings.text("network.unavailable")
            return done(
                ShowStatus(context.strings.text("network.iroh_not_packaged")),
                RenderNetwork(),
            )
        return self._start_iroh_room(room_id)

    def _start_iroh_room(
        self, room_id: str, *, emit_invite: bool = False
    ) -> ControllerOutcome[None]:
        """Opens the room's route. A room without its own event log gets one first."""
        context = self._context()
        without_log = not context.store.is_event_log_active()
        if without_log:
            try:
                context.store.start_iroh_room_log(self._ports.room_completions(room_id))
            except (OSError, sqlite3.Error, SharedCoreError, ValueError) as error:
                capture_exception(error)
                self.iroh_status = context.strings.text("network.unavailable")
                return done(EmitFailure(error), RenderNetwork())
        context.iroh.start_room(room_id, emit_invite=emit_invite)
        return done(LoadState(), Render()) if without_log else done()

    @_workspace_transition
    def replication_mode_changed(self, selection: int | str) -> ControllerOutcome[None]:
        mode = (
            selection
            if isinstance(selection, str)
            else self._ports.replication_mode_data(selection)
        )
        if not isinstance(mode, str):
            return done()
        cancelled_join = self.iroh_join_pending and mode in {"offline", "centralized"}
        if cancelled_join:
            self._cancel_iroh_join()
        elif mode == self.mode:
            return done()
        if not self._replication_transition_ready_value(mode):
            if cancelled_join:
                self._resume_route_after_cancelled_join()
            return done()
        context = self._context()
        try:
            context.store.set_replication_mode(mode)
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D41: infra failure reports to Sentry, still notice-only for user.
            capture_exception(error)
            return self._mode_persist_failed(error, cancelled_join=cancelled_join)
        except ValueError as error:
            return self._mode_persist_failed(error, cancelled_join=cancelled_join)
        previous = self.mode
        self.mode = mode
        self._record_mode_switch(previous, mode, cancelled_join=cancelled_join)
        started = self._activate_replication_mode_value(previous, mode)
        failures = (effect for effect in started.effects if isinstance(effect, EmitFailure))
        return done(*failures, LoadState(), Render())

    def _record_mode_switch(
        self, previous: str, mode: str, *, cancelled_join: bool
    ) -> None:
        set_sync_mode(mode)
        add_domain_breadcrumb(
            "sync.mode",
            "replication mode switched",
            data={
                "from_mode": normalize_sync_mode(previous) or "unknown",
                "to_mode": normalize_sync_mode(mode) or "unknown",
                "cancelled_join": cancelled_join,
            },
        )

    def _mode_persist_failed(
        self, error: Exception, *, cancelled_join: bool
    ) -> ControllerOutcome[None]:
        self._ports.set_replication_mode(self.mode)
        if not cancelled_join:
            return done(EmitFailure(error))
        self._resume_route_after_cancelled_join()
        return done(EmitFailure(error), LoadState(), Render())

    def _resume_route_after_cancelled_join(self) -> None:
        # Join start retired the cloud route. A cancellation that cannot
        # complete its transition leaves the controller centralized, so the
        # route must resume or the revision stream never restarts.
        if self.mode == "centralized":
            self._context().cloud.resume_restore()

    def replication_transition_ready(self, mode: str) -> ControllerOutcome[bool]:
        return returning(self._replication_transition_ready_value(mode))

    def _replication_transition_ready_value(self, mode: str) -> bool:
        context = self._context()
        if context.closed or self.iroh_join_pending:
            self._ports.set_replication_mode(self.mode)
            self._ports.apply_outcome(
                done(EmitNotice(context.strings.text("network.wait_join")))
            )
            return False
        if mode == "iroh" and not self._iroh_transition_ready_value():
            return False
        if self.mode == "centralized" and context.cloud.busy:
            self._ports.set_replication_mode(self.mode)
            self._ports.apply_outcome(
                done(EmitNotice(context.strings.text("network.wait_cloud")))
            )
            return False
        return True

    def iroh_transition_ready(self) -> ControllerOutcome[bool]:
        return returning(self._iroh_transition_ready_value())

    def _iroh_transition_ready_value(self) -> bool:
        context = self._context()
        if context.closed or self.iroh_join_pending:
            return False
        if context.iroh is None:
            self._ports.set_replication_mode(self.mode)
            self._ports.apply_outcome(
                done(EmitNotice(context.strings.text("network.iroh_not_packaged")))
            )
            return False
        available, _reason = context.iroh.availability()
        if not available:
            self._ports.set_replication_mode(self.mode)
            self._ports.apply_outcome(
                done(EmitNotice(context.strings.text("network.iroh_not_packaged")))
            )
            return False
        if context.store.active_iroh_room_id is not None:
            return True
        try:
            if self._saved_iroh_room_ready_value():
                return True
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D41: infra failure reports to Sentry, still notice-only for user.
            capture_exception(error)
            self._ports.set_replication_mode(self.mode)
            self._ports.apply_outcome(done(EmitFailure(error)))
            return False
        except ValueError as error:
            self._ports.set_replication_mode(self.mode)
            self._ports.apply_outcome(done(EmitFailure(error)))
            return False
        self._ports.set_replication_mode(self.mode)
        self._ports.show_screen(3, False)
        self._ports.focus_create_room(Qt.FocusReason.ShortcutFocusReason)
        self._ports.apply_outcome(
            done(ShowStatus(context.strings.text("iroh.first_room_guidance"), 10_000))
        )
        return False

    def _saved_iroh_room_ready_value(self) -> bool:
        store = self._context().store
        connection = getattr(store, "connection", None)
        if connection is None:
            return False
        room = connection.execute(
            "SELECT room_id, conflict FROM iroh_rooms WHERE EXISTS "
            "(SELECT 1 FROM iroh_records AS records WHERE records.room_id = "
            "iroh_rooms.room_id AND records.domain = 'genesis' AND "
            "records.operation_id = 'genesis') OR room_id = "
            "CASE WHEN json_valid(workspace) THEN "
            "json_extract(workspace, '$.metadata.eventLogCutover.roomId') END "
            "ORDER BY created_at_ms DESC LIMIT 1"
        ).fetchone()
        if room is None:
            return False
        if room["conflict"] is not None:
            raise ValueError("Saved Iroh room requires repair before activation.")
        room_id = str(room["room_id"])
        if room_id_for_secret(store.iroh_room_secret(room_id)) != room_id:
            raise ValueError("Saved Iroh room secret does not match room identity.")
        return True

    @_workspace_transition
    def activate_replication_mode(
        self, previous: str, mode: str
    ) -> ControllerOutcome[None]:
        if self.iroh_join_pending:
            return done()
        return self._activate_replication_mode_value(previous, mode)

    def _activate_replication_mode_value(
        self, previous: str, mode: str
    ) -> ControllerOutcome[None]:
        context = self._context()
        if mode != "centralized":
            self.cloud_restore_after_iroh_stop = False
            context.cloud.cancel_restore()
        if previous == "iroh" and context.iroh is not None:
            # Centralized restores after Iroh reports NOT CONNECTED.
            self.cloud_restore_after_iroh_stop = mode == "centralized"
            context.iroh.stop()
        elif mode == "centralized":
            context.cloud.resume_restore()
        if mode == "iroh" and context.iroh is not None:
            room_id = context.store.active_iroh_room_id
            if room_id:
                return self._start_iroh_room(room_id)
        return done()

    @_workspace_transition
    def create_iroh_room(
        self, requested_name: str | None = None
    ) -> ControllerOutcome[None]:
        context = self._context()
        if self.iroh_join_pending:
            return done(EmitNotice(context.strings.text("network.wait_join")))
        if context.iroh is None:
            return done(EmitNotice(context.strings.text("network.iroh_not_packaged")))
        available, _reason = context.iroh.availability()
        if not available:
            return done(EmitNotice(context.strings.text("network.iroh_not_packaged")))
        if self.mode == "centralized" and context.cloud.busy:
            return done(EmitNotice(context.strings.text("network.wait_cloud_open")))
        name = (
            requested_name.strip()
            if isinstance(requested_name, str) and requested_name.strip()
            else self._ports.room_name_text().strip() or None
        )
        try:
            room_id = context.store.create_iroh_room(secrets.token_bytes(32), name)
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D41: infra failure reports to Sentry, still notice-only for user.
            capture_exception(error)
            return done(
                EmitFailure(error, lambda: self.create_iroh_room(requested_name))
            )
        except ValueError as error:
            return done(EmitFailure(error))
        self.mode = "iroh"
        set_sync_mode(self.mode)
        add_domain_breadcrumb("iroh.room", "iroh room created")
        # A late NOT CONNECTED from the room stopped for Cloud must not restore it now.
        self.cloud_restore_after_iroh_stop = False
        context.cloud.cancel_restore()
        self._ports.set_replication_mode(self.mode)
        self._ports.apply_outcome(done(LoadState(), Render()))
        return self._start_iroh_room(room_id, emit_invite=True)

    @_workspace_transition
    def join_iroh_room(
        self, requested_invite: str | None = None
    ) -> ControllerOutcome[None]:
        context = self._context()
        if context.iroh is None:
            return done(EmitNotice(context.strings.text("network.iroh_not_packaged")))
        available, _reason = context.iroh.availability()
        if not available:
            return done(EmitNotice(context.strings.text("network.iroh_not_packaged")))
        if self.mode == "centralized" and context.cloud.busy:
            return done(EmitNotice(context.strings.text("network.wait_cloud_join")))
        try:
            invite_text = (
                requested_invite.strip()
                if isinstance(requested_invite, str)
                else self._ports.invite_text().strip()
            )
            invite = parse_room_invite(invite_text)
            if self.iroh_join_pending:
                return done(EmitNotice(context.strings.text("network.wait_join")))
            context.store.prepare_iroh_join(
                invite.room_id,
                invite.room_secret,
                invite.room_name,
                invite.endpoint_id,
                invite.endpoint_ticket,
            )
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D41: infra failure reports to Sentry, still notice-only for user.
            # IrohProtocolError subclasses ValueError and stays validation-only.
            capture_exception(error)
            return done(EmitFailure(error))
        except UnsupportedInviteVersionError:
            return done(
                EmitNotice(context.strings.text("network.iroh_invite_update_required"))
            )
        except (IrohProtocolError, ValueError):
            # The invite text is the user's own input; name what to change.
            return done(EmitNotice(context.strings.text("network.iroh_invite_invalid")))
        return self._start_iroh_join(invite)

    def _start_iroh_join(self, invite: Any) -> ControllerOutcome[None]:
        context = self._context()
        self.iroh_status = context.strings.text("network.status.joining_room")
        self.iroh_join_pending = True
        add_domain_breadcrumb("iroh.room", "iroh room join started")
        self.cloud_restore_after_iroh_stop = False
        self._joining_room_id = invite.room_id
        self._join_generation += 1
        generation = self._join_generation
        context.iroh.join_allowed = lambda: (
            self.iroh_join_pending and generation == self._join_generation
            and not self._context().closed
        )
        try:
            context.cloud.cancel_restore()
            self._ports.apply_outcome(done(RenderNetwork()))
            context.iroh.join_room(invite, self._ports.room_completions(invite.room_id))
        except Exception as error:
            # D32: join infrastructure failure is unexpected after invite
            # validation, so report it staying non-fatal. User-visible
            # outcome still surfaces via iroh_failure below.
            add_domain_breadcrumb(
                "iroh.room", "iroh room join failed", level="warning"
            )
            capture_exception(error)
            self._cancel_iroh_join()
            if self.mode == "centralized":
                context.cloud.restore()
            return self.iroh_failure(describe_failure(context.strings, error).sentence)
        return done()

    def _cancel_iroh_join(self) -> None:
        if not self.iroh_join_pending:
            return
        self.iroh_join_pending = False
        self._joining_room_id = None
        self._join_generation += 1
        context = self._context()
        if context.iroh is not None:
            context.iroh.stop()
        if not context.closed:
            self.mode = context.store.replication_mode
            set_sync_mode(self.mode)
        add_domain_breadcrumb("iroh.room", "iroh room join cancelled")

    @_workspace_transition
    def leave_iroh_room(self) -> ControllerOutcome[None]:
        context = self._context()
        if self.iroh_join_pending:
            self._cancel_iroh_join()
            try:
                context.store.set_replication_mode("offline")
            except (OSError, sqlite3.Error, SharedCoreError) as error:
                # D41: infra failure reports to Sentry, still notice-only.
                capture_exception(error)
                return self._mode_persist_failed(error, cancelled_join=True)
            except ValueError as error:
                return self._mode_persist_failed(error, cancelled_join=True)
            self.mode = "offline"
            set_sync_mode(self.mode)
            add_domain_breadcrumb(
                "iroh.room", "iroh room left", data={"outcome": "cancelled_join"}
            )
            self._ports.set_replication_mode(self.mode)
            return done(LoadState(), Render())
        confirmed = confirm_destructive_action(
            self._ports.dialog_parent(),
            title=context.strings.text("network.leave_title"),
            detail=context.strings.text("network.leave_detail"),
            action=context.strings.text("network.leave_confirm"),
            cancel=context.strings.text("dialog.cancel"),
        )
        if not confirmed or self._context().closed:
            return done()
        try:
            context.store.leave_iroh_room()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D41: infra failure reports to Sentry, still notice-only for user.
            capture_exception(error)
            return done(EmitFailure(error))
        except ValueError as error:
            return done(EmitFailure(error))
        if context.iroh is not None:
            context.iroh.stop()
        self.mode = "offline"
        set_sync_mode(self.mode)
        add_domain_breadcrumb("iroh.room", "iroh room left", data={"outcome": "left"})
        self.iroh_invite = ""
        self._ports.set_replication_mode(self.mode)
        return done(LoadState(), Render())

    def refresh_iroh_invite(self) -> ControllerOutcome[None]:
        iroh = self._context().iroh
        if iroh is not None:
            iroh.refresh_invite()
        return done()

    def sync_iroh_now(self) -> ControllerOutcome[None]:
        context = self._context()
        if context.iroh is not None:
            try:
                context.store.capture_local_iroh_records()
            except (OSError, sqlite3.Error, SharedCoreError) as error:
                # D41: infra failure reports to Sentry, still notice-only.
                capture_exception(error)
                return done(EmitFailure(error, self.sync_iroh_now))
            except ValueError as error:
                return done(EmitFailure(error))
            context.iroh.sync_now()
        return done()

    def copy_iroh_invite(self) -> ControllerOutcome[None]:
        if not self.iroh_invite:
            return done()
        QApplication.clipboard().setText(self.iroh_invite)
        return done(
            ShowStatus(self._context().strings.text("network.invite_copied"), 5000)
        )

    def iroh_status_changed(self, status: str) -> ControllerOutcome[None]:
        self.iroh_status = status
        context = self._context()
        if context.closed:
            self._cancel_iroh_join()
            return done()
        if (status == "NOT CONNECTED" and self.iroh_join_pending
                and getattr(context.iroh, "join_pending", True) is False
                and getattr(context.iroh, "join_outcome", None) != "joined"):
            self._cancel_iroh_join()
            if self.mode == "centralized":
                context.cloud.resume_restore()
        if status == "NOT CONNECTED" and self.cloud_restore_after_iroh_stop:
            self.cloud_restore_after_iroh_stop = False
            context.cloud.resume_restore()
        return done(RenderNetwork())

    def iroh_details_changed(self, details: dict[str, Any]) -> ControllerOutcome[None]:
        self.iroh_details = details if isinstance(details, dict) else {}
        return done(RenderNetwork())

    def iroh_invite_ready(self, invite: str) -> ControllerOutcome[None]:
        self.iroh_invite = invite
        return done(RenderNetwork())

    def iroh_joined(self) -> ControllerOutcome[None]:
        context = self._context()
        if context.closed:
            self._cancel_iroh_join()
            return done()
        if not self.iroh_join_pending or getattr(context.iroh, "join_pending", False):
            return done()
        if getattr(context.iroh, "join_outcome", "joined") != "joined":
            return done()
        if (self._joining_room_id is not None
                and context.store.active_iroh_room_id != self._joining_room_id):
            return done()
        self.iroh_join_pending = False
        self._joining_room_id = None
        self.mode = "iroh"
        set_sync_mode(self.mode)
        add_domain_breadcrumb("iroh.room", "iroh room joined")
        self._ports.set_replication_mode(self.mode)
        self._ports.clear_invite_input()
        return done(LoadState(), Render())

    def iroh_projection_changed(self) -> ControllerOutcome[None]:
        if self.mode != "iroh":
            return done()
        return done(LoadState(), Render())

    def iroh_failure(self, message: str) -> ControllerOutcome[None]:
        context = self._context()
        if context.closed:
            self._cancel_iroh_join()
            return done()
        if self.iroh_join_pending and getattr(context.iroh, "join_pending", False):
            return done()
        if self.iroh_join_pending and getattr(context.iroh, "join_outcome", None) == "joined":
            return done()
        join_failed = self.iroh_join_pending
        self.iroh_join_pending = False
        self._joining_room_id = None
        self._join_generation += 1
        if join_failed:
            add_domain_breadcrumb(
                "iroh.room", "iroh room join failed", level="warning"
            )
        self._ports.apply_outcome(done(ShowStatus(message, 15_000)))
        if join_failed and context.store.replication_mode == "centralized":
            context.cloud.resume_restore()
        return done(RenderNetwork())
