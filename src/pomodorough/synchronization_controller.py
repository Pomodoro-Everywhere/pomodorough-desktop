from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import QTimer

from .controller_outcomes import (
    ControllerOutcome,
    EmitFailure,
    EmitNotice,
    NoteRefusedChanges,
    LoadState,
    MaybeAutoStartBreak,
    Render,
    SchedulePendingAutoBreak,
    SetAccountState,
    ShowStatus,
    Synchronize,
    done,
)
from .failure_notice import describe_failure
from .sentry_monitoring import capture_exception
from .shared_core import SharedCoreError


@dataclass(frozen=True, slots=True)
class SynchronizationContext:
    store: Any
    cloud: Any
    iroh: Any | None
    strings: Any
    closed: bool
    revision: int
    replication_mode: str
    iroh_join_pending: bool
    history_resolution_active: bool


@dataclass(frozen=True, slots=True)
class SynchronizationPorts:
    context: Callable[[], SynchronizationContext]
    apply_outcome: Callable[[ControllerOutcome[Any]], None]
    response_timing: Callable[[dict[str, Any]], dict[str, int | None]]
    activate_persisted_resolution: Callable[[], bool]
    continue_history_resolution: Callable[[], None]
    retry_sync: Callable[[], None]
    synchronize: Callable[[], None]
    iroh_failure: Callable[[str], None]
    exchange_completions: Callable[[dict[str, Any]], None] | None = None


