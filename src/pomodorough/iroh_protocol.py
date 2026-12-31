from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import date
from typing import Any

from .core import task_from_title
from .storage import MAX_SAFE_INTEGER, Store

INVITE_PREFIX = "pomodorough1."
MAX_FRAME_BODY = 16 * 1024 * 1024
MAX_OPERATION_BODY = 64 * 1024
MAX_ENDPOINT_TICKET = 16 * 1024
MAX_OPERATION_REFS = 255
MAX_PEERS = 64
LEGACY_EPOCH = "1970-01-01T00:00:00.000Z"
DOMAINS = {
    "genesis",
    "timer",
    "task",
    "duration",
    "autoStart",
    "selectedTask",
    "taskPlan",
}
_ROOM_PREFIX = b"pomodorough-room-v1\0"
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class IrohProtocolError(ValueError):
    pass


class UnsupportedInviteVersionError(IrohProtocolError):
    pass


class ImmutableConflict(IrohProtocolError):
    pass


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def b64url_decode(value: str, *, label: str = "base64url") -> bytes:
    if not isinstance(value, str) or not value or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None:
        raise IrohProtocolError(f"Malformed {label}.")
    remainder = len(value) % 4
    if remainder == 1:
        raise IrohProtocolError(f"Malformed {label}.")
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * ((4 - remainder) % 4))
    except (ValueError, UnicodeEncodeError) as error:
        raise IrohProtocolError(f"Malformed {label}.") from error
    if b64url_encode(decoded) != value:
        raise IrohProtocolError(f"Malformed {label}.")
    return decoded


def room_id_for_secret(secret: bytes) -> str:
    if not isinstance(secret, bytes) or len(secret) != 32:
        raise IrohProtocolError("Room secret must be exactly 32 bytes.")
    return b64url_encode(hashlib.sha256(_ROOM_PREFIX + secret).digest())


def valid_identifier(value: Any) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def valid_room_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return len(b64url_decode(value, label="room ID")) == 32
    except IrohProtocolError:
        # Pure validator over untrusted peer input: False is the contract,
        # so stay silent.
        return False


def _ticket_endpoint_id(ticket: str) -> str:
    try:
        import iroh
    except (ImportError, OSError) as error:
        raise IrohProtocolError(
            "Iroh support is unavailable because optional dependency iroh==1.1.0 is not installed for this platform."
        ) from error
    try:
        return str(iroh.EndpointTicket.from_string(ticket).endpoint_addr().id())
    except Exception as error:
        raise IrohProtocolError("Endpoint ticket is malformed.") from error


def _canonical_string(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int) and not isinstance(value, bool):
        if abs(value) > MAX_SAFE_INTEGER:
            raise IrohProtocolError("Canonical record integer exceeds safe range.")
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, list):
        return "[" + ",".join(_canonical_string(item) for item in value) + "]"
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        keys = sorted(value, key=lambda key: key.encode("utf-16-be", "surrogatepass"))
        return "{" + ",".join(
            _canonical_string(key) + ":" + _canonical_string(value[key]) for key in keys
        ) + "}"
    raise IrohProtocolError("Record contains unsupported canonical JSON values.")


def canonical_json(value: Any) -> bytes:
    try:
        return _canonical_string(value).encode("utf-8")
    except UnicodeEncodeError as error:
        raise IrohProtocolError("Record contains invalid Unicode.") from error


def record_digest(record: dict[str, Any]) -> str:
    validate_record(record)
    return b64url_encode(hashlib.sha256(canonical_json(record)).digest())


def _exact_keys(value: dict[str, Any], required: set[str], optional: set[str] | None = None) -> None:
    optional = optional or set()
    if not required <= set(value) or not set(value) <= required | optional:
        raise IrohProtocolError("Object has missing or unknown fields.")


