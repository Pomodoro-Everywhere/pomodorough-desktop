"""Device preferences and optional task completion sync stay independent of timer sync."""

from __future__ import annotations

import io
import os
from unittest.mock import Mock, patch
from uuid import uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QWidget

from pomodorough.desktop_settings import DesktopSettings
from pomodorough.localization import Strings
from pomodorough.network import _request
from pomodorough.network_session import TimedDocument
from pomodorough.task_completions import BoardCompletions


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def preferences(tmp_path):
    return QSettings(str(tmp_path / "board.ini"), QSettings.Format.IniFormat)


def snapshot(*tasks: str, incarnation: str = "a" * 64):
    return {"accountIncarnation": incarnation, "tasks": [{"id": key} for key in tasks]}


def test_migration_and_reopen_survive_restart_and_late_ack(preferences):
    task = str(uuid4())
    preferences.setValue("completed", [task])
    board = BoardCompletions(preferences)
    first = board.prepare(snapshot(task))
    assert first.changes[task]["updatedAtMs"] == 0
    assert first.changes[task]["done"] is True
    board = BoardCompletions(preferences)
    assert board.done == board.pending == {task}
    board.toggle(task)
    assert board.apply(first, {"completions": list(first.changes.values())})
    board = BoardCompletions(preferences)
    assert board.pending == {task}
    assert not board.done
    second = board.prepare(snapshot(task))
    assert second.changes[task]["editId"] != first.changes[task]["editId"]
    assert second.changes[task]["done"] is False
    assert not board.apply(second, {"completions": list(second.changes.values())})
    assert not BoardCompletions(preferences).pending


def test_read_remote_and_guard_incarnation(preferences):
    task = str(uuid4())
    board = BoardCompletions(preferences)
    batch = board.prepare(snapshot(task))
    assert not batch.changes
    row = dict(taskId=task, editId=str(uuid4()), updatedAtMs=123, done=True)
    board.apply(batch, {"completions": [row]})
    assert board.done == {task}
    board.toggle(task)
    assert board.prepare(snapshot(task, incarnation="")) is None
    assert board.pending == {task}
    new_batch = board.prepare(snapshot(task, incarnation="b" * 64))
    assert not new_batch.changes
    board.apply(batch, {"completions": [row]})
    assert not board.done
    assert not board.pending


def test_batch_limits_include_only_account_tasks(preferences):
    tasks = [str(uuid4()) for _ in range(258)]
    preferences.setValue("completed", tasks)
    board = BoardCompletions(preferences)
    account = snapshot(*tasks[1:])
    batch = board.prepare(account)
    assert len(batch.changes) == 256
    assert tasks[0] not in batch.changes
    assert board.apply(batch, {"completions": list(batch.changes.values())})
    second = board.prepare(account)
    assert len(second.changes) == 1
    assert tasks[0] not in second.changes
    assert tasks[0] in board.pending


def test_damaged_journal_or_invalid_ack_never_drops_edits(preferences):
    task = str(uuid4())
    board = BoardCompletions(preferences)
    board.toggle(task)
    batch = board.prepare(snapshot(task))
    edit = batch.changes[task]
    for rows in ([], [edit, edit], [dict(edit, done=1)], [dict(edit, updatedAtMs=-1)]):
        with pytest.raises(ValueError):
            board.apply(batch, {"completions": rows})
        assert board.pending == board.done == {task}
    preferences.setValue("taskCompletions", "{")
    with pytest.raises(OSError):
        BoardCompletions(preferences).toggle(task)
    assert preferences.value("taskCompletions") == "{"


def test_completion_winners_must_cover_every_edit_before_clearing_the_batch(preferences):
    first, second = str(uuid4()), str(uuid4())
    board = BoardCompletions(preferences)
    board.toggle(first)
    board.toggle(second)
    board.records[second]["editId"] = "aaaaaaaa-0000-4000-8000-000000000000"
    board.save()
    batch = board.prepare(snapshot(first, second))
    edit = batch.changes[second]
    stamp = edit["updatedAtMs"]
    for invalid in (
        dict(edit, editId=str(uuid4()), updatedAtMs=stamp - 1),
        dict(edit, editId="99999999-0000-4000-8000-000000000000", done=False),
        dict(edit, editId=edit["editId"].upper(), done=False),
        dict(edit, updatedAtMs=stamp + 1),
    ):
        with pytest.raises(ValueError):
            board.apply(batch, {"completions": [batch.changes[first], invalid]})
        assert board.pending == board.done == {first, second}
        assert BoardCompletions(preferences).pending == board.pending
    newer = dict(edit, editId=str(uuid4()), updatedAtMs=stamp + 1, done=False)
    assert not board.apply(batch, {"completions": [batch.changes[first], newer]})
    assert board.done == {first}


def test_only_migrated_completed_tasks_can_have_a_zero_timestamp(preferences):
    task = str(uuid4())
    board = BoardCompletions(preferences)
    batch = board.prepare(snapshot(task))
    row = dict(taskId=task, editId=str(uuid4()), updatedAtMs=0, done=False)
    with pytest.raises(ValueError):
        board.apply(batch, {"completions": [row]})
    assert not board.records
    assert not board.apply(batch, {"completions": [dict(row, done=True)]})
    assert board.done == {task}


@pytest.mark.parametrize("supported", [False, True])
def test_completion_capability_is_response_metadata_only(supported):
    body = io.BytesIO(b'{"revision":1}')
    body.headers = {"X-Pomodorough-Task-Completions": "1"} if supported else {}
    with patch("urllib.request.urlopen", return_value=body):
        result = _request("POST", "https://example.test/api/v1/sync", {})
    timed = TimedDocument(result, {})
    assert timed == {"revision": 1}
    assert timed.supports_completions is supported


def test_completion_request_guard_is_not_part_of_the_payload():
    with patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"completions":[]}')) as send:
        _request("POST", "https://example.test/api/v1/task-completions", {"changes": []},
                 access_token="fake", account_incarnation="a" * 64)
    request = send.call_args.args[0]
    assert request.get_header("X-pomodorough-account-incarnation") == "a" * 64
    assert request.data == b'{"changes":[]}'


def test_global_shortcuts_are_opt_in_reversible_and_persisted(app, tmp_path):
    parent = QWidget()
    path = tmp_path / "desktop.ini"
    actions = {"desktop.primary": Mock(), "desktop.show": Mock()}
    backend = Mock()
    with patch("pomodorough.desktop_settings.shortcut_backend", return_value=backend):
        dialog = DesktopSettings(parent, path, Strings("en"), actions)
        backend.assert_not_called()
        assert not dialog.auto_show
        dialog.choices["desktop.primary"].setCurrentIndex(3)
        dialog.choices["desktop.show"].setCurrentIndex(3)
        dialog._save()
        backend.assert_not_called()
        assert dialog.status.text() == dialog.strings.text("desktop.duplicate")
        dialog.automatic.setChecked(True)
        dialog.choices["desktop.primary"].setCurrentIndex(5)
        dialog._save()
        backend.assert_called_once_with({5: actions["desktop.primary"]})
        dialog.release()
        backend.return_value.close.assert_called_once()
        reopened = DesktopSettings(parent, path, Strings("en"), actions)
        assert reopened.auto_show
        assert reopened.choices["desktop.primary"].currentIndex() == 5
        reopened.release()
    parent.close()
