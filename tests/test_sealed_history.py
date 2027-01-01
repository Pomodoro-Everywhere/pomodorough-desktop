"""The whole history stays visible when the server seals old months into segments."""

from __future__ import annotations

import copy
import io
import json
import sqlite3
import time
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from pomodorough import network
from pomodorough.cloud_request_errors import ApiError
from pomodorough.sealed_history import (
    SEGMENTS_SCHEMA,
    DownloadedSegments,
    HeldSegments,
    SealedHistory,
    SealedRows,
)
from pomodorough.shared_core import SharedCore, SharedCoreError
from pomodorough.storage import Store
from pomodorough.synchronization_controller import SynchronizationController
from test_event_log_runtime import _make_controller, _qt_app

FOCUS_MS = 1_500_000
DAY_MS = 86_400_000
START_MS = 1_736_499_600_000
TIMERS = [f"sealed-timer-{number}" for number in (1, 2, 3, 4)]


class _Account:
    """Sessions in two sealed months and one recent session, before and after sealing."""

    def __init__(self, core: SharedCore) -> None:
        self.task_id = core.dispatch("task.identity.v1", {"title": "Archived work"})["id"]
        self.events: list[dict[str, Any]] = []
        self._append(START_MS, {"type": "task.upsert", "taskId": self.task_id, "title": "Archived work"})
        for timer_id, day in zip(TIMERS, (0, 1, 31, 300), strict=True):
            start_ms = START_MS + day * DAY_MS + 1000
            self._append(start_ms, {
                "type": "timer.start", "timerId": timer_id, "phase": "focus",
                "plannedDurationMs": FOCUS_MS, "taskId": self.task_id,
            })
            self._append(start_ms + FOCUS_MS, {"type": "timer.finish", "timerId": timer_id})
        self.now_ms = self.events[-1]["atMs"] + 1000
        self.head_seq = len(self.events)
        compact = {"events": self.events, "nowMs": self.now_ms, "compactedUpToSeq": self.head_seq}
        sealed = core.dispatch(
            "eventLog.compact.v1", {**compact, "sealHistoryBeforeMs": START_MS + 200 * DAY_MS}
        )
        self.snapshot = sealed["snapshot"]
        self.segments = {item["segmentId"]: item["segment"] for item in sealed["emittedSegments"]}
        self.unsealed = core.dispatch("eventLog.compact.v1", compact)["snapshot"]
        self.history = core.dispatch(
            "eventLog.reduce.v1", {"snapshot": self.unsealed, "events": [], "nowMs": self.now_ms}
        )["history"]

    def _append(self, at_ms: int, action: dict[str, Any]) -> None:
        number = len(self.events) + 1
        self.events.append({
            "id": f"sealed-event-{number}", "deviceId": "peer", "originSeq": number,
            "seq": number, "atMs": at_ms, "action": action,
        })

    def page(self, **changes: Any) -> dict[str, Any]:
        return copy.deepcopy({
            "logEpoch": 1, "baseSeq": self.head_seq, "headSeq": self.head_seq, "hasMore": False,
            "serverTimeMs": self.now_ms, "reset": False, "acks": [], "events": [],
            "snapshot": self.snapshot, **changes,
        })


class _CountingCore:
    def __init__(self) -> None:
        self._core = SharedCore()
        self.calls: list[str] = []

    def dispatch(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(operation)
        return self._core.dispatch(operation, payload)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._core, name)


@pytest.fixture(scope="module")
def account() -> _Account:
    return _Account(SharedCore())


@pytest.fixture
def core() -> _CountingCore:
    return _CountingCore()


@pytest.fixture
def store(tmp_path: Path, core: _CountingCore, account: _Account) -> Iterator[Store]:
    with patch("time.time", return_value=account.now_ms / 1000):
        opened = Store(tmp_path / "state.sqlite3", shared_core=core)  # type: ignore[arg-type]
        try:
            opened.begin_event_log_adoption(0, user={"id": "first"})
            yield opened
        finally:
            opened.close()


