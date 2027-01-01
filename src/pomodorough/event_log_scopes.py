"""One event log per workspace.

The account and every Iroh room have their own log. The ``event_log_*`` tables
hold the log of the open workspace. The others wait in ``event_log_parked``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

_EVENT_LOG_TABLES = (
    "event_log_meta",
    "event_log_synced",
    "event_log_pending",
    "event_log_displaced",
    "event_log_rejected",
    "event_log_restamp",
    "event_log_peers",
    "event_log_segments",
)

_HEALING_DEFAULTS = {
    "eventLogDivergenceHealing": False,
    "eventLogHealingStaging": None,
    "eventLogLastDivergence": None,
}

_ACCOUNT_SCOPE = "account"
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS event_log_parked ("
    "scope TEXT PRIMARY KEY, payload TEXT NOT NULL)"
)


def _existing_tables(connection: sqlite3.Connection) -> list[str]:
    names = {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    return [table for table in _EVENT_LOG_TABLES if table in names]


def _scope(room_id: str | None) -> str:
    return _ACCOUNT_SCOPE if room_id is None else f"room:{room_id}"


class EventLogScopes:
    """Every method runs inside the caller's transaction."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        read_meta: Callable[[str, Any], Any],
        write_meta: Callable[[str, Any], None],
    ) -> None:
        self._connection = connection
        self._read_meta = read_meta
        self._write_meta = write_meta

    def open_locked(self, room_id: str | None) -> None:
        """Parks the open log and opens the log of a room, or the account's."""
        target = _scope(room_id)
        current = self._open_scope()
        if target == current:
            return
        self._connection.execute(_SCHEMA)
        self._connection.execute(
            "INSERT OR REPLACE INTO event_log_parked(scope, payload) VALUES (?, ?)",
            (current, self._dump()),
        )
        row = self._connection.execute(
            "SELECT payload FROM event_log_parked WHERE scope = ?", (target,)
        ).fetchone()
        self._load(json.loads(row[0]) if row else {})
        self._connection.execute("DELETE FROM event_log_parked WHERE scope = ?", (target,))
        self._write_meta("eventLogScope", target)

    def clear_open_locked(self) -> None:
        self._load({})

    def discard_locked(self, room_id: str | None) -> None:
        """Deletes the log of a room, or the account's, open or parked."""
        if _scope(room_id) == self._open_scope():
            self.clear_open_locked()
            return
        self._connection.execute(_SCHEMA)
        self._connection.execute(
            "DELETE FROM event_log_parked WHERE scope = ?", (_scope(room_id),)
        )

    def _open_scope(self) -> str:
        # Before scopes existed, the tables held the account's log in a room too.
        return self._read_meta("eventLogScope", None) or _ACCOUNT_SCOPE

    def _dump(self) -> str:
        tables = {}
        for table in _existing_tables(self._connection):
            cursor = self._connection.execute(f"SELECT * FROM {table}")
            columns = [column[0] for column in cursor.description]
            tables[table] = {"columns": columns, "rows": [list(row) for row in cursor]}
        healing = {key: self._read_meta(key, default) for key, default in _HEALING_DEFAULTS.items()}
        return json.dumps({"tables": tables, "healing": healing}, separators=(",", ":"))

    def _load(self, parked: dict[str, Any]) -> None:
        for table in _existing_tables(self._connection):
            self._connection.execute(f"DELETE FROM {table}")
        for table, content in parked.get("tables", {}).items():
            columns = content["columns"]
            self._connection.executemany(
                f"INSERT INTO {table}({', '.join(columns)}) "
                f"VALUES ({', '.join('?' * len(columns))})",
                content["rows"],
            )
        for key, value in {**_HEALING_DEFAULTS, **parked.get("healing", {})}.items():
            self._write_meta(key, value)