def _valid_peer_clock(operation: dict[str, Any], *, allow_zero: bool = False) -> None:
    from .core import parse_timestamp_ms

    occurred_at = operation.get("occurredAt")
    occurred_ms = parse_timestamp_ms(occurred_at) if isinstance(occurred_at, str) else None
    wall_ms = operation.get("hlcWallMs")
    counter = operation.get("hlcCounter")
    if (
        occurred_ms is None
        or isinstance(wall_ms, bool)
        or not isinstance(wall_ms, int)
        or isinstance(counter, bool)
        or not isinstance(counter, int)
        or not 0 <= wall_ms <= MAX_SAFE_INTEGER
        or not 0 <= counter <= MAX_SAFE_INTEGER
    ):
        raise IrohProtocolError("Operation occurrence and logical clock are invalid.")
    if (wall_ms, counter) == (0, 0):
        if not allow_zero or occurred_at != LEGACY_EPOCH:
            raise IrohProtocolError("Legacy operation sentinel is invalid.")
        return
    if wall_ms == 0 or abs(wall_ms - occurred_ms) > 300_000:
        raise IrohProtocolError("Operation occurrence and logical clock are invalid.")


def _valid_peer_timer(operation: dict[str, Any]) -> None:
    sequence = operation.get("deviceSequence")
    planned = operation.get("plannedDurationMs")
    observed = operation.get("observedElapsedMs")
    task_id = operation.get("taskId")
    command_type = operation.get("type")
    if (
        isinstance(sequence, bool)
        or not isinstance(sequence, int)
        or not 1 <= sequence <= MAX_SAFE_INTEGER
        or command_type not in {"start", "pause", "resume", "finish", "cancel", "clear", "retarget"}
        or operation.get("phase") not in {"focus", "short_break", "long_break"}
        or isinstance(planned, bool)
        or not isinstance(planned, int)
        or not 60_000 <= planned <= 14_400_000
        or isinstance(observed, bool)
        or not isinstance(observed, int)
        or not -MAX_SAFE_INTEGER <= observed <= MAX_SAFE_INTEGER
        or task_id is not None and (
            not valid_identifier(task_id)
            or command_type not in {"start", "retarget"}
            or operation.get("phase") != "focus"
        )
    ):
        raise IrohProtocolError("Timer operation is invalid.")
    if command_type == "retarget" and (
        "taskId" not in operation
        or operation.get("phase") != "focus"
    ):
        raise IrohProtocolError("Timer operation is invalid.")
    if "openEnded" in operation and (
        operation["openEnded"] is not True
        or command_type != "start"
        or operation.get("phase") != "focus"
    ):
        raise IrohProtocolError("Timer operation is invalid.")
    _valid_peer_clock(operation)


def _validate_genesis_timer(timer: Any) -> None:
    if timer is not None and not Store._valid_canonical_timer(timer):
        raise IrohProtocolError("Genesis canonical timer is invalid.")
    if timer is None:
        return
    _exact_keys(
        timer,
        {
            "id",
            "phase",
            "status",
            "plannedDurationMs",
            "elapsedAtAnchorMs",
            "anchorAt",
        },
        {"taskId", "lastIntent", "startedByDeviceId", "startedAt", "openEnded"},
    )
    if "startedAt" in timer and timer["startedAt"] is None:
        raise IrohProtocolError("Genesis canonical timer is invalid.")
    if "openEnded" in timer and timer["openEnded"] is not True:
        raise IrohProtocolError("Genesis canonical timer is invalid.")
    if not valid_identifier(timer["id"]):
        raise IrohProtocolError("Genesis timer identity is invalid.")
    for key in ("taskId", "startedByDeviceId"):
        if timer.get(key) is not None and not valid_identifier(timer[key]):
            raise IrohProtocolError("Genesis timer identity is invalid.")
    _validate_genesis_intent(timer.get("lastIntent"))


def _validate_genesis_intent(intent: Any) -> None:
    if intent is None:
        return
    if not isinstance(intent, dict):
        raise IrohProtocolError("Genesis timer intent is invalid.")
    _exact_keys(intent, {"type", "commandId", "occurredAt"}, {"deviceId"})
    if "deviceId" in intent:
        raise IrohProtocolError("Genesis timer intent contains a local origin field.")
    if not valid_identifier(intent["commandId"]) or (
        intent.get("deviceId") is not None
        and not valid_identifier(intent["deviceId"])
    ):
        raise IrohProtocolError("Genesis timer intent identity is invalid.")


