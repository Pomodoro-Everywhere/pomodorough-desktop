from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Literal

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox, QWidget

from .controller_outcomes import (
    ActivatePersistedResolution,
    ControllerOutcome,
    EmitFailure,
    EmitNotice,
    NoteRefusedChanges,
    LoadState,
    MaybeAutoStartBreak,
    Render,
    RenderNetwork,
    SchedulePendingAutoBreak,
    SetAccountState,
    ShowStatus,
    Synchronize,
    done,
    returning,
)
from .delete_account_dialog import CONFIRMATION_WORD, ask_delete_account_confirmation
from .destructive_confirmation import add_cancel_button, confirm_destructive_action
from .pending_task_deletion import unfinished_task_deletion_count
from .sentry_monitoring import add_domain_breadcrumb, capture_exception
from .secure_store import SecureStoreError
from .shared_core import SharedCoreError

_ACTIVE_STATUSES = frozenset({"running", "paused"})
_BOOTSTRAP_STRATEGIES = frozenset({"replace_remote", "keep_remote", "merge"})


@dataclass(frozen=True, slots=True)
class AccountResolutionContext:
    store: Any
    cloud: Any
    strings: Any
    user: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class AccountPresentation:
    authenticated: bool
    text: str
    tooltip: str
    accessible_name: str


def build_account_presentation(
    strings: Any,
    *,
    authenticated: bool,
    account_switch_pending: bool = False,
    history_resolution_active: bool = False,
) -> AccountPresentation:
    if not authenticated:
        return AccountPresentation(
            authenticated=False,
            text=strings.text("account.sign_in"),
            tooltip=strings.text("account.sign_in_google"),
            accessible_name=strings.text("account.sign_in_google"),
        )
    if account_switch_pending:
        return AccountPresentation(
            authenticated=True,
            text="!",
            tooltip=strings.text("account.switch_tooltip"),
            accessible_name=strings.text("account.switch_required"),
        )
    if history_resolution_active:
        return AccountPresentation(
            authenticated=True,
            text="!",
            tooltip=strings.text("account.resolution_tooltip"),
            accessible_name=strings.text("account.resolution_required"),
        )
    # Quiet sync: synced, syncing and queued all look the same here. The
    # Sync screen carries that detail; the banner covers what needs the user.
    return AccountPresentation(
        authenticated=True,
        text=strings.text("account.button"),
        tooltip=strings.text("account.signed_in_tooltip"),
        accessible_name=strings.text("account.signed_in"),
    )


@dataclass(frozen=True, slots=True)
class AccountResolutionPorts:
    context: Callable[[], AccountResolutionContext]
    apply_outcome: Callable[[ControllerOutcome[Any]], None]
    response_timing: Callable[[dict[str, Any]], dict[str, int | None]]
    dialog_parent: Callable[[], QWidget]
    present_account: Callable[[AccountPresentation], None]
    prompt_history_resolution: Callable[[], str | None]
    confirm_history_resolution: Callable[[str], bool]
    choose_resolution_account_action: Callable[[], str | None]
    choose_account_switch_action: Callable[[], str | None]
    continue_history_resolution: Callable[[], None]
    bootstrap_ready: Callable[[dict[str, Any]], None]
    signed_in: Callable[[dict[str, Any]], None]
    clear_sync_request: Callable[[], None]
    local_preview: Callable[[], dict[str, Any]] | None = None
    completion_count: Callable[[], int] = lambda: 0
    use_account_board: Callable[[], None] = lambda: None
    exchange_completions: Callable[[dict[str, Any]], None] | None = None