class SynchronizationController:
    """Owns centralized request/retry state and sync response application."""

    def __init__(self, ports: SynchronizationPorts) -> None:
        self._ports = ports
        self.sync_request: dict[str, Any] | None = None
        self.sync_waiting = False
        self._deferred_remote_revision: int | None = None
        self._deferred_local_sync = False
        self._last_rejected_error: str | None = None

    def _context(self) -> SynchronizationContext:
        return self._ports.context()

    def clear_request(self) -> None:
        self.sync_request = None
        self._deferred_remote_revision = None
        self._deferred_local_sync = False
        self._last_rejected_error = None

    def sync(self) -> ControllerOutcome[None]:
        context = self._context()
        if context.closed or context.iroh_join_pending:
            return done()
        if context.replication_mode == "iroh":
            return self._sync_iroh(context)
        if context.replication_mode != "centralized":
            return done()
        return self._sync_centralized(context)

    def _sync_iroh(self, context: SynchronizationContext) -> ControllerOutcome[None]:
        try:
            changed = context.store.capture_local_iroh_records()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D49: infra failure reports to Sentry, still notice-only.
            capture_exception(error)
            self._ports.iroh_failure(
                describe_failure(context.strings, error).sentence
            )
            return done()
        except ValueError as error:
            self._ports.iroh_failure(
                describe_failure(context.strings, error).sentence
            )
            return done()
        if changed:
            self._ports.apply_outcome(done(LoadState(), Render()))
        if context.iroh is not None:
            context.iroh.sync_now()
        return done()

    def _sync_centralized(
        self, context: SynchronizationContext
    ) -> ControllerOutcome[None]:
        if not context.history_resolution_active:
            try:
                pending = context.store.pending_resolution()
            except (OSError, sqlite3.Error, SharedCoreError) as error:
                # D50: bare read guarded; infra reports, notice-only.
                capture_exception(error)
                self._ports.apply_outcome(done(EmitFailure(error)))
                return done()
            except ValueError as error:
                self._ports.apply_outcome(done(EmitFailure(error)))
                return done()
            if pending is not None:
                self._ports.activate_persisted_resolution()
                self._ports.apply_outcome(done(Render(), SetAccountState(False)))
                context = self._context()
        if not context.cloud.authenticated:
            return done()
        if context.history_resolution_active:
            self._ports.continue_history_resolution()
            return done()
        cutover_fn = getattr(context.store, "event_log_cutover", None)
        if callable(cutover_fn) and isinstance(cutover_fn(), dict):
            return self._sync_event_log(context)
        try:
            payload = context.store.sync_payload()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D50: bare read guarded; infra reports, notice-only.
            capture_exception(error)
            return done(EmitFailure(error))
        except (KeyError, TypeError, ValueError) as error:
            return done(EmitFailure(error))
        has_pending = bool(
            payload["commands"]
            or payload["taskOperations"]
            or payload["durationOperations"]
            or payload["autoStartOperations"]
            or payload["selectedTaskOperations"]
        )
        if has_pending:
            self._ports.apply_outcome(done(SetAccountState(False)))
        if context.cloud.busy:
            if has_pending or self.sync_request is None:
                self._deferred_local_sync = True
                return self.sync_when_available()
            return done()
        self.sync_request = payload
        context.cloud.sync(payload)
        return done()

    def _sync_event_log(
        self, context: SynchronizationContext
    ) -> ControllerOutcome[None]:
        try:
            payload = context.store.v2_sync_payload()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            return done(EmitFailure(error))
        except (KeyError, TypeError, ValueError) as error:
            return done(EmitFailure(error))
        has_pending = bool(payload.get("push")) or "cutoverRevision" in payload
        if has_pending:
            self._ports.apply_outcome(done(SetAccountState(False)))
        if context.cloud.busy:
            if has_pending or self.sync_request is None:
                self._deferred_local_sync = True
                return self.sync_when_available()
            return done()
        self.sync_request = payload
        context.cloud.sync_v2(payload)
        return done()

    def sync_v2_required(self) -> ControllerOutcome[None]:
        request = self.sync_request
        self.sync_request = None
        context = self._context()
        last_revision = (
            int(request["lastRevision"])
            if isinstance(request, dict) and isinstance(request.get("lastRevision"), int)
            else int(context.revision)
        )
        try:
            context.store.begin_event_log_adoption(last_revision)
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            return done(SetAccountState(False), EmitFailure(error))
        except ValueError as error:
            return done(SetAccountState(False), EmitFailure(error))
        return done(SetAccountState(False), Synchronize())

    def apply_sync_v2(self, response: dict[str, Any]) -> ControllerOutcome[None]:
        context = self._context()
        request = self.sync_request
        self.sync_request = None
        if request is None:
            return done(
                SetAccountState(False),
                EmitNotice(context.strings.text("resolution.stale_response")),
            )
        try:
            result = context.store.apply_v2_sync(response, request)
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            self._ports.apply_outcome(
                self.cloud_failure(describe_failure(context.strings, error).sentence)
            )
            return done(EmitFailure(error))
        except (KeyError, TypeError, ValueError) as error:
            self._ports.apply_outcome(
                self.cloud_failure(describe_failure(context.strings, error).sentence)
            )
            return done(EmitFailure(error))
        self._last_rejected_error = None
        if result.get("activated") and hasattr(context.cloud, "set_event_log_stream"):
            context.cloud.set_event_log_stream(True)
        self._report_divergence(context, result)
        self._ports.apply_outcome(
            done(LoadState(), Render(), MaybeAutoStartBreak(sync=False, allow_busy=True))
        )
        effects: list[Any] = [SetAccountState(not result.get("more"))]
        if result.get("more"):
            effects.append(Synchronize())
        rejected = result.get("rejected") or ()
        if rejected:
            reasons = tuple(str(ack.get("reason") or "Event rejected") for ack in rejected)
            effects.append(NoteRefusedChanges(reasons))
        return done(*effects)

    def _report_divergence(self, context: Any, result: dict[str, Any]) -> None:
        mismatch = result.get("divergence")
        reporter = getattr(context.cloud, "report_sync_divergence", None)
        if not isinstance(mismatch, dict) or not callable(reporter):
            return
        reporter({
            "deviceId": str(result.get("deviceId") or ""),
            "logEpoch": int(mismatch.get("logEpoch") or result.get("logEpoch") or 1),
            "headSeq": int(mismatch.get("headSeq") or result.get("lastSeq") or 0),
            "expectedFingerprint": str(mismatch.get("expected") or ""),
            "localFingerprint": str(mismatch.get("actual") or ""),
        })

    def event_log_head_available(self, head: Any) -> ControllerOutcome[None]:
        context = self._context()
        cursor_fn = getattr(context.store, "event_log_cursor", None)
        if not callable(cursor_fn):
            return done()
        log_epoch, last_seq = cursor_fn()
        if head.log_epoch == log_epoch and head.head_seq <= last_seq:
            return done()
        if self.sync_request is not None or context.cloud.busy:
            self._deferred_local_sync = True
            return self.sync_when_available()
        self._ports.synchronize()
        return done()

    def sync_when_available(self) -> ControllerOutcome[None]:
        if self.sync_waiting:
            return done()
        self.sync_waiting = True
        QTimer.singleShot(100, self._ports.retry_sync)
        return done()

    def retry_sync(self) -> ControllerOutcome[None]:
        context = self._context()
        if context.cloud.busy:
            QTimer.singleShot(100, self._ports.retry_sync)
            return done()
        self.sync_waiting = False
        remote_rev = self._deferred_remote_revision
        local_sync = self._deferred_local_sync
        self._deferred_remote_revision = None
        self._deferred_local_sync = False
        if not local_sync and remote_rev is not None and remote_rev <= context.revision:
            return done()
        self._ports.synchronize()
        return done()

    def remote_revision_available(self, revision: int) -> ControllerOutcome[None]:
        context = self._context()
        if revision <= context.revision:
            return done()
        if self.sync_request is not None or context.cloud.busy:
            self._deferred_remote_revision = max(
                revision, self._deferred_remote_revision or 0
            )
            return self.sync_when_available()
        self._ports.synchronize()
        return done()

    def _observe_open_ended_capability(
        self, store: Any, response: dict[str, Any]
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

    def apply_sync(self, response: dict[str, Any]) -> ControllerOutcome[None]:
        context = self._context()
        request = self.sync_request
        self.sync_request = None
        if request is None:
            return done(
                SetAccountState(False),
                EmitNotice(context.strings.text("resolution.stale_response")),
            )
        try:
            notices = context.store.apply_sync(
                response,
                request,
                **self._ports.response_timing(response),
            )
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D49: infra failure reports to Sentry, still failure+notice.
            capture_exception(error)
            self._ports.apply_outcome(
                self.cloud_failure(describe_failure(context.strings, error).sentence)
            )
            return done(EmitFailure(error))
        except (KeyError, TypeError, ValueError) as error:
            self._ports.apply_outcome(
                self.cloud_failure(describe_failure(context.strings, error).sentence)
            )
            return done(EmitFailure(error))
        capability_error = self._observe_open_ended_capability(
            context.store, response
        )
        self._last_rejected_error = None
        self._ports.apply_outcome(
            done(
                LoadState(),
                Render(),
                MaybeAutoStartBreak(sync=False, allow_busy=True),
            )
        )
        context = self._context()
        if (
            self._deferred_remote_revision is not None
            and self._deferred_remote_revision <= context.revision
        ):
            self._deferred_remote_revision = None
        if self._ports.exchange_completions:
            self._ports.exchange_completions(response)
        return self._final_sync_effects(context, notices, capability_error)

    def _final_sync_effects(
        self,
        context: SynchronizationContext,
        notices: list[str],
        capability_error: Exception | None = None,
    ) -> ControllerOutcome[None]:
        try:
            has_pending = context.store.has_sendable_sync_operations()
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D50: bare read guarded; infra reports, fail-closed unsynced.
            capture_exception(error)
            return self._sendable_fallback(
                context, notices, error, capability_error
            )
        except (ValueError, KeyError) as error:
            return self._sendable_fallback(
                context, notices, error, capability_error
            )
        effects: list[Any] = [SetAccountState(not has_pending)]
        if capability_error is not None:
            effects.append(EmitFailure(capability_error))
        if has_pending:
            effects.append(Synchronize())
        if notices:
            effects.append(NoteRefusedChanges(tuple(notices)))
        return done(*effects)

    def _sendable_fallback(
        self,
        context: SynchronizationContext,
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

    def cloud_failure(self, message: str) -> ControllerOutcome[None]:
        # Quiet sync: a failed background sync retries by itself, so it says
        # nothing. Failures of an action the user took (sign-in, sign-out)
        # arrive with no sync request in flight and keep their status line.
        background_sync = self.sync_request is not None
        self.sync_request = None
        context = self._context()
        effects: list[Any] = []
        if context.cloud.authenticated:
            effects.append(SetAccountState(False))
        effects.append(SchedulePendingAutoBreak(require_canonical=False))
        if not background_sync and "Sign in to sync" not in message:
            effects.append(ShowStatus(message, 10_000))
        return done(*effects)

    def sync_rejected(self, message: str) -> ControllerOutcome[None]:
        """Handle HTTP 400 from /api/v1/sync without spamming modal dialogs."""
        request = self.sync_request
        self.sync_request = None
        context = self._context()
        if self._retry_without_open_ended(context.store, request):
            return done(SetAccountState(False), Synchronize())
        effects: list[Any] = []
        if context.cloud.authenticated:
            effects.append(SetAccountState(False))
        effects.append(SchedulePendingAutoBreak(require_canonical=False))
        if message != self._last_rejected_error:
            self._last_rejected_error = message
            effects.append(NoteRefusedChanges((message,)))
        return done(*effects)

    @staticmethod
    def _retry_without_open_ended(
        store: Any, request: dict[str, Any] | None
    ) -> bool:
        if not isinstance(request, dict):
            return False
        commands = request.get("commands")
        if not isinstance(commands, list) or not any(
            isinstance(cmd, dict) and cmd.get("openEnded") is True
            for cmd in commands
        ):
            return False
        getter = getattr(store, "server_supports_open_ended", None)
        setter = getattr(store, "set_server_supports_open_ended", None)
        if not callable(getter) or not callable(setter) or getter() is True:
            return False
        setter(False)
        return True
