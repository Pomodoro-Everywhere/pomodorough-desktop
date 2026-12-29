from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication

from pomodorough.controller_outcomes import (
    EmitFailure,
    LoadState,
    Render,
    SetAccountState,
    Synchronize,
)
from pomodorough.core import task_from_title
from pomodorough.network import CloudService
from pomodorough.network_revision import EventLogHeadHint, RevisionEventParser
from pomodorough.network_session import ApiError
from pomodorough.storage import Store
from pomodorough.synchronization_controller import (
    SynchronizationContext,
    SynchronizationController,
    SynchronizationPorts,
)


def _qt_app() -> QCoreApplication:
    return QCoreApplication.instance() or QCoreApplication([])


class _FakeCloud:
    def __init__(self) -> None:
        self.authenticated = True
        self.busy = False
        self.v1_payloads: list[dict[str, Any]] = []
        self.v2_payloads: list[dict[str, Any]] = []
        self.event_log_stream = False

    def sync(self, payload: dict[str, Any]) -> None:
        self.v1_payloads.append(payload)

    def sync_v2(self, payload: dict[str, Any]) -> None:
        self.v2_payloads.append(payload)

    def set_event_log_stream(self, enabled: bool) -> None:
        self.event_log_stream = bool(enabled)


class _DummyStrings:
    def text(self, key: str, **_kwargs: Any) -> str:
        return key


def _make_controller(
    store: Store,
    cloud: _FakeCloud,
    sync_calls: list[str],
    outcomes: list[Any],
) -> SynchronizationController:
    def _context() -> SynchronizationContext:
        snap = store.get_meta("snapshot", {})
        return SynchronizationContext(
            store=store,
            cloud=cloud,
            iroh=None,
            strings=_DummyStrings(),
            closed=False,
            revision=int(snap.get("revision", 0)) if isinstance(snap, dict) else 0,
            replication_mode="centralized",
            iroh_join_pending=False,
            history_resolution_active=False,
        )

    return SynchronizationController(
        SynchronizationPorts(
            context=_context,
            apply_outcome=lambda outcome: outcomes.append(outcome),
            response_timing=lambda _resp: {},
            activate_persisted_resolution=lambda: False,
            continue_history_resolution=lambda: None,
            retry_sync=lambda: None,
            synchronize=lambda: sync_calls.append("sync"),
            iroh_failure=lambda _msg: None,
        )
    )


def test_revision_event_parser_v2_head_hints() -> None:
    parser = RevisionEventParser(event_mode="v2")
    events = parser.feed(
        b'event: head\ndata: {"logEpoch":2,"headSeq":15}\n\n'
        b'event: ping\ndata: {"logEpoch":2,"headSeq":99}\n\n'
        b'event: head\ndata: {"logEpoch":true,"headSeq":3}\n\n'
        b'event: head\ndata: {"logEpoch":1,"headSeq":0}\n\n'
    )
    assert events == [
        EventLogHeadHint(log_epoch=2, head_seq=15),
        EventLogHeadHint(log_epoch=1, head_seq=0),
    ]


def test_store_and_controller_adopt_v2_project_and_filter_stream_hints(
    tmp_path: Path,
) -> None:
    _qt_app()
    db_path = tmp_path / "pomodorough.sqlite3"
    store = Store(db_path)
    try:
        store.set_meta(
            "snapshot",
            {
                "revision": 7,
                "canonicalTimer": None,
                "history": [],
                "tasks": [],
                "knownTasks": [],
                "autoStartBreaks": False,
                "selectedTaskId": None,
                "user": {
                    "id": "user-1",
                    "accountIncarnation": "inc-1",
                    "email": "u@example.com",
                },
            },
        )
        cloud = _FakeCloud()
        sync_calls: list[str] = []
        outcomes: list[Any] = []
        controller = _make_controller(store, cloud, sync_calls, outcomes)

        controller.sync()
        assert len(cloud.v1_payloads) == 1
        assert cloud.v1_payloads[0]["lastRevision"] == 7

        # Server returns 409 {"error":"sync v2 required"} -> adopt v2 cleanly.
        adoption = controller.sync_v2_required()
        assert any(isinstance(eff, Synchronize) for eff in adoption.effects)
        assert store.event_log_cutover() == {
            "ownerId": "inc-1",
            "revision": 7,
            "active": False,
        }

        # Next sync dispatches /api/v2/sync with cutoverRevision=7.
        controller.sync()
        assert len(cloud.v2_payloads) == 1
        v2_req = cloud.v2_payloads[0]
        assert v2_req["cutoverRevision"] == 7
        assert v2_req["afterSeq"] == 0
        assert v2_req["expectedLogEpoch"] == 1

        task_id = task_from_title("Ship Sync v2")["id"]
        v2_response = {
            "logEpoch": 1,
            "baseSeq": 0,
            "headSeq": 1,
            "serverTimeMs": 1_750_000_000_000,
            "hasMore": False,
            "reset": False,
            "acks": [],
            "events": [
                {
                    "seq": 1,
                    "id": "01950000-0000-7000-8000-000000000001",
                    "deviceId": "peer-device-1",
                    "originSeq": 1,
                    "atMs": 1_749_999_999_000,
                    "action": {
                        "type": "task.upsert",
                        "taskId": task_id,
                        "title": "Ship Sync v2",
                    },
                }
            ],
        }
        applied = controller.apply_sync_v2(v2_response)
        assert any(isinstance(eff, SetAccountState) and eff.synced for eff in applied.effects)
        assert cloud.event_log_stream is True
        assert store.is_event_log_active() is True
        assert store.event_log_cursor() == (1, 1)

        loaded = store.load()
        assert [task["title"] for task in loaded["snapshot"]["tasks"]] == ["Ship Sync v2"]

        # Stale SSE head hint does not trigger sync; newer head or epoch does.
        controller.event_log_head_available(EventLogHeadHint(log_epoch=1, head_seq=1))
        assert sync_calls == []
        controller.event_log_head_available(EventLogHeadHint(log_epoch=1, head_seq=2))
        assert sync_calls == ["sync"]
        controller.event_log_head_available(EventLogHeadHint(log_epoch=2, head_seq=0))
        assert sync_calls == ["sync", "sync"]

        # Local v2 action records pending event, validates via Core, and updates Store.
        store.record_event_log_actions(
            [{"type": "pref.autoStart", "enabled": True}],
            now_ms=1_750_000_001_000,
        )
        assert store.has_sendable_sync_operations() is True
        assert store.load()["snapshot"]["autoStartBreaks"] is True

        # A rejected v2 action rolls back atomically without leaving pending events.
        with pytest.raises(ValueError):
            store.record_event_log_actions(
                [{"type": "timer.pause", "timerId": "missing-timer", "observedElapsedMs": 1000}],
                now_ms=1_750_000_002_000,
            )
        assert len(store._event_log_runtime._log_store().pending_events()) == 1

        # Cold reload preserves active v2 state and cursor.
        store.close()
        reloaded = Store(db_path)
        try:
            assert reloaded.is_event_log_active() is True
            assert reloaded.event_log_cursor() == (1, 1)
            assert reloaded.load()["snapshot"]["autoStartBreaks"] is True
            reloaded.reset_account_data()
            assert reloaded.is_event_log_active() is False
            assert reloaded.event_log_cutover() is None
        finally:
            reloaded.close()
    finally:
        try:
            store.close()
        except Exception:
            pass