def _validate_genesis_history(history: Any) -> None:
    if not isinstance(history, list) or any(not Store._valid_history_item(item) for item in history):
        raise IrohProtocolError("Genesis history is invalid.")
    optional = {
        "commandId", "taskId", "completedAt", "endedAt", "elapsedMs", "startedAt", "openEnded",
    }
    for item in history:
        _exact_keys(item, {"id", "timerId", "phase", "status", "plannedDurationMs"}, optional)
        for key in ("id", "timerId", "commandId", "taskId"):
            if item.get(key) is not None and not valid_identifier(item[key]):
                raise IrohProtocolError("Genesis history identity is invalid.")
        if any(key in item and item[key] is None for key in optional):
            raise IrohProtocolError("Genesis history is not canonical.")
        if "openEnded" in item and item["openEnded"] is not True:
            raise IrohProtocolError("Genesis history is not canonical.")
    if len({item["id"] for item in history}) != len(history):
        raise IrohProtocolError("Genesis history contains duplicate IDs.")


def _validate_genesis_tasks(tasks: Any) -> None:
    if not isinstance(tasks, list):
        raise IrohProtocolError("Genesis tasks are invalid.")
    task_ids = []
    for task in tasks:
        if not isinstance(task, dict) or set(task) != {"id", "title"}:
            raise IrohProtocolError("Genesis tasks are invalid.")
        try:
            normalized = task_from_title(task["title"])
        except (KeyError, TypeError, ValueError) as error:
            raise IrohProtocolError("Genesis tasks are invalid.") from error
        if normalized != task:
            raise IrohProtocolError("Genesis task identity is invalid.")
        task_ids.append(task["id"])
    if len(task_ids) != len(set(task_ids)):
        raise IrohProtocolError("Genesis tasks contain duplicate IDs.")


def _validate_genesis_settings(operation: dict[str, Any]) -> None:
    try:
        Store._canonical_durations(operation["durationsMs"])
        wall, counter = Store._logical_clock(
            {"wallMs": operation["hlcWallMs"], "counter": operation["hlcCounter"]},
            allow_legacy_zero=True,
        )
    except ValueError as error:
        raise IrohProtocolError("Genesis durations or logical clock are invalid.") from error
    selected_task_id = operation["selectedTaskId"]
    if selected_task_id is not None and not valid_identifier(selected_task_id):
        raise IrohProtocolError("Genesis selected task is invalid.")
    if wall == 0 and counter != 0 or not isinstance(operation["autoStartBreaks"], bool):
        raise IrohProtocolError("Genesis settings or logical clock are invalid.")


def _validate_genesis(operation: dict[str, Any]) -> None:
    _exact_keys(
        operation,
        {
            "canonicalTimer",
            "history",
            "tasks",
            "durationsMs",
            "autoStartBreaks",
            "selectedTaskId",
            "hlcWallMs",
            "hlcCounter",
        },
    )
    _validate_genesis_timer(operation["canonicalTimer"])
    _validate_genesis_history(operation["history"])
    _validate_genesis_tasks(operation["tasks"])
    _validate_genesis_settings(operation)


def _validate_timer_operation(operation: dict[str, Any]) -> None:
    _exact_keys(
        operation,
        {
            "id",
            "deviceSequence",
            "timerId",
            "type",
            "phase",
            "plannedDurationMs",
            "occurredAt",
            "hlcWallMs",
            "hlcCounter",
            "observedElapsedMs",
        },
        {"taskId", "openEnded"},
    )
    if not valid_identifier(operation.get("timerId")) or (
        operation.get("taskId") is not None
        and not valid_identifier(operation["taskId"])
    ):
        raise IrohProtocolError("Timer operation identity is invalid.")
    _valid_peer_timer(operation)


def _validate_task_operation(operation: dict[str, Any]) -> None:
    _exact_keys(
        operation,
        {"id", "taskId", "type", "occurredAt", "hlcWallMs", "hlcCounter"},
        {"title"},
    )
    if not valid_identifier(operation.get("taskId")):
        raise IrohProtocolError("Task operation identity is invalid.")
    row = {"id": operation["id"]}
    try:
        Store._validate_pending_task_operation(  # type: ignore[arg-type]
            Store.__new__(Store), operation, row
        )
    except (KeyError, TypeError, ValueError) as error:
        raise IrohProtocolError("Task operation is invalid.") from error