class AccountResolutionController:
    """Owns account switching and persisted history-resolution lifecycle."""

    def __init__(self, ports: AccountResolutionPorts) -> None:
        self._ports = ports
        self.account_synced = False
        # Quiet sync case 1: set when the server ended the session, cleared
        # by the window once the account is signed in again.
        self.sign_in_expired = False
        self.history_resolution_active = False
        self.resolution_user: dict[str, Any] | None = None
        self.resolution_phase: str | None = None
        self.resolution_preview: dict[str, Any] | None = None
        self.resolution_request_id: str | None = None
        self._use_account_board = False
        self.resolution_retry_paused = False
        self.resolution_retry_scheduled = False
        self.resolution_corruption: str | None = None
        self.account_switch_user: dict[str, Any] | None = None
        self._sign_out_phase: Literal["reset", "credentials"] | None = None
        self.deletion_pending = False
        self._deletion_retry_scheduled = False
        self._deletion_diagnostic: str | None = None
        self._deletion_denied = False

    def _context(self) -> AccountResolutionContext:
        return self._ports.context()

    def activate_persisted_resolution(self) -> ControllerOutcome[bool]:
        context = self._context()
        try:
            marker = context.store.get_meta("accountDeletionCleanup", None)
            if isinstance(marker, dict):
                self._fence_deletion()
                self._schedule_deletion_retry()
                return returning(True, LoadState())
            pending = context.store.pending_resolution()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            self._enter_corrupted_resolution_value(context.user, str(error))
            return returning(True, EmitFailure(error))
        except ValueError as error:
            # validation stays silent
            self._enter_corrupted_resolution_value(context.user, str(error))
            return returning(True)
        if pending is None:
            return returning(False)
        self.history_resolution_active = True
        self.resolution_user = pending["owner"]
        self.resolution_phase = "resolve"
        self.resolution_preview = None
        self.resolution_request_id = None
        self.resolution_retry_paused = False
        return returning(True)

    def schedule_resolution_retry(self) -> ControllerOutcome[None]:
        if self.resolution_retry_scheduled:
            return done()
        self.resolution_retry_scheduled = True
        QTimer.singleShot(100, self._retry_history_resolution_callback)
        return done()

    def _retry_history_resolution_callback(self) -> None:
        self.resolution_retry_scheduled = False
        self._ports.continue_history_resolution()

    def retry_history_resolution(self) -> ControllerOutcome[None]:
        self.resolution_retry_scheduled = False
        self._ports.continue_history_resolution()
        return done()

    def resume_history_resolution(self) -> ControllerOutcome[None]:
        if self._sign_out_phase is not None or not self.history_resolution_active:
            return done()
        self.resolution_retry_paused = False
        if self.resolution_phase == "choice" and self.resolution_preview is not None:
            self._ports.bootstrap_ready(self.resolution_preview)
            return done()
        return self.continue_history_resolution()

    def continue_history_resolution(self) -> ControllerOutcome[None]:
        context = self._context()
        if (
            not self.history_resolution_active
            or self._sign_out_phase is not None
            or self.resolution_retry_paused
            or not context.cloud.authenticated
            or self.resolution_user is None
            or self.account_switch_user is not None
        ):
            return done()
        if context.cloud.busy:
            return self.schedule_resolution_retry()
        if self.resolution_phase == "resolve":
            try:
                pending = context.store.pending_resolution(
                    str(self.resolution_user.get("id", ""))
                )
            except (OSError, sqlite3.Error, SharedCoreError) as error:
                capture_exception(error)
                self.resolution_retry_paused = True
                return done(EmitFailure(error))
            except ValueError as error:
                # validation stays silent
                self.resolution_retry_paused = True
                return done(EmitFailure(error))
            if pending is None:
                self.resolution_phase = "preview"
            else:
                request = pending["request"]
                self.resolution_request_id = request.get("requestId")
                self._use_account_board = request.get("strategy") == "keep_remote"
                context.cloud.resolve_bootstrap(request)
                return done()
        if self.resolution_phase == "preview":
            context.cloud.preview_bootstrap()
        return done()

    def bootstrap_ready(self, response: dict[str, Any]) -> ControllerOutcome[None]:
        if self._sign_out_phase is not None:
            return done()
        if not self.history_resolution_active or self.resolution_user is None:
            return done()
        context = self._context()
        self.resolution_phase = "choice"
        try:
            plan = context.store.bootstrap_resolution_plan(
                response,
                **self._ports.response_timing(response),
            )
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D53: infra failure reports to Sentry, still pause+notice.
            capture_exception(error)
            self.resolution_phase = "preview"
            self.resolution_preview = None
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        except (KeyError, TypeError, ValueError) as error:
            # validation stays silent
            self.resolution_phase = "preview"
            self.resolution_preview = None
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        self.resolution_preview = response
        capability_error = self._observe_open_ended_capability(
            context.store, response
        )
        if capability_error is not None:
            self._ports.apply_outcome(done(EmitFailure(capability_error)))
        return self._prepare_bootstrap_resolution(context, plan)

    def _prepare_bootstrap_resolution(
        self, context: AccountResolutionContext, plan: dict[str, Any]
    ) -> ControllerOutcome[None]:
        strategy = self._select_bootstrap_strategy(plan)
        if strategy is None:
            self.resolution_retry_paused = True
            return done()
        try:
            context.store.prepare_resolution(
                self.resolution_user,
                int(plan["expectedRevision"]),
                strategy,
            )
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D53: infra failure reports to Sentry, still pause+notice.
            capture_exception(error)
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        except (KeyError, TypeError, ValueError) as error:
            # validation stays silent
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        self.resolution_phase = "resolve"
        return self.continue_history_resolution()

    def _select_bootstrap_strategy(self, plan: dict[str, Any]) -> str | None:
        strategy = plan["strategy"]
        source = "auto"
        if strategy is None:
            source = "prompt"
            strategy = self._ports.prompt_history_resolution()
            if strategy is None or not self._ports.confirm_history_resolution(strategy):
                add_domain_breadcrumb("bootstrap", "bootstrap choice cancelled")
                return None
        safe_strategy = strategy if strategy in _BOOTSTRAP_STRATEGIES else "other"
        add_domain_breadcrumb(
            "bootstrap",
            "bootstrap strategy selected",
            data={"strategy": safe_strategy, "source": source},
        )
        return strategy

    def _active_timer_line(self, timer: Any) -> str | None:
        if not isinstance(timer, dict) or timer.get("status") not in _ACTIVE_STATUSES:
            return None
        strings = self._context().strings
        return strings.text(
            "resolution.preview_timer",
            phase=strings.text(f"phase.{timer['phase']}"),
            status=strings.text(f"status.{timer['status']}"),
        )

    def _merge_detail(self, detail: str) -> str:
        """Say which timer survives when both sides have one in progress."""
        if self._ports.local_preview is None or self.resolution_preview is None:
            return detail
        sides = (self._ports.local_preview(), self.resolution_preview)
        if not all(self._active_timer_line(side.get("canonicalTimer")) for side in sides):
            return detail
        note = self._context().strings.text("resolution.confirm_both_timers")
        return f"{detail}\n\n{note}"

    def _preview(self, detail: str) -> str:
        if self._ports.local_preview is None or self.resolution_preview is None:
            return detail
        strings = self._context().strings
        lines = [detail]
        for source, state in (("resolution.device", self._ports.local_preview()),
                              ("resolution.account", self.resolution_preview)):
            durations = state.get("durationsMs", {})
            times = [int(durations.get(phase, 0)) // 60_000
                     for phase in ("focus", "short_break", "long_break")]
            auto = "resolution.auto_on" if state.get("autoStartBreaks") else "resolution.auto_off"
            summary = strings.text(
                "resolution.preview", source=strings.text(source), tasks=len(state.get("tasks", [])),
                sessions=len(state.get("history", [])), focus=times[0], short=times[1], long=times[2],
                auto=strings.text(auto),
            )
            timer = self._active_timer_line(state.get("canonicalTimer"))
            lines.append(f"{summary}\n{timer}" if timer else summary)
        return "\n\n".join(lines)

    def prompt_history_resolution(self) -> ControllerOutcome[str | None]:
        strings = self._context().strings
        dialog = QMessageBox(self._ports.dialog_parent())
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle(strings.text("resolution.title"))
        dialog.setText(strings.text("resolution.question"))
        dialog.setInformativeText(self._preview(strings.text("resolution.detail")))
        keep_local = dialog.addButton(
            strings.text("resolution.keep_local"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        keep_remote = dialog.addButton(
            strings.text("resolution.keep_remote"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        keep_both = dialog.addButton(
            strings.text("resolution.keep_both"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        add_cancel_button(dialog, strings.text("dialog.cancel"))
        dialog.exec()
        return returning(
            {
                keep_local: "replace_remote",
                keep_remote: "keep_remote",
                keep_both: "merge",
            }.get(dialog.clickedButton())
        )

    def confirm_history_resolution(self, strategy: str) -> ControllerOutcome[bool]:
        strings = self._context().strings
        # The confirm button repeats the choice from the first dialog, since
        # every choice replaces or merges account data.
        keys = {
            "replace_remote": (
                "resolution.confirm_local",
                "resolution.confirm_local_detail",
                "resolution.keep_local",
            ),
            "keep_remote": (
                "resolution.confirm_remote",
                "resolution.confirm_remote_detail",
                "resolution.keep_remote",
            ),
            "merge": (
                "resolution.confirm_both",
                "resolution.confirm_both_detail",
                "resolution.keep_both",
            ),
        }
        title, detail, action = (strings.text(key) for key in keys[strategy])
        if strategy == "merge":
            detail = self._merge_detail(detail)
        return returning(
            confirm_destructive_action(
                self._ports.dialog_parent(),
                title=title,
                detail=self._preview(detail),
                action=action,
                cancel=strings.text("dialog.cancel"),
            )
        )

    @staticmethod
    def _observe_open_ended_capability(
        store: Any, response: dict[str, Any]
    ) -> Exception | None:
        supported = getattr(response, "supports_open_ended", None)
        if not isinstance(supported, bool) or not hasattr(
            store, "set_server_supports_open_ended"
        ):
            return None
        try:
            store.set_server_supports_open_ended(supported)
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            return error
        except ValueError as error:
            return error
        return None

    def apply_resolution(self, response: dict[str, Any]) -> ControllerOutcome[None]:
        if self._sign_out_phase is not None:
            return done()
        if not self.history_resolution_active or self.resolution_user is None:
            return done()
        context = self._context()
        try:
            notices = context.store.apply_resolution(
                response,
                self.resolution_user,
                self.resolution_request_id,
                **self._ports.response_timing(response),
            )
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        except (KeyError, TypeError, ValueError) as error:
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        return self._finish_applied_resolution(context, response, notices)

    def _finish_applied_resolution(
        self,
        context: AccountResolutionContext,
        response: dict[str, Any],
        notices: list[str],
    ) -> ControllerOutcome[None]:
        capability_error = self._observe_open_ended_capability(
            context.store, response
        )
        if self._use_account_board:
            self._ports.use_account_board()
            self._use_account_board = False
        self._clear_history_resolution_value()
        add_domain_breadcrumb(
            "bootstrap",
            "bootstrap resolution applied",
            data={"has_notices": bool(notices)},
        )
        self._ports.apply_outcome(
            done(LoadState(), Render(), MaybeAutoStartBreak(sync=False, allow_busy=True))
        )
        context = self._context()
        try:
            has_pending = context.store.has_sendable_sync_operations()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            return self._sendable_fallback_value(
                context, notices, error, capability_error
            )
        except ValueError as error:
            return self._sendable_fallback_value(
                context, notices, error, capability_error
            )
        if not has_pending and self._ports.exchange_completions is not None:
            self._ports.exchange_completions(response)
        effects: list[Any] = [SetAccountState(not has_pending)]
        if capability_error is not None:
            effects.append(EmitFailure(capability_error))
        if has_pending:
            effects.append(Synchronize())
        if notices:
            effects.append(NoteRefusedChanges(tuple(notices)))
        return done(*effects)

    def _sendable_fallback_value(
        self,
        context: AccountResolutionContext,
        notices: list[str],
        error: Exception,
        capability_error: Exception | None = None,
    ) -> ControllerOutcome[None]:
        effects: list[Any] = [SetAccountState(False), EmitFailure(error)]
        if capability_error is not None:
            effects.append(EmitFailure(capability_error))
        if notices:
            effects.append(NoteRefusedChanges(tuple(notices)))
        return done(*effects)

    def bootstrap_v2_required(self) -> ControllerOutcome[None]:
        if (
            self._sign_out_phase is not None
            or not self.history_resolution_active
            or self.resolution_user is None
            or self.account_switch_user is not None
        ):
            return done()
        context = self._context()
        try:
            context.store.begin_event_log_adoption(
                0,
                user=self.resolution_user,
                require_clean_local=True,
            )
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        except ValueError as error:
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        self._clear_history_resolution_value()
        return done(LoadState(), Render(), SetAccountState(False), Synchronize())

    def bootstrap_conflict(self, details: dict[str, Any]) -> ControllerOutcome[None]:
        if not self.history_resolution_active or self.resolution_user is None:
            return done()
        context = self._context()
        user_id = self.resolution_user.get("id")
        request_id = self.resolution_request_id
        if not isinstance(user_id, str) or not isinstance(request_id, str):
            self.resolution_retry_paused = True
            return done(EmitNotice(context.strings.text("resolution.discard_failed")))
        try:
            discarded = context.store.discard_pending_resolution(user_id, request_id)
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D61: infra failure reports to Sentry (D53 split), still
            # pause+notice so the Qt slot never raises and retry stays held.
            capture_exception(error)
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        except (KeyError, TypeError, ValueError) as error:
            # validation stays silent
            self.resolution_retry_paused = True
            return done(EmitFailure(error))
        if not discarded:
            self.resolution_retry_paused = True
            return done(EmitNotice(context.strings.text("resolution.discard_failed")))
        self.resolution_phase = "preview"
        self.resolution_preview = None
        self.resolution_request_id = None
        self.resolution_retry_paused = False
        add_domain_breadcrumb(
            "bootstrap", "bootstrap conflict detected", level="warning"
        )
        # ``details`` holds the server's own text; the status bar shows ours.
        self._ports.apply_outcome(
            done(
                ShowStatus(
                    context.strings.text("resolution.changed")
                    + context.strings.text("resolution.refreshing"),
                    10_000,
                )
            )
        )
        self._ports.continue_history_resolution()
        return done()

    def signed_in(self, user: dict[str, Any]) -> ControllerOutcome[None]:
        if self.deletion_pending or self._sign_out_phase is not None:
            return done()
        context = self._context()
        try:
            pending = context.store.pending_resolution()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            return self.handle_resolution_corruption(user, error)
        except ValueError as error:
            # validation stays silent
            return self.handle_resolution_corruption(user, error)
        owner = pending["owner"] if pending is not None else context.user
        owner_id = owner.get("id") if isinstance(owner, dict) else None
        if owner_id and owner_id != user.get("id"):
            return self.quarantine_account_switch(user, owner, pending is not None)
        self.account_switch_user = None
        if context.user is not None:
            return self.accept_existing_account(user)
        phase = "resolve" if pending is not None else "preview"
        self._begin_history_resolution_value(user, phase, paused=False)
        self._ports.apply_outcome(done(Render(), SetAccountState(False)))
        return self.continue_history_resolution()

    def begin_history_resolution(
        self, user: dict[str, Any], phase: str | None, *, paused: bool
    ) -> ControllerOutcome[None]:
        self._begin_history_resolution_value(user, phase, paused=paused)
        return done()

    def _begin_history_resolution_value(
        self, user: dict[str, Any] | None, phase: str | None, *, paused: bool
    ) -> None:
        self.history_resolution_active = True
        self.resolution_user = user
        self.resolution_phase = phase
        self.resolution_preview = None
        self.resolution_request_id = None
        self.resolution_retry_paused = paused

    def clear_history_resolution(self) -> ControllerOutcome[None]:
        self._clear_history_resolution_value()
        return done()

    def _clear_history_resolution_value(self) -> None:
        self.history_resolution_active = False
        self.resolution_user = None
        self.resolution_phase = None
        self.resolution_preview = None
        self.resolution_request_id = None
        self.resolution_retry_paused = False

    def _enter_corrupted_resolution_value(
        self, user: dict[str, Any] | None, message: str
    ) -> None:
        self.resolution_corruption = message
        self.history_resolution_active = True
        self.resolution_user = user
        self.resolution_phase = None
        self.resolution_preview = None
        self.resolution_request_id = None
        self.resolution_retry_paused = True

    def handle_resolution_corruption(
        self, user: dict[str, Any], error: Exception
    ) -> ControllerOutcome[None]:
        context = self._context()
        self.resolution_corruption = str(error)
        self._begin_history_resolution_value(context.user or user, None, paused=True)
        self._ports.clear_sync_request()
        return done(Render(), SetAccountState(False), EmitFailure(error))

    def quarantine_account_switch(
        self,
        user: dict[str, Any],
        owner: dict[str, Any],
        has_pending_resolution: bool,
    ) -> ControllerOutcome[None]:
        self.account_switch_user = user
        phase = "resolve" if has_pending_resolution else None
        self._begin_history_resolution_value(owner, phase, paused=True)
        add_domain_breadcrumb(
            "workspace",
            "account switch quarantined",
            data={"has_pending_resolution": has_pending_resolution},
            level="warning",
        )
        self._ports.clear_sync_request()
        return done(Render(), SetAccountState(False))

    def accept_existing_account(self, user: dict[str, Any]) -> ControllerOutcome[None]:
        self._context().store.set_user(user)
        self._clear_history_resolution_value()
        return done(LoadState(), Render(), SetAccountState(False), Synchronize())

    def prepare_sign_out(self) -> bool:
        context = self._context()
        if self._sign_out_phase is None:
            self._sign_out_phase = "reset"
        self._begin_history_resolution_value(
            self.resolution_user or context.user, None, paused=True
        )
        self._ports.clear_sync_request()
        self._ports.apply_outcome(done(Render(), SetAccountState(False)))
        if self._sign_out_phase == "credentials":
            return True
        try:
            if self.account_switch_user is None:
                context.store.reset_account_data()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            self._ports.apply_outcome(done(EmitFailure(error)))
            return False
        except (ValueError, KeyError, TypeError) as error:
            self._ports.apply_outcome(done(EmitFailure(error)))
            return False
        self._sign_out_phase = "credentials"
        self._ports.apply_outcome(done(LoadState(), Render()))
        return True

    def _request_sign_out(self) -> ControllerOutcome[None]:
        try:
            self._context().cloud.logout()
        except SecureStoreError as error:
            # CloudService already classified and published credential failures.
            return done(EmitFailure(error))
        return done()

    def signed_out(self) -> ControllerOutcome[None]:
        context = self._context()
        if self._sign_out_phase != "credentials" and self.account_switch_user is None:
            context.store.reset_account_data()
        self._sign_out_phase = None
        self.account_switch_user = None
        self._clear_history_resolution_value()
        add_domain_breadcrumb("workspace", "account signed out")
        self._ports.clear_sync_request()
        return done(
            LoadState(),
            ActivatePersistedResolution(),
            SetAccountState(False),
            Render(),
        )

    def session_expired(self) -> ControllerOutcome[None]:
        if self.deletion_pending:
            return done(SetAccountState(False), Render())
        if self._sign_out_phase is not None:
            return done(SetAccountState(False), Render())
        self.sign_in_expired = True
        self.account_switch_user = None
        self._clear_history_resolution_value()
        self._ports.clear_sync_request()
        return done(
            LoadState(),
            ActivatePersistedResolution(),
            SetAccountState(False),
            Render(),
            SchedulePendingAutoBreak(),
        )

    def account_presentation(self) -> AccountPresentation:
        context = self._context()
        return build_account_presentation(
            context.strings,
            authenticated=bool(context.cloud.authenticated),
            account_switch_pending=self.account_switch_user is not None,
            history_resolution_active=self.history_resolution_active,
        )

    def set_account_state(self, synced: bool) -> ControllerOutcome[None]:
        context = self._context()
        self.account_synced = synced and context.cloud.authenticated
        self._ports.present_account(self.account_presentation())
        return done()

    def delete_account_action(self) -> ControllerOutcome[None]:
        context = self._context()
        if not context.cloud.authenticated or context.cloud.deleting_account:
            return done()
        confirmation = ask_delete_account_confirmation(
            self._ports.dialog_parent(), context.strings
        )
        if confirmation is None:
            return done()
        # The dialog accepts only the exact word; this keeps the request
        # fail-closed if that ever changes.
        if confirmation != CONFIRMATION_WORD:
            return done(
                ShowStatus(context.strings.text("account.delete_mismatch"), 10_000)
            )
        context.cloud.delete_account(confirmation)
        return done(RenderNetwork())

    def account_deleted(self) -> ControllerOutcome[None]:
        if not self.deletion_pending:
            self._deletion_denied = False
            self._fence_deletion()
        outcome = self.retry_deletion_cleanup()
        return ControllerOutcome(
            None,
            outcome.effects
            + (
                ShowStatus(
                    self._context().strings.text("account.delete_succeeded"), 10_000
                ),
            ),
        )

    def account_deletion_failed(self, error: str) -> ControllerOutcome[None]:
        if self.deletion_pending:
            self._deletion_denied = self._context().cloud.authenticated
            self._ports.apply_outcome(self.retry_deletion_cleanup())
        return done(
            Render(),
            ShowStatus(
                self._context().strings.text("account.delete_failed", error=error),
                15_000,
            ),
        )

    def _deletion_phase(self, phase: str) -> None:
        if self._deletion_diagnostic != phase:
            logging.getLogger(__name__).warning(
                "Account deletion cleanup phase: %s", phase
            )
            self._deletion_diagnostic = phase

    def _fence_deletion(self) -> None:
        self.deletion_pending = True
        self._begin_history_resolution_value(self._context().user, None, paused=True)
        self._ports.clear_sync_request()

    def prepare_deletion(self) -> bool:
        if self.deletion_pending:
            return False
        try:
            self._context().store.set_meta("accountDeletionCleanup", {"version": 1})
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            self._deletion_phase("prepare_failed")
            self._ports.apply_outcome(done(EmitFailure(error)))
            return False
        self._fence_deletion()
        self._deletion_phase("prepared")
        self._ports.apply_outcome(done(LoadState(), Render(), SetAccountState(False)))
        return True

    def _schedule_deletion_retry(self) -> None:
        if self._deletion_retry_scheduled:
            return
        self._deletion_retry_scheduled = True
        QTimer.singleShot(1000, self._retry_deletion_callback)

    def _retry_deletion_callback(self) -> None:
        self._deletion_retry_scheduled = False
        if getattr(self._context().cloud, "_shutting_down", False):
            return
        self._ports.apply_outcome(self.retry_deletion_cleanup())

    def retry_deletion_cleanup(self) -> ControllerOutcome[None]:
        if not self.deletion_pending:
            return done()
        context = self._context()
        if context.cloud.deleting_account:
            return done()
        try:
            if not self._deletion_denied:
                recover = getattr(context.cloud, "recover_deletion_credentials", None)
                if recover is None:
                    self._deletion_denied = bool(context.cloud.authenticated)
                else:
                    self._deletion_denied = recover()
            if self._deletion_denied:
                context.store.set_meta("accountDeletionCleanup", None)
            else:
                context.store.complete_account_deletion()
        except (OSError, sqlite3.Error, SharedCoreError, SecureStoreError, ValueError) as error:
            self._deletion_phase("scrub_pending")
            self._schedule_deletion_retry()
            return done(LoadState(), Render(), EmitFailure(error))
        self.deletion_pending = False
        self._clear_history_resolution_value()
        self._deletion_phase("denied" if self._deletion_denied else "complete")
        self._deletion_denied = False
        return done(LoadState(), Render(), SetAccountState(False))

    def _signout_queue_count(
        self, context: AccountResolutionContext
    ) -> tuple[int | None, ControllerOutcome[None] | None]:
        try:
            state = context.store.load()
            queued = sum(
                len(state[key])
                for key in (
                    "pending",
                    "pendingTasks",
                    "pendingDurations",
                    "pendingAutoStarts",
                    "pendingSelectedTasks",
                )
            )
            # M1: a task delete still waiting for its completion is lost
            # with the workspace too.
            queued += unfinished_task_deletion_count(context.store)
            queued += self._ports.completion_count()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D05: queue-count read guarded; infra reports once, no logout.
            capture_exception(error)
            return None, done(EmitFailure(error))
        except (ValueError, KeyError, TypeError) as error:
            # validation stays silent
            return None, done(EmitFailure(error))
        return queued, None

    def account_action(self) -> ControllerOutcome[None]:
        context = self._context()
        if self.deletion_pending:
            return self.retry_deletion_cleanup()
        if self._sign_out_phase is not None:
            return self._request_sign_out()
        if context.cloud.authenticated:
            if self.account_switch_user is not None:
                action = self._ports.choose_account_switch_action()
                if action == "switch":
                    user = self.account_switch_user
                    context.store.reset_account_data()
                    self.account_switch_user = None
                    self._ports.apply_outcome(done(LoadState()))
                    self._ports.signed_in(user)
                elif action == "sign_out":
                    return self._request_sign_out()
                return done()
            if self.history_resolution_active:
                action = self._ports.choose_resolution_account_action()
                if action == "continue":
                    return self.resume_history_resolution()
                if action == "sign_out":
                    return self._request_sign_out()
                return done()
            queued_changes, failure = self._signout_queue_count(context)
            if failure is not None:
                return failure
            assert queued_changes is not None
            if confirm_destructive_action(
                self._ports.dialog_parent(),
                title=context.strings.text("account.signout_title"),
                detail=_signout_detail(context.strings, queued_changes),
                action=context.strings.text("account.sign_out"),
                cancel=context.strings.text("dialog.cancel"),
            ):
                return self._request_sign_out()
        else:
            context.cloud.login()
        return done()

    def choose_resolution_account_action(
        self,
    ) -> ControllerOutcome[str | None]:
        strings = self._context().strings
        dialog = QMessageBox(self._ports.dialog_parent())
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle(strings.text("account.resolve_title"))
        dialog.setText(strings.text("account.resolve_question"))
        dialog.setInformativeText(strings.text("account.resolve_detail"))
        resume = dialog.addButton(
            strings.text("account.continue_resolution"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        sign_out = dialog.addButton(
            strings.text("account.sign_out"),
            QMessageBox.ButtonRole.DestructiveRole,
        )
        add_cancel_button(dialog, strings.text("dialog.cancel"))
        dialog.exec()
        return returning(
            {resume: "continue", sign_out: "sign_out"}.get(dialog.clickedButton())
        )

    def choose_account_switch_action(self) -> ControllerOutcome[str | None]:
        strings = self._context().strings
        dialog = QMessageBox(self._ports.dialog_parent())
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle(strings.text("account.different_title"))
        dialog.setText(strings.text("account.different_question"))
        dialog.setInformativeText(strings.text("account.different_detail"))
        switch = dialog.addButton(
            strings.text("account.clear_switch"),
            QMessageBox.ButtonRole.DestructiveRole,
        )
        sign_out = dialog.addButton(
            strings.text("account.sign_out"), QMessageBox.ButtonRole.RejectRole
        )
        add_cancel_button(dialog, strings.text("dialog.cancel"))
        dialog.exec()
        return returning(
            {switch: "switch", sign_out: "sign_out"}.get(dialog.clickedButton())
        )


def _signout_detail(strings: Any, queued_changes: int) -> str:
    """Sign-out warning text; it mentions the queue only when changes exist."""
    if not queued_changes:
        return strings.text("account.signout_detail_no_queue")
    return strings.text(
        "account.signout_detail",
        queue=strings.plural("queue.changes", queued_changes),
    )