def _sync(store: Store, page: dict[str, Any], segments: dict[str, Any] | None = None) -> dict[str, Any]:
    downloaded = DownloadedSegments(segments or {}, time.monotonic_ns() // 1_000_000)
    return store.apply_v2_sync(page, store.v2_sync_payload(), downloaded)


def _shown(store: Store) -> list[dict[str, Any]]:
    return store.get_meta("snapshot", {})["history"]


def _timer_ids(store: Store) -> list[str]:
    return [row["id"] for row in _shown(store)]


def _lose(store: Store, segment_id: str) -> None:
    with store._immediate_transaction():
        store.connection.execute("DELETE FROM event_log_segments WHERE segment_id = ?", (segment_id,))


def _edit_task(store: Store, account: _Account) -> None:
    action = {"type": "task.upsert", "taskId": account.task_id, "title": "Archived work"}
    store._event_log_runtime.record_actions([action])


def _empty_page(account: _Account, **changes: Any) -> dict[str, Any]:
    return account.page(snapshot=None, **changes)


def test_a_sealed_page_shows_the_same_history_as_an_unsealed_one(store: Store, account: _Account) -> None:
    assert len(account.segments) == 2
    assert len(account.snapshot.get("history") or ()) < len(account.history)

    _sync(store, account.page(), account.segments)

    assert _shown(store) == account.history
    log_store = store._event_log_runtime._log_store()
    log_store.reduce(account.now_ms)["history"][0]["status"] = "changed by a caller"
    assert log_store.reduce(account.now_ms)["history"] == account.history
    assert store.v2_held_segments().segment_ids == set(account.segments)


def test_an_edit_reuses_the_projected_months_until_a_task_gets_a_new_name(
    store: Store, core: _CountingCore, account: _Account
) -> None:
    _sync(store, account.page(), account.segments)
    core.calls.clear()

    _edit_task(store, account)

    assert "eventLog.projectSegments.v1" not in core.calls
    assert _timer_ids(store) == TIMERS

    new_id = core.dispatch("task.identity.v1", {"title": "New name"})["id"]
    store._event_log_runtime.record_actions([{
        "type": "task.rename", "taskId": account.task_id, "newTaskId": new_id, "title": "New name",
    }])

    assert "eventLog.projectSegments.v1" in core.calls
    assert {row["taskId"] for row in _shown(store)} == {new_id}


def test_a_rename_compacted_into_the_snapshot_reaches_the_sealed_months(
    store: Store, core: _CountingCore, account: _Account
) -> None:
    _sync(store, account.page(), account.segments)
    new_id = core.dispatch("task.identity.v1", {"title": "New name"})["id"]
    seq = account.head_seq + 1
    action = {"type": "task.rename", "taskId": account.task_id, "newTaskId": new_id, "title": "New name"}
    rename = {"id": "rename", "deviceId": "peer", "originSeq": seq, "seq": seq, "atMs": account.now_ms}
    renamed = core.dispatch("eventLog.compact.v1", {
        "snapshot": account.snapshot, "events": [{**rename, "action": action}],
        "nowMs": account.now_ms, "compactedUpToSeq": seq,
    })["snapshot"]
    assert renamed["historySegments"] == account.snapshot["historySegments"]

    _sync(store, account.page(snapshot=renamed, baseSeq=seq, headSeq=seq))

    assert {row["taskId"] for row in _shown(store)} == {new_id}


def test_a_late_action_on_a_sealed_session_uses_the_stored_months(store: Store, account: _Account) -> None:
    _sync(store, account.page(), account.segments)
    late = {
        "id": "late", "deviceId": "late-peer", "originSeq": 1, "seq": account.head_seq + 1,
        "atMs": START_MS + 2000, "action": {"type": "timer.cancel", "timerId": TIMERS[0], "observedElapsedMs": 1000},
    }
    page = _empty_page(account, headSeq=account.head_seq + 1, events=[late])

    with patch.object(SharedCore, "dispatch", autospec=True, side_effect=SharedCore.dispatch) as dispatch:
        _sync(store, page)

    reduces = [call.args[2] for call in dispatch.call_args_list if call.args[1] == "eventLog.reduce.v1"]
    assert any(len(payload.get("segments") or ()) == 2 for payload in reduces)
    assert sorted(_timer_ids(store)) == TIMERS
    assert [row["elapsedMs"] for row in _shown(store) if row["id"] == TIMERS[0]] == [1000]


class _Reduction:
    """One reduction of an account, with every sealed month that Core got."""

    def __init__(
        self, account: _Account, snapshot: dict[str, Any], events: list[dict[str, Any]], rows: SealedRows | None = None
    ) -> None:
        self._core = SharedCore()
        self.calls: list[tuple[str, list[str]]] = []
        connection = sqlite3.connect(":memory:")
        connection.execute(SEGMENTS_SCHEMA)
        connection.executemany(
            "INSERT INTO event_log_segments(segment_id, body_json) VALUES (?, ?)",
            [(segment_id, json.dumps(body)) for segment_id, body in account.segments.items()],
        )
        reduce_input = {"snapshot": snapshot, "events": events, "nowMs": account.now_ms + 60_000}
        sealed = SealedHistory(connection, self._call, rows or SealedRows())
        self.result = sealed.complete(reduce_input, self._call("eventLog.reduce.v1", reduce_input))
        connection.close()

    def _call(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((operation, [segment["month"] for segment in payload.get("segments") or []]))
        return self._core.dispatch(operation, payload)

    @property
    def history(self) -> list[dict[str, Any]]:
        return self.result["history"]

    def months(self, operation: str) -> list[list[str]]:
        return [months for called, months in self.calls if called == operation]


def _later_event(account: _Account, number: int, action: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"later-{number}", "deviceId": "later-peer", "originSeq": number,
        "seq": account.head_seq + number, "atMs": account.now_ms + number, "action": action,
    }


def test_a_late_action_opens_only_the_months_from_its_session_on(account: _Account) -> None:
    cancel = {"type": "timer.cancel", "timerId": TIMERS[2], "observedElapsedMs": 1000}
    late = [{**_later_event(account, 1, cancel), "atMs": START_MS + 31 * DAY_MS + 2000}]

    sealed = _Reduction(account, account.snapshot, late)

    assert sealed.result["outcomes"]["later-1"]["status"] == "applied"
    assert sealed.history == _Reduction(account, account.unsealed, late).history
    assert sealed.months("eventLog.reduce.v1") == [[], ["2025-02"]]
    assert sealed.months("eventLog.projectSegments.v1") == [["2025-01"]]


def test_a_late_action_waits_while_its_months_do_not_fit_in_one_request(account: _Account) -> None:
    late = [_later_event(account, 1, {"type": "timer.finish", "timerId": TIMERS[0]})]
    request = {"snapshot": account.snapshot, "events": late, "nowMs": account.now_ms}
    complete = {**request, "segments": list(account.segments.values())}
    limit = len(json.dumps(complete, separators=(",", ":"))) - 1

    with (
        patch("pomodorough.shared_core._MAX_INPUT_BYTES", limit),
        patch("pomodorough.sealed_history.MAX_PROJECTED_SEGMENT_CHARS", 1),
    ):
        waiting = _Reduction(account, account.snapshot, late)

    assert waiting.result["outcomes"]["later-1"] == {
        "status": "ignored", "reason": "requires archived history",
    }
    assert waiting.history == account.history
    assert waiting.months("eventLog.reduce.v1") == [[], ["2025-01", "2025-02"]]


def test_months_that_do_not_fit_in_one_projection_are_projected_in_parts(account: _Account) -> None:
    with patch("pomodorough.sealed_history.MAX_PROJECTED_SEGMENT_CHARS", 1):
        sealed = _Reduction(account, account.snapshot, [])

    assert sealed.history == account.history
    assert sealed.months("eventLog.projectSegments.v1") == [["2025-01"], ["2025-02"]]


@pytest.mark.parametrize("compacted", [True, False])
def test_sealed_rows_follow_a_renamed_task_that_is_deleted_and_restored(
    account: _Account, compacted: bool
) -> None:
    core = SharedCore()
    new_id = core.dispatch("task.identity.v1", {"title": "New name"})["id"]
    actions = [
        {"type": "task.rename", "taskId": account.task_id, "newTaskId": new_id, "title": "New name"},
        {"type": "task.delete", "taskId": new_id},
        {"type": "task.upsert", "taskId": account.task_id, "title": "Archived work"},
    ]
    rows = SealedRows()
    snapshots, events = [account.snapshot, account.unsealed], []
    for number, action in enumerate(actions, 1):
        events.append(_later_event(account, number, action))
        if compacted:
            seq = account.head_seq + number
            snapshots = [
                core.dispatch("eventLog.compact.v1", {
                    "snapshot": snapshot, "events": events, "nowMs": account.now_ms, "compactedUpToSeq": seq,
                })["snapshot"]
                for snapshot in snapshots
            ]
            events = []
        sealed = _Reduction(account, snapshots[0], events, rows)
        assert sealed.history == _Reduction(account, snapshots[1], events).history, action["type"]


def _tampered(segments: dict[str, Any]) -> dict[str, Any]:
    changed = copy.deepcopy(segments)
    first = sorted(changed)[0]
    changed[first]["evidence"]["sessions"][TIMERS[0]]["elapsedAtAnchorMs"] = 1
    return changed


@pytest.mark.parametrize(
    ("bodies", "error"),
    [
        (lambda segments: {}, ValueError),
        (lambda segments: dict(list(segments.items())[:1]), ValueError),
        (_tampered, SharedCoreError),
        (lambda segments: dict(zip(segments, reversed(segments.values()), strict=True)), SharedCoreError),
    ],
    ids=["none", "one missing", "tampered", "swapped"],
)
def test_a_page_without_verified_months_changes_nothing(
    store: Store, account: _Account, bodies: Callable[[dict[str, Any]], dict[str, Any]], error: type[Exception]
) -> None:
    with pytest.raises(error):
        _sync(store, account.page(), bodies(account.segments))

    assert store.v2_sync_payload()["afterSeq"] == 0
    assert store.v2_held_segments().segment_ids == set()

    _sync(store, account.page(), account.segments)
    assert _timer_ids(store) == TIMERS


def test_a_lost_month_shows_recent_history_and_comes_back_with_the_next_sync(
    store: Store, account: _Account
) -> None:
    _sync(store, account.page(), account.segments)
    lost = sorted(account.segments)[0]
    _lose(store, lost)

    _edit_task(store, account)
    assert _timer_ids(store) == TIMERS[-1:]

    page = _empty_page(account)
    assert store.v2_held_segments().missing_for(page) == [lost]
    (edit,) = store.v2_sync_payload()["push"]
    seq = account.head_seq + 1
    page |= {"headSeq": seq, "events": [{**edit, "seq": seq}]}
    page["acks"] = [{"id": edit["id"], "status": "accepted", "seq": seq}]
    _sync(store, page, {lost: account.segments[lost]})
    assert _timer_ids(store) == TIMERS


def test_a_reset_log_drops_the_months_of_the_old_one(store: Store, account: _Account) -> None:
    _sync(store, account.page(), account.segments)
    _lose(store, sorted(account.segments)[0])

    page = _empty_page(account, logEpoch=2, baseSeq=0, headSeq=0, reset=True, originHead=0)
    assert store.v2_held_segments().missing_for(page) == []
    _sync(store, page)

    assert store.v2_held_segments().segment_ids == set()
    assert _shown(store) == []


def _diverge(store: Store, account: _Account, snapshot: dict[str, Any]) -> None:
    reduce_input = {"snapshot": snapshot, "events": [], "nowMs": account.now_ms}
    fingerprint = SharedCore().dispatch("eventLog.reduce.v1", {**reduce_input, "includeFingerprint": True})[
        "fingerprint"
    ]
    _sync(store, _empty_page(account, fingerprint=f"{fingerprint.split(':')[0]}:{'0' * 64}"))
    assert store.v2_sync_payload()["afterSeq"] == 0


def _first_healing_page(account: _Account) -> dict[str, Any]:
    seq = account.head_seq + 1
    action = {"type": "task.upsert", "taskId": account.task_id, "title": "Archived work"}
    event = {
        "id": "next", "deviceId": "peer", "originSeq": seq, "seq": seq, "atMs": account.now_ms, "action": action,
    }
    return account.page(hasMore=True, headSeq=seq + 1, events=[event])


def test_healing_keeps_the_months_of_the_confirmed_snapshot(store: Store, account: _Account) -> None:
    _sync(store, account.page(), account.segments)

    _diverge(store, account, account.snapshot)

    assert store.v2_held_segments() == HeldSegments(frozenset(account.segments), {})
    assert store.v2_held_segments().missing_for(_first_healing_page(account)) == []
    assert _timer_ids(store) == TIMERS


def test_healing_keeps_the_months_of_the_staged_snapshot(store: Store, account: _Account) -> None:
    _sync(store, account.page(snapshot=account.unsealed))
    _diverge(store, account, account.unsealed)

    _sync(store, _first_healing_page(account), account.segments)

    held = store.v2_held_segments()
    assert held.segment_ids == set(held.current_refs) == set(account.segments)
    assert _timer_ids(store) == TIMERS


def test_a_room_does_not_see_the_months_of_the_account(store: Store, account: _Account) -> None:
    _sync(store, account.page(), account.segments)
    scopes = store._event_log_runtime._scopes

    with store._immediate_transaction():
        scopes.open_locked("room-1")
    assert store.v2_held_segments() == HeldSegments(frozenset(), {})

    with store._immediate_transaction():
        scopes.open_locked(None)
    assert store.v2_held_segments().segment_ids == set(account.segments)


class _Reply(io.BytesIO):
    headers: dict[str, str] = {}


def _get(path: str, size: int) -> dict[str, Any]:
    body = json.dumps({"text": "x" * size}).encode()
    with patch("urllib.request.urlopen", return_value=_Reply(body)):
        return network._request("GET", f"https://example.test{path}")


def test_only_the_event_log_may_answer_with_more_than_one_mebibyte() -> None:
    size = 2 * 1024 * 1024
    assert len(_get("/api/v2/sync/segments/2025-01%3Aabc", size)["text"]) == size
    assert len(_get("/api/v2/sync", size)["text"]) == size
    with pytest.raises(ApiError):
        _get("/api/v1/sync", size)
    with pytest.raises(ApiError):
        _get("/api/v2/sync", 17 * 1024 * 1024)


class _SavedSession:
    revocations = None

    def bind_api(self, _api_base: str) -> None:
        pass

    def load(self) -> dict[str, Any] | None:
        return {"accessToken": "tok", "refreshToken": "ref", "expiresAt": "2099-01-01T00:00:00Z"}

    def save(self, _response: dict[str, Any]) -> None:
        pass


class _SyncServer:
    """Answers one sync page and the sealed months it names."""

    def __init__(self, account: _Account) -> None:
        self.account = account
        self.broken = False
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, url: str, payload: Any = None, **_kwargs: Any) -> dict[str, Any]:
        path = url.removeprefix("https://example.test")
        self.calls.append((method, path))
        if path == "/api/v2/sync":
            return self.account.page()
        if self.broken:
            raise ApiError("history segment not found", 404)
        return self.account.segments[urllib.parse.unquote(path.removeprefix("/api/v2/sync/segments/"))]

    def cloud(self) -> network.CloudService:
        service = network.CloudService(
            "dev-1", api_base="https://example.test",
            token_store=_SavedSession(), request=self.request,  # type: ignore[arg-type]
        )
        service._state.authenticated = True
        service._state.access_token = "tok"
        service._session.ensure_access = lambda *_a, **_kw: "tok"  # type: ignore[method-assign]
        service._accounts.require_authentication_ready = lambda: None  # type: ignore[method-assign]
        service.start_revision_stream = lambda: None  # type: ignore[method-assign]
        service._start = _run_now  # type: ignore[method-assign]
        return service


def _run_now(operation: Any, on_ok: Any, on_err: Any) -> None:
    try:
        result = operation()
    except Exception as error:
        on_err(error)
    else:
        on_ok(result)


def _controller(store: Store, cloud: network.CloudService, outcomes: list[Any]) -> SynchronizationController:
    controller = _make_controller(store, cloud, [], outcomes)  # type: ignore[arg-type]
    cloud.sync_v2_ready.connect(
        lambda page, segments: outcomes.append(controller.apply_sync_v2(page, segments))
    )
    return controller


def test_a_sync_downloads_only_the_months_this_device_does_not_hold(store: Store, account: _Account) -> None:
    _qt_app()
    server = _SyncServer(account)
    cloud = server.cloud()
    first, second = sorted(account.segments)
    bodies = [("GET", f"/api/v2/sync/segments/{name.replace(':', '%3A')}") for name in (first, second)]
    controller = _controller(store, cloud, [])

    controller.sync()
    assert server.calls == [("POST", "/api/v2/sync"), *bodies]
    assert _timer_ids(store) == TIMERS

    server.calls.clear()
    _lose(store, second)
    cloud.sync_v2(store.v2_sync_payload(), store.v2_held_segments())
    assert server.calls == [("POST", "/api/v2/sync"), bodies[1]]


def test_a_slow_month_download_does_not_hold_back_the_trusted_clock(store: Store, account: _Account) -> None:
    _qt_app()
    server = _SyncServer(account)
    answer = server.request
    elapsed_ms = 0

    def slow_request(method: str, url: str, payload: Any = None, **kwargs: Any) -> dict[str, Any]:
        nonlocal elapsed_ms
        elapsed_ms += 60_000 if "/segments/" in url else 0
        return answer(method, url, payload, **kwargs)

    server.request = slow_request  # type: ignore[method-assign]
    controller = _controller(store, server.cloud(), [])
    started_ns = time.monotonic_ns()
    with (
        patch("time.time", side_effect=lambda: (account.now_ms + elapsed_ms) / 1000),
        patch("time.monotonic_ns", side_effect=lambda: started_ns + elapsed_ms * 1_000_000),
    ):
        controller.sync()
        assert elapsed_ms == 120_000
        assert store._trusted_now_ms() == account.now_ms + elapsed_ms


def test_a_failed_month_download_keeps_the_page_for_the_next_sync(store: Store, account: _Account) -> None:
    _qt_app()
    server = _SyncServer(account)
    server.broken = True
    cloud = server.cloud()
    failures: list[str] = []
    cloud.failure.connect(failures.append)
    _controller(store, cloud, []).sync()

    assert len(failures) == 1
    assert store.v2_sync_payload()["afterSeq"] == 0

    server.broken = False
    _controller(store, server.cloud(), []).sync()
    assert _timer_ids(store) == TIMERS