def _validate_duration_operation(operation: dict[str, Any]) -> None:
    _exact_keys(
        operation,
        {"id", "phase", "durationMs", "occurredAt", "hlcWallMs", "hlcCounter"},
    )
    row = {"id": operation["id"], "phase": operation.get("phase")}
    try:
        Store._validate_pending_duration_operation(  # type: ignore[arg-type]
            Store.__new__(Store), operation, row
        )
    except (KeyError, TypeError, ValueError) as error:
        raise IrohProtocolError("Duration operation is invalid.") from error


def _validate_auto_start_operation(operation: dict[str, Any]) -> None:
    _exact_keys(
        operation,
        {"id", "enabled", "occurredAt", "hlcWallMs", "hlcCounter"},
    )
    try:
        _valid_peer_clock(operation, allow_zero=True)
    except IrohProtocolError as error:
        raise IrohProtocolError("Auto-start operation is invalid.") from error
    if not isinstance(operation.get("enabled"), bool):
        raise IrohProtocolError("Auto-start operation is invalid.")


def _validate_selected_task_operation(operation: dict[str, Any]) -> None:
    _exact_keys(
        operation,
        {"id", "taskId", "occurredAt", "hlcWallMs", "hlcCounter"},
    )
    if operation.get("taskId") is not None and not valid_identifier(
        operation["taskId"]
    ):
        raise IrohProtocolError("Selected-task operation is invalid.")
    try:
        _valid_peer_clock(operation)
    except IrohProtocolError as error:
        raise IrohProtocolError("Selected-task operation is invalid.") from error


def _valid_iso_day(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or _ISO_DAY.fullmatch(value) is None:
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _validate_task_plan_operation(operation: dict[str, Any]) -> None:
    _exact_keys(
        operation,
        {"id", "taskId", "day", "rank", "estimate", "updatedAtMs"},
    )
    rank = operation["rank"]
    estimate = operation["estimate"]
    updated_at_ms = operation["updatedAtMs"]
    if (
        not valid_identifier(operation.get("taskId"))
        or not _valid_iso_day(operation["day"])
        or rank is not None and (
            isinstance(rank, bool)
            or not isinstance(rank, int)
            or not -MAX_SAFE_INTEGER <= rank <= MAX_SAFE_INTEGER
        )
        or estimate is not None and (
            isinstance(estimate, bool)
            or not isinstance(estimate, int)
            or not 1 <= estimate <= 12
        )
        or isinstance(updated_at_ms, bool)
        or not isinstance(updated_at_ms, int)
        or not 0 <= updated_at_ms <= MAX_SAFE_INTEGER
    ):
        raise IrohProtocolError("Task-plan operation is invalid.")


def validate_record(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise IrohProtocolError("Operation record must be an object.")
    _exact_keys(record, {"domain", "deviceId", "operation"})
    domain = record["domain"]
    device_id = record["deviceId"]
    operation = record["operation"]
    if domain not in DOMAINS or not valid_identifier(device_id) or not isinstance(operation, dict):
        raise IrohProtocolError("Operation record wrapper is invalid.")
    if len(canonical_json(record)) > MAX_OPERATION_BODY:
        raise IrohProtocolError("Operation exceeds 64 KiB.")
    if domain == "genesis":
        _validate_genesis(operation)
        return record
    if not valid_identifier(operation.get("id")):
        raise IrohProtocolError("Operation ID is invalid.")
    validators = {
        "timer": _validate_timer_operation,
        "task": _validate_task_operation,
        "duration": _validate_duration_operation,
        "autoStart": _validate_auto_start_operation,
        "selectedTask": _validate_selected_task_operation,
        "taskPlan": _validate_task_plan_operation,
    }
    validators[domain](operation)
    return record


def record_id(record: dict[str, Any]) -> str:
    return "genesis" if record["domain"] == "genesis" else str(record["operation"]["id"])


def operation_order(record: dict[str, Any]) -> tuple[int, int, bytes, bytes]:
    operation = record["operation"]
    wall_ms = operation.get("hlcWallMs", operation.get("updatedAtMs", 0))
    counter = operation.get("hlcCounter", 0)
    return (
        int(wall_ms),
        int(counter),
        record["deviceId"].encode(),
        record_id(record).encode(),
    )
