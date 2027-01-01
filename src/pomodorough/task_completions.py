"""Durable task-completion outbox alongside the desktop task board."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from PySide6.QtCore import QSettings


def _uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value.lower()
    except ValueError:
        return False


def _edit(task_id: str, done: bool, stamp: int) -> dict[str, Any]:
    return dict(taskId=task_id, done=done, editId=str(uuid4()), updatedAtMs=stamp)


def _validated(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    stamp = row.get("updatedAtMs")
    return (
        _uuid(row.get("taskId"))
        and _uuid(row.get("editId"))
        and type(stamp) is int
        and 0 <= stamp < 2**53
        and type(row.get("done")) is bool
        and (stamp > 0 or row["done"])
    )


@dataclass(frozen=True)
class CompletionBatch:
    incarnation: str
    tasks: frozenset[str]
    changes: dict[str, dict[str, Any]]

    def accepted(self, response: dict[str, Any]) -> dict[str, dict[str, Any]]:
        if not isinstance(response, dict):
            raise ValueError("Invalid completion response.")
        rows = response.get("completions")
        if not isinstance(rows, list) or not all(map(_validated, rows)):
            raise ValueError("Invalid completion response.")
        by_id = {row["taskId"].lower(): dict(row, taskId=row["taskId"].lower()) for row in rows}
        if len(by_id) != len(rows) or not self.changes.keys() <= by_id.keys():
            raise ValueError("Incomplete completion response.")
        for key, sent in self.changes.items():
            winner = by_id[key]
            if (winner["updatedAtMs"], winner["editId"].lower()) < (
                sent["updatedAtMs"], sent["editId"].lower()
            ):
                raise ValueError("Stale completion response.")
            if winner["editId"].lower() == sent["editId"].lower() and (
                winner["done"] != sent["done"] or winner["updatedAtMs"] != sent["updatedAtMs"]
            ):
                raise ValueError("Conflicting completion edit.")
        return by_id


class BoardCompletions:
    def __init__(self, preferences: Any) -> None:
        self.preferences = preferences
        self.blocked = False
        self.local_only = False
        self.records: dict[str, dict[str, Any]] = {}
        self.pending: set[str] = set()
        self.incarnation = ""
        try:
            self._load()
        except (KeyError, TypeError, ValueError, OSError):
            # Preserve the file for recovery. Never overwrite a damaged journal.
            self.blocked = True

    def _load(self) -> None:
        preferences = self.preferences
        raw = preferences.value("taskCompletions")
        if raw is None:
            legacy = preferences.value("completed", [], type=list)
            if not all(isinstance(key, str) and key for key in legacy):
                raise ValueError("Invalid legacy task list.")
            self.records = {key.lower(): _edit(key.lower(), True, 0) for key in legacy}
            self.pending = set(self.records)
            self.incarnation = ""
            if legacy:
                self.save()
            return
        state = json.loads(raw)
        records = state["records"]
        pending = set(state["pending"])
        if not isinstance(records, dict) or not pending.issubset(records):
            raise ValueError("Invalid task completion outbox.")
        if not all(isinstance(row, dict) and type(row.get("done")) is bool
                   and row.get("taskId") == key and type(row.get("updatedAtMs")) is int
                   and _uuid(row.get("editId")) for key, row in records.items()):
            raise ValueError("Invalid task completion.")
        if not isinstance(state["incarnation"], str):
            raise ValueError("Invalid task completion account.")
        self.records = records
        self.pending = pending
        self.incarnation = state["incarnation"]

    @property
    def done(self) -> set[str]:
        return {key for key, row in self.records.items() if row["done"]}

    def save(self) -> None:
        document = dict(
            records=self.records, pending=sorted(self.pending), incarnation=self.incarnation
        )
        self.preferences.setValue("taskCompletions", json.dumps(document))
        self.preferences.setValue("completed", sorted(self.done))
        if isinstance(self.preferences, QSettings):
            self.preferences.sync()
            if self.preferences.status() != QSettings.Status.NoError:
                self.blocked = True
                raise OSError("Task board preferences were not saved.")

    def record_v2_toggle(self, task_id: str, done: bool) -> None:
        if self.blocked:
            raise OSError("Task completion journal is unavailable.")
        key = task_id.lower()
        previous = self.records.get(key, {})
        stamp = max(int(time.time() * 1000), previous.get("updatedAtMs", 0) + 1)
        self.records[key] = _edit(key, done, stamp)
        self.pending.discard(key)
        self.save()

    def install_v2_completions(self, rows: list[dict[str, Any]]) -> None:
        if self.blocked:
            return
        self.records = {
            str(row["taskId"]).lower(): dict(row, taskId=str(row["taskId"]).lower())
            for row in rows
            if isinstance(row, dict) and _validated(row)
        }
        self.pending.clear()
        self.save()

    def toggle(self, task_id: str) -> None:
        if self.blocked:
            raise OSError("Task completion journal is unavailable.")
        key = task_id.lower()
        previous = self.records.get(key, {})
        stamp = max(int(time.time() * 1000), previous.get("updatedAtMs", 0) + 1)
        self.records[key] = _edit(key, not previous.get("done"), stamp)
        pending = key in self.pending
        self.pending.add(key)
        try:
            self.save()
        except OSError:
            if not pending:
                self.pending.discard(key)
            if previous:
                self.records[key] = previous
            else:
                del self.records[key]
            raise

    def prepare(self, snapshot: dict[str, Any]) -> CompletionBatch | None:
        if self.blocked:
            raise OSError("Task completion journal is unavailable.")
        incarnation = snapshot.get("accountIncarnation")
        if not isinstance(incarnation, str) or not re.fullmatch("[0-9a-f]{64}", incarnation):
            return None
        if self.incarnation != incarnation:
            if self.incarnation:
                self.records.clear()
                self.pending.clear()
            self.incarnation = incarnation
            self.save()
        tasks = frozenset(
            task["id"].lower() for task in snapshot.get("tasks", []) if _uuid(task.get("id"))
        )
        keys = sorted(self.pending & tasks)[:256]
        return CompletionBatch(incarnation, tasks, {key: self.records[key] for key in keys})

    def apply(self, batch: CompletionBatch, response: dict[str, Any]) -> bool:
        if self.incarnation != batch.incarnation:
            return False
        accepted = batch.accepted(response)
        for key in batch.tasks:
            # The server resolves the submitted edit. A later local edit
            # made during this request must stay visible and queued.
            if key in self.pending and self.records[key] != batch.changes.get(key):
                continue
            self.pending.discard(key)
            if key in accepted:
                self.records[key] = accepted[key]
            else:
                self.records.pop(key, None)
        self.save()
        return bool(self.pending & batch.tasks)