def test_v2_adoption_fails_closed_when_legacy_queue_non_empty(tmp_path: Path) -> None:
    _qt_app()
    store = Store(tmp_path / "dirty.sqlite3")
    try:
        store.queue_duration_operation("focus", 30 * 60_000)
        cloud = _FakeCloud()
        controller = _make_controller(store, cloud, [], [])
        controller.sync_request = {"lastRevision": 3}
        outcome = controller.sync_v2_required()
        assert any(isinstance(eff, EmitFailure) for eff in outcome.effects)
        assert store.event_log_cutover() is None
        assert store.has_sendable_sync_operations() is True
    finally:
        store.close()


def test_cloud_service_emits_sync_v2_required_on_409(tmp_path: Path) -> None:
    _qt_app()
    calls: list[tuple[str, str]] = []

    def fake_request(method: str, url: str, payload: Any = None, **_kwargs: Any) -> dict[str, Any]:
        calls.append((method, url))
        if url.endswith("/api/v1/sync"):
            raise ApiError("sync v2 required", 409, {"error": "sync v2 required"})
        if url.endswith("/api/v2/sync"):
            return {
                "logEpoch": 1,
                "baseSeq": 0,
                "headSeq": 0,
                "serverTimeMs": 1_750_000_000_000,
                "hasMore": False,
                "reset": False,
                "acks": [],
                "events": [],
            }
        raise AssertionError(f"Unexpected request: {method} {url}")

    class _FakeTokenStore:
        def __init__(self) -> None:
            self.revocations = None

        def bind_api(self, _api_base: str) -> None:
            pass

        def load(self) -> dict[str, Any] | None:
            return {"accessToken": "tok", "refreshToken": "ref", "expiresAt": "2099-01-01T00:00:00Z"}

        def save(self, _response: dict[str, Any]) -> None:
            pass

        def clear(self) -> None:
            pass

    service = CloudService(
        "dev-1",
        api_base="https://example.test",
        token_store=_FakeTokenStore(),  # type: ignore[arg-type]
        request=fake_request,
    )
    service._state.authenticated = True
    service._state.access_token = "tok"
    service._session.ensure_access = lambda *_a, **_kw: "tok"  # type: ignore[method-assign]
    service._accounts.require_authentication_ready = lambda: None  # type: ignore[method-assign]
    service.start_revision_stream = lambda: None  # type: ignore[method-assign]

    required: list[bool] = []
    v2_ready: list[dict[str, Any]] = []
    failures: list[str] = []
    service.sync_v2_required.connect(lambda: required.append(True))
    service.sync_v2_ready.connect(lambda resp: v2_ready.append(resp))
    service.failure.connect(lambda msg: failures.append(msg))

    def run_sync(fn: Any, on_ok: Any, on_err: Any) -> None:
        try:
            on_ok(fn())
        except Exception as err:
            on_err(err)

    service._start = run_sync  # type: ignore[method-assign]

    service.sync({"deviceId": "dev-1", "lastRevision": 0})
    assert required == [True]
    assert failures == []

    service.sync_v2({"deviceId": "dev-1", "afterSeq": 0, "expectedLogEpoch": 1, "limit": 500, "push": []})
    assert len(v2_ready) == 1
    assert service._event_log_stream is True
    assert calls == [
        ("POST", "https://example.test/api/v1/sync"),
        ("POST", "https://example.test/api/v2/sync"),
    ]
