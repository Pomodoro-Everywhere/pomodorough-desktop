from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication

from pomodorough.controller_outcomes import (
    EmitFailure,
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

    def sync_v2(self, payload: dict[str, Any], held_segments: Any = None) -> None:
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


def test_active_v2_routes_all_store_mutations_to_event_log_and_blocks_in_progress(
    tmp_path: Path,
) -> None:
    _qt_app()
    store = Store(tmp_path / "mutations.sqlite3")
    try:
        # Begin cutover (active == False) -> all local mutations fail closed.
        store.begin_event_log_adoption(0)
        task_a = task_from_title("Draft v2")
        with pytest.raises(ValueError, match="cutover incomplete"):
            store.queue_task_operation("upsert", task_a)
        with pytest.raises(ValueError, match="cutover incomplete"):
            store.queue_duration_operation("focus", 30 * 60_000)
        with pytest.raises(ValueError, match="cutover incomplete"):
            store.set_auto_start_breaks(True)
        with pytest.raises(ValueError, match="cutover incomplete"):
            store.set_selected_task_id(None)
        with pytest.raises(ValueError, match="cutover incomplete"):
            store.queue_command("start", None, "focus", {"focus": 1_500_000, "short_break": 300_000, "long_break": 900_000})

        # Complete cutover -> Sync v2 is now active.
        req = store.v2_sync_payload()
        store.apply_v2_sync(
            {
                "logEpoch": 1,
                "baseSeq": 0,
                "headSeq": 0,
                "serverTimeMs": 1_750_000_000_000,
                "hasMore": False,
                "reset": False,
                "acks": [],
                "events": [],
            },
            req,
        )
        assert store.is_event_log_active() is True

        # Issue normal Store mutations across tasks, prefs, timer, and day plan.
        task_b = task_from_title("Ship v2")
        store.queue_task_operation("upsert", task_a, now_ms=1_750_000_001_000)
        store.queue_task_rename(task_a, task_b, now_ms=1_750_000_002_000)
        store.queue_duration_operation("focus", 30 * 60_000, now_ms=1_750_000_003_000)
        store.set_auto_start_breaks(True, now_ms=1_750_000_004_000)
        store.set_selected_task_id(task_b["id"], now_ms=1_750_000_005_000)
        durations = store.load()["settings"]["durationsMs"]
        store.queue_command("start", None, "focus", durations, task_b["id"], now_ms=1_750_000_006_000)
        running = store.load()["snapshot"]["canonicalTimer"]
        assert running is not None and running["status"] == "running"
        store.queue_command("pause", running, "focus", durations, task_b["id"], now_ms=1_750_000_010_000)
        paused = store.load()["snapshot"]["canonicalTimer"]
        assert paused is not None and paused["status"] == "paused"
        store.queue_command("resume", paused, "focus", durations, task_b["id"], now_ms=1_750_000_015_000)
        resumed = store.load()["snapshot"]["canonicalTimer"]
        store.queue_command("finish", resumed, "focus", durations, task_b["id"], now_ms=1_750_000_020_000)
        completed = store.load()["snapshot"]["canonicalTimer"]
        assert completed is not None and completed["status"] == "completed"
        store.queue_command("clear", completed, "focus", durations, task_b["id"], now_ms=1_750_000_021_000)
        assert store.load()["snapshot"]["canonicalTimer"] is None
        store.apply_day_plan_action(
            {"type": "plan", "taskId": task_b["id"], "position": "last", "anchorTaskId": None},
            today="2026-12-29",
            now_ms=1_750_000_022_000,
        )

        # Legacy queues must remain completely empty; all mutations live in event_log_pending.
        for table in (
            "pending_commands",
            "pending_task_operations",
            "pending_duration_operations",
            "pending_auto_start_operations",
            "pending_selected_task_operations",
            "pending_task_plan_edits",
        ):
            assert store.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

        assert store.has_sendable_sync_operations() is True
        push_req = store.v2_sync_payload()
        action_types = [ev["action"]["type"] for ev in push_req["push"]]
        for expected in (
            "task.upsert",
            "task.rename",
            "pref.duration",
            "pref.autoStart",
            "pref.selectedTask",
            "timer.start",
            "timer.pause",
            "timer.resume",
            "timer.finish",
            "timer.clear",
            "task.plan",
        ):
            assert expected in action_types, f"missing {expected} in {action_types}"

        # A pull response from the server before our push is acked must preserve all pending edits!
        store.apply_v2_sync(
            {
                "logEpoch": 1,
                "baseSeq": 0,
                "headSeq": len(push_req["push"]),
                "serverTimeMs": 1_750_000_030_000,
                "hasMore": False,
                "reset": False,
                "acks": [
                    {"id": ev["id"], "status": "accepted", "seq": idx + 1}
                    for idx, ev in enumerate(push_req["push"])
                ],
                "events": [
                    {**ev, "seq": idx + 1} for idx, ev in enumerate(push_req["push"])
                ],
            },
            push_req,
        )
        assert store.has_sendable_sync_operations() is False
        final_state = store.load()
        assert [task["title"] for task in final_state["snapshot"]["tasks"]] == ["Ship v2"]
        assert final_state["snapshot"]["autoStartBreaks"] is True
        assert final_state["settings"]["durationsMs"]["focus"] == 30 * 60_000
        assert len(final_state["snapshot"]["history"]) == 1
        assert len(store.stored_task_plans()) == 1
    finally:
        store.close()


def test_active_v2_gui_finish_triggers_delayed_auto_start_break(tmp_path: Path) -> None:
    _qt_app()
    store = Store(tmp_path / "auto_break.sqlite3")
    try:
        store.begin_event_log_adoption(0)
        req = store.v2_sync_payload()
        store.apply_v2_sync(
            {
                "logEpoch": 1,
                "baseSeq": 0,
                "headSeq": 0,
                "serverTimeMs": 1_750_000_000_000,
                "hasMore": False,
                "reset": False,
                "acks": [],
                "events": [],
            },
            req,
        )
        store.set_auto_start_breaks(True, now_ms=1_750_000_001_000)
        durations = store.load()["settings"]["durationsMs"]
        store.queue_command("start", None, "focus", durations, None, now_ms=1_750_000_002_000)
        running = store.load()["snapshot"]["canonicalTimer"]
        assert running is not None and running["status"] == "running"

        # GUI finish path leaves auto-break trigger in pending_auto_breaks.
        store.queue_command("finish", running, "focus", durations, None, now_ms=1_750_000_010_000)
        assert store.has_pending_auto_break() is True

        # Delayed maybe_auto_start_break runs process_auto_break and records timer.start in v2.
        started = store.process_auto_break(require_canonical=False, now_ms=1_750_000_012_000)
        assert len(started) == 1
        assert store.has_pending_auto_break() is False
        current = store.load()["snapshot"]["canonicalTimer"]
        assert current is not None
        assert current["phase"] == "short_break"
        assert current["status"] == "running"
        assert store.connection.execute("SELECT COUNT(*) FROM pending_commands").fetchone()[0] == 0
        actions = [ev["action"] for ev in store.v2_sync_payload()["push"]]
        assert actions[-2]["type"] == "timer.finish"
        assert actions[-1]["type"] == "timer.start"
        assert actions[-1]["phase"] == "short_break"
    finally:
        store.close()


def test_active_v2_stale_auto_break_trigger_does_not_block_later_auto_breaks(
    tmp_path: Path,
) -> None:
    _qt_app()
    store = Store(tmp_path / "stale_auto_break.sqlite3")
    try:
        store.begin_event_log_adoption(0)
        req = store.v2_sync_payload()
        store.apply_v2_sync(
            {
                "logEpoch": 1,
                "baseSeq": 0,
                "headSeq": 0,
                "serverTimeMs": 1_750_000_000_000,
                "hasMore": False,
                "reset": False,
                "acks": [],
                "events": [],
            },
            req,
        )
        store.set_auto_start_breaks(True, now_ms=1_750_000_001_000)
        durations = store.load()["settings"]["durationsMs"]

        # Finish focus 1, then immediately skip break by starting focus 2 within 1.2s.
        store.queue_command("start", None, "focus", durations, None, now_ms=1_750_000_002_000)
        focus1 = store.load()["snapshot"]["canonicalTimer"]
        assert focus1 is not None
        store.queue_command("finish", focus1, "focus", durations, None, now_ms=1_750_000_010_000)
        assert store.has_pending_auto_break() is True

        store.queue_command("start", None, "focus", durations, None, now_ms=1_750_000_010_500)
        assert store.has_pending_auto_break() is False
        assert store.process_auto_break(require_canonical=True, now_ms=1_750_000_012_000) == []

        # Finish focus 2 -> delayed auto-break must fire (not blocked by focus 1).
        focus2 = store.load()["snapshot"]["canonicalTimer"]
        assert focus2 is not None and focus2["status"] == "running"
        store.queue_command("finish", focus2, "focus", durations, None, now_ms=1_750_000_020_000)
        assert store.has_pending_auto_break() is True

        # Even if a stale trigger sat ahead in pending_auto_breaks, v2 discards it and advances.
        with store._immediate_transaction():
            store.connection.execute(
                "INSERT INTO pending_auto_breaks("
                "rowid, finish_command_id, timer_id, finish_device_sequence) VALUES (?, ?, ?, ?)",
                (0, "stale-finish-cmd", "stale-timer-id", 0),
            )
        started = store.process_auto_break(require_canonical=True, now_ms=1_750_000_022_000)
        assert len(started) == 1
        assert store.has_pending_auto_break() is False
        current = store.load()["snapshot"]["canonicalTimer"]
        assert current is not None
        assert current["phase"] == "short_break"
        assert current["status"] == "running"
    finally:
        store.close()


def test_backfilled_legacy_plan_edit_id_normalizes_to_uuidv4_for_plan_day(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "legacy-plan.sqlite3")
    try:
        task = task_from_title("Migrated Day Plan")
        store.begin_event_log_adoption(0)
        req = store.v2_sync_payload()
        store.apply_v2_sync(
            {
                "logEpoch": 1,
                "baseSeq": 0,
                "headSeq": 2,
                "serverTimeMs": 1_750_000_010_000,
                "hasMore": False,
                "reset": False,
                "acks": [],
                "events": [
                    {
                        "id": f"legacy:task:{task['id']}",
                        "seq": 1,
                        "deviceId": "legacy-backfill",
                        "originSeq": 1,
                        "atMs": 1_750_000_001_000,
                        "action": {"type": "task.upsert", "taskId": task["id"], "title": task["title"]},
                    },
                    {
                        "id": f"legacy:plan:{task['id']}:orig-edit-1",
                        "seq": 2,
                        "deviceId": "legacy-backfill",
                        "originSeq": 2,
                        "atMs": 1_750_000_002_000,
                        "action": {
                            "type": "task.plan",
                            "taskId": task["id"],
                            "day": "2026-12-29",
                            "rank": 1000,
                            "estimate": 2,
                        },
                    },
                ],
            },
            req,
        )
        # Day-plan operations through Core task.planDay.v1 must accept the normalized editId.
        result = store.apply_day_plan_action(
            {"type": "estimate", "taskId": task["id"], "estimate": 3},
            today="2026-12-29",
            now_ms=1_750_000_020_000,
        )
        assert result.today[0]["taskId"] == task["id"]
        assert result.today[0]["estimate"] == 3
    finally:
        store.close()


def test_bootstrap_preview_409_sync_v2_required_adopts_clean_workspace(
    tmp_path: Path,
) -> None:
    _qt_app()
    store = Store(tmp_path / "bootstrap-v2.sqlite3")
    try:
        user = {"id": "user-v2", "email": "v2@example.com", "name": "V2 User"}
        store.begin_event_log_adoption(0, user=user, require_clean_local=True)
        marker = store.event_log_cutover()
        assert marker == {"ownerId": "user-v2", "revision": 0, "active": False}
        assert store.load()["snapshot"]["user"]["id"] == "user-v2"

        # Dirty local workspace must fail closed during bootstrap adoption.
        dirty = Store(tmp_path / "dirty-bootstrap-v2.sqlite3")
        try:
            dirty.queue_task_operation("upsert", task_from_title("Unsynced Local"))
            with pytest.raises(ValueError, match="Drain pending changes"):
                dirty.begin_event_log_adoption(0, user=user, require_clean_local=True)
        finally:
            dirty.close()
    finally:
        store.close()

    # CloudService.preview_bootstrap emits bootstrap_v2_required on 409 "sync v2 required".
    class _FakeTokenStore:
        revocations = None
        def bind_api(self, _api_base: str) -> None: pass
        def load(self) -> dict[str, Any] | None:
            return {"accessToken": "tok", "refreshToken": "ref", "expiresAt": "2099-01-01T00:00:00Z"}
        def save(self, _response: dict[str, Any]) -> None: pass
        def clear(self) -> None: pass

    service = CloudService(
        "dev-1",
        api_base="https://example.test",
        token_store=_FakeTokenStore(),  # type: ignore[arg-type]
    )
    service._state.authenticated = True
    service._state.access_token = "tok"
    service._start = lambda fn, ok, err: _run_sync_call(fn, ok, err)  # type: ignore[method-assign]
    service._authorized_request = lambda method, path, payload=None: (_ for _ in ()).throw(  # type: ignore[method-assign]
        ApiError("sync v2 required", status=409, document={"error": "sync v2 required"})
    )
    signaled: list[bool] = []
    failures: list[str] = []
    service.bootstrap_v2_required.connect(lambda: signaled.append(True))
    service.failure.connect(failures.append)
    service.preview_bootstrap()
    assert signaled == [True]
    assert failures == []


def _run_sync_call(fn: Any, ok: Any, err: Any) -> None:
    try:
        ok(fn())
    except Exception as exc:
        err(exc)
