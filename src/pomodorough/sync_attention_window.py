from __future__ import annotations

import time
from typing import Any

from PySide6.QtCore import QDateTime, QLocale

from .storage_canonical_acknowledgements import SUPERSEDED_FINISH_NOTICE_KEY
from .sync_attention import SyncAttention, SyncSignals, choose_attention
from .sync_attention_banner import SyncAttentionBanner
from .sync_queue_clock import SyncQueueClock

_LOCAL_REFUSED_CHANGE_KEYS = frozenset({SUPERSEDED_FINISH_NOTICE_KEY})


class SyncAttentionWindowMixin:
    """Window side of quiet sync: one banner, one dot, the Sync screen detail."""

    def _build_sync_attention(self) -> None:
        self._refused_change_reasons: tuple[str, ...] = ()
        self._sync_storage_failed = False
        self._last_synced_ms: int | None = None
        self._sync_queue_clock = SyncQueueClock(
            self.store.path.parent / "sync_attention.ini"
        )
        self.sync_attention_banner = SyncAttentionBanner(self.strings)
        self.sync_attention_banner.action_requested.connect(
            self._sync_attention_action
        )
        self.outer_layout.addWidget(self.sync_attention_banner)

    def _note_account_state(self, synced: bool) -> None:
        if synced:
            self._last_synced_ms = int(time.time() * 1000)
        self._set_account_state(synced)

    def _note_refused_changes(self, reasons: tuple[str, ...]) -> None:
        self._refused_change_reasons = tuple(reasons)
        self._render_sync_attention()

    def _note_storage_failure(self) -> None:
        self._sync_storage_failed = True
        self._render_sync_attention()

    def _has_sync_destination(self) -> bool:
        if self.replication_mode == "centralized":
            return bool(self.cloud.authenticated or self.user is not None)
        return self._sync_route_active()

    def _sync_signals(self) -> SyncSignals:
        account = self._owned_controller("account")
        if self.cloud.authenticated:
            account.sign_in_expired = False
        now_ms = int(time.time() * 1000)
        journal = self.completions
        waiting = getattr(self, "_waiting", 0) if self._has_sync_destination() else 0
        return SyncSignals(
            sign_in_expired=(
                self.replication_mode == "centralized" and account.sign_in_expired
            ),
            choice_needed=(
                self._account_switch_user is not None
                or bool(self._history_resolution_active)
            ),
            change_refused=bool(self._refused_change_reasons),
            storage_failed=journal.blocked or self._sync_storage_failed,
            queued_since_ms=self._sync_queue_clock.observe(waiting, now_ms),
            now_ms=now_ms,
        )

    def _render_sync_attention(self) -> None:
        if not hasattr(self, "sync_attention_banner"):
            return
        attention = choose_attention(self._sync_signals())
        detail = "; ".join(
            self.strings.text(reason) if reason in _LOCAL_REFUSED_CHANGE_KEYS else reason
            for reason in self._refused_change_reasons
        )
        self.sync_attention_banner.present(attention, detail=detail)
        self.settings_button.set_attention(
            attention is not None, self.strings.text("sync.attention_dot")
        )

    def _sync_attention_action(self, attention: SyncAttention) -> None:
        if attention in (SyncAttention.SIGN_IN_EXPIRED, SyncAttention.CHOICE_NEEDED):
            self._account_action()
        elif attention is SyncAttention.CHANGE_REFUSED:
            self._refused_change_reasons = ()
        elif attention is SyncAttention.WAITING_TOO_LONG:
            self._sync()
        else:
            self._sync_storage_failed = False
            self._open_route("sync")
        self._render_sync_attention()

    def _last_synced_text(self, key: str) -> str:
        """Word the last sync time in the user's locale, or '' if unknown."""
        if self._last_synced_ms is None:
            return ""
        moment = QDateTime.fromMSecsSinceEpoch(self._last_synced_ms).time()
        shown = QLocale().toString(moment, QLocale.FormatType.ShortFormat)
        return self.strings.text(key, time=shown)

    def _sync_detail(self, waiting: int, synced: bool) -> str | None:
        """The Sync screen line for the account route; None keeps the default."""
        if waiting:
            parts: list[Any] = [self.strings.plural("sync.waiting", waiting)]
            parts.append(self._last_synced_text("sync.last_synced"))
            return " · ".join(part for part in parts if part)
        if synced:
            return self._last_synced_text("sync.saved_at") or None
        return None
