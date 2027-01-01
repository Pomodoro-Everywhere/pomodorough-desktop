"""Thread-safe host adapter for the pinned shared-core WebAssembly ABI."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from importlib.resources import files
from threading import Lock
from typing import Any, Final, Protocol, Self

from wasmtime import Config, Engine, Func, Instance, Memory, Module, Store, WasmtimeError

CORE_COMMIT: Final = "6a7531555005fe49645ac6c2908491a460491a13"
CORE_SHA256: Final = "c3aee611965e9c50f8827b01eee8283d632555ad0d81a48bfbf6692493b0caed"
WASM_RESOURCE: Final = "pomodorough_core.wasm"

_MAX_OPERATION_BYTES: Final = 256
_MAX_INPUT_BYTES: Final = 16 * 1024 * 1024
_MAX_OUTPUT_BYTES: Final = 16 * 1024 * 1024
_MAX_MEMORY_BYTES: Final = 256 * 1024 * 1024
_UINT32_MASK: Final = (1 << 32) - 1
_UINT64_MASK: Final = (1 << 64) - 1
_COMPILED_MODULE_LOCK = Lock()
_COMPILED_MODULE: tuple[Engine, Module] | None = None


def _new_wasm_engine() -> Engine:
    """Create a Wasmtime engine with on-disk compilation caching when writable."""
    try:
        config = Config()
        config.cache = True
        return Engine(config)
    except WasmtimeError:
        return Engine()


def _compiled_core_module(wasm: bytes) -> tuple[Engine, Module]:
    """Compile the verified pinned WASM module once per process."""
    global _COMPILED_MODULE
    cached = _COMPILED_MODULE
    if cached is not None:
        return cached
    with _COMPILED_MODULE_LOCK:
        if _COMPILED_MODULE is None:
            engine = _new_wasm_engine()
            _COMPILED_MODULE = (engine, Module(engine, wasm))
        return _COMPILED_MODULE


class SharedCoreError(RuntimeError):
    """Base error for shared-core host failures."""


class SharedCoreLoadError(SharedCoreError):
    """Pinned module could not be verified or instantiated."""


class SharedCoreABIError(SharedCoreError):
    """Pinned module violated its host ABI contract."""


class SharedCoreOperationError(SharedCoreError):
    """Shared core rejected an operation."""

    def __init__(self, operation: str, detail: str) -> None:
        self.operation = operation
        self.detail = detail
        super().__init__(f"shared-core operation {operation} failed: {detail}")


class SharedCoreInputTooLargeError(ValueError):
    """The request is larger than the input limit of the shared core."""


class SharedCoreDispatcher(Protocol):
    def dispatch(self, operation: str, input_value: object) -> object: ...


@dataclass(frozen=True)
class ProjectionWinningOperationIds:
    tasks: dict[str, str]
    durations: dict[str, str]
    auto_start: str | None
    selected_task: str | None


@dataclass(frozen=True)
class ProjectionApplyV2:
    """Validated, typed output from SharedCore ``projection.apply.v2``."""

    canonical_timer: dict[str, Any] | None
    history: list[dict[str, Any]]
    tasks: list[dict[str, Any]]
    durations_ms: dict[str, int]
    auto_start_breaks: bool
    selected_task_id: str | None
    timer_outcomes: dict[str, dict[str, str]]
    winning_operation_ids: ProjectionWinningOperationIds

    def require_applied(self, command_id: str) -> None:
        outcome = self.timer_outcomes.get(command_id)
        if outcome is None or outcome["outcome"] != "applied":
            raise SharedCoreABIError(
                f"projection.apply.v2 rejected timer command {command_id}"
            )


@dataclass(frozen=True)
class ProjectionCheckpointV1:
    """Validated output from SharedCore ``projection.checkpoint.v1``.

    ``checkpoint`` is a projection base that already contains the folded
    items; ``folded`` names them by ID per pending domain.
    """

    checkpoint: dict[str, Any]
    folded: dict[str, list[str]]


@dataclass(frozen=True)
class TimerCompletionPlanV1:
    """Validated policy result from SharedCore ``timer.completionPlan.v1``."""

    expired: bool
    command_eligible: bool
    reserve_generated_break: bool
    selected_phase: str | None
    queue_auto_break: bool
    generated_break_eligible: bool
    generated_break_phase: str | None
    source_already_accepted: bool


def _reject_json_constant(value: str) -> object:
    raise ValueError(f"non-standard JSON constant: {value}")


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        seen: set[str] = set()
        for key, _value in pairs:
            if key in seen:
                raise ValueError(f"duplicate JSON object key: {key}")
            seen.add(key)
    return result


@dataclass
class _DispatchBuffers:
    operation: bytes
    input_value: bytes
    operation_pointer: int = 0
    input_pointer: int = 0
    result_pointer: int = 0
    result_length: int = 0

    def execute(self, core: SharedCore, operation: str) -> object:
        self.operation_pointer = core._allocate(self.operation)
        self.input_pointer = core._allocate(self.input_value)
        packed_result = core._dispatch_export(
            core._store,
            _signed_i32(self.operation_pointer),
            len(self.operation),
            _signed_i32(self.input_pointer),
            len(self.input_value),
        )
        self._capture_result(core, packed_result)
        result_bytes = bytes(
            core._memory.read(
                core._store,
                self.result_pointer,
                self.result_pointer + self.result_length,
            )
        )
        try:
            envelope_json = result_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError as cause:
            raise SharedCoreABIError("dispatch result is not UTF-8") from cause
        return core._parse_envelope(operation, envelope_json)

    def _capture_result(self, core: SharedCore, packed_result: object) -> None:
        if not isinstance(packed_result, int):
            raise SharedCoreABIError("pomodorough_dispatch did not return an i64")
        packed_bits = packed_result & _UINT64_MASK
        self.result_pointer = packed_bits & _UINT32_MASK
        self.result_length = packed_bits >> 32
        if self.result_pointer == 0 and self.result_length != 0:
            raise SharedCoreABIError(
                "dispatch result has a null pointer with nonzero length"
            )
        if self.result_length == 0:
            raise SharedCoreABIError("dispatch returned an empty result buffer")
        if self.result_length > _MAX_OUTPUT_BYTES:
            raise SharedCoreABIError(
                f"dispatch result is too large: {self.result_length} bytes"
            )
        core._require_range(self.result_pointer, self.result_length, "dispatch result")

    def release(self, core: SharedCore) -> list[BaseException]:
        errors: list[BaseException] = []
        for pointer, length in (
            (self.result_pointer, self.result_length),
            (self.input_pointer, len(self.input_value)),
            (self.operation_pointer, len(self.operation)),
        ):
            try:
                core._release(pointer, length)
            except BaseException as error:
                errors.append(error)
        return errors


class SharedCore:
    """Locked adapter around shared core exports and linear memory."""

    _returns_fresh_json: Final = True

    def __init__(self) -> None:
        self._initialize(_read_packaged_wasm())

    @classmethod
    def load(cls, wasm: bytes) -> Self:
        """Verify and instantiate pinned module bytes."""
        core = cls.__new__(cls)
        core._initialize(bytes(wasm))
        return core

    def _initialize(self, wasm: bytes) -> None:
        actual_hash = hashlib.sha256(wasm).hexdigest()
        if actual_hash != CORE_SHA256:
            raise SharedCoreLoadError(
                f"shared-core SHA-256 mismatch: expected {CORE_SHA256}, got {actual_hash}"
            )

        try:
            engine, module = _compiled_core_module(wasm)
            store = Store(engine)
            store.set_limits(memory_size=_MAX_MEMORY_BYTES, memories=1, instances=1)
            instance = Instance(store, module, [])
        except WasmtimeError as cause:
            raise SharedCoreLoadError("failed to instantiate shared core") from cause

        self._store = store
        self._instance = instance
        self._lock = Lock()
        self._unusable_cause: BaseException | None = None
        self._memory = self._require_memory("memory")
        self._allocate_export = self._require_func(
            "pomodorough_alloc", ("i32",), ("i32",)
        )
        self._free_export = self._require_func(
            "pomodorough_free_v2", ("i32", "i32"), ("i32",)
        )
        self._dispatch_export = self._require_func(
            "pomodorough_dispatch",
            ("i32", "i32", "i32", "i32"),
            ("i64",),
        )

    def dispatch(self, operation: str, input_value: object) -> object:
        """Encode input as JSON, call pinned WASM, and return envelope value."""
        try:
            input_json = json.dumps(
                input_value,
                allow_nan=False,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as cause:
            raise ValueError("shared-core input is not valid JSON") from cause
        return self.dispatch_json(operation, input_json)

    def apply_projection_v2(self, input_value: object) -> ProjectionApplyV2:
        """Dispatch and strictly validate synchronized Desktop state."""
        return apply_projection_v2(self, input_value)

    def plan_timer_completion_v1(
        self, input_value: object
    ) -> TimerCompletionPlanV1:
        """Dispatch and strictly validate timer completion policy."""
        return plan_timer_completion_v1(self, input_value)

    def dispatch_json(self, operation: str, input_json: str) -> object:
        """Call pinned WASM with an already serialized JSON value."""
        if not isinstance(operation, str):
            raise TypeError("shared-core operation must be a string")
        if not isinstance(input_json, str):
            raise TypeError("shared-core input JSON must be a string")

        operation_bytes = operation.encode("utf-8")
        input_bytes = input_json.encode("utf-8")
        if not operation_bytes:
            raise ValueError("shared-core operation must not be empty")
        if not input_bytes:
            raise ValueError("shared-core input must not be empty")
        if len(operation_bytes) > _MAX_OPERATION_BYTES:
            raise ValueError("shared-core operation is too large")
        if len(input_bytes) > _MAX_INPUT_BYTES:
            raise SharedCoreInputTooLargeError("shared-core input is too large")

        with self._lock:
            if self._unusable_cause is not None:
                raise SharedCoreABIError(
                    "shared-core instance is unusable after cleanup failure"
                ) from self._unusable_cause
            return self._dispatch_locked(operation, operation_bytes, input_bytes)

    def _dispatch_locked(
        self, operation: str, operation_bytes: bytes, input_bytes: bytes
    ) -> object:
        buffers = _DispatchBuffers(operation_bytes, input_bytes)
        value: object = None
        primary: BaseException | None = None
        try:
            value = buffers.execute(self, operation)
        except BaseException as cause:
            primary = self._dispatch_failure(cause)
        return self._complete_dispatch(value, primary, buffers.release(self))

    @staticmethod
    def _dispatch_failure(cause: BaseException) -> BaseException:
        if isinstance(cause, SharedCoreError):
            return cause
        if isinstance(cause, (IndexError, WasmtimeError)):
            error = SharedCoreABIError("shared-core ABI call failed")
            error.__cause__ = cause
            return error
        return cause

    def _complete_dispatch(
        self,
        value: object,
        primary: BaseException | None,
        cleanup_errors: list[BaseException],
    ) -> object:
        if cleanup_errors:
            self._unusable_cause = cleanup_errors[0]
            if primary is not None:
                for cleanup in cleanup_errors:
                    primary.add_note(f"shared-core cleanup failed: {cleanup!r}")
                raise primary
            error = SharedCoreABIError("shared-core cleanup failed")
            for cleanup in cleanup_errors[1:]:
                error.add_note(f"additional cleanup failure: {cleanup!r}")
            raise error from cleanup_errors[0]
        if primary is not None:
            raise primary
        return value

    def _allocate(self, value: bytes) -> int:
        raw_pointer = self._allocate_export(self._store, len(value))
        if not isinstance(raw_pointer, int):
            raise SharedCoreABIError("pomodorough_alloc did not return an i32")
        pointer = raw_pointer & _UINT32_MASK
        if pointer == 0:
            raise SharedCoreABIError("pomodorough_alloc returned a null pointer")
        try:
            self._require_range(pointer, len(value), "allocated input")
            written = self._memory.write(self._store, value, pointer)
            if written != len(value):
                raise SharedCoreABIError("linear-memory input write was incomplete")
        except BaseException as primary:
            self._unusable_cause = primary
            try:
                self._release(pointer, len(value))
            except BaseException as cleanup:
                self._unusable_cause = cleanup
                primary.add_note(f"shared-core cleanup failed: {cleanup!r}")
            raise
        return pointer

    def _release(self, pointer: int, length: int) -> None:
        if pointer == 0 and length == 0:
            return
        if pointer == 0 or length == 0:
            raise SharedCoreABIError(
                "cannot release buffer with inconsistent pointer and length"
            )
        status = self._free_export(self._store, _signed_i32(pointer), length)
        if status != 1:
            raise SharedCoreABIError(
                f"pomodorough_free_v2 rejected buffer with status {status!r}"
            )

    def _require_range(self, pointer: int, length: int, label: str) -> None:
        memory_bytes = self._memory.data_len(self._store)
        if (
            pointer < 0
            or pointer > _UINT32_MASK
            or length < 0
            or pointer + length > memory_bytes
        ):
            raise SharedCoreABIError(
                f"{label} range is outside linear memory: "
                f"pointer={pointer} length={length}"
            )

    def _require_memory(self, name: str) -> Memory:
        export = self._export(name)
        if not isinstance(export, Memory):
            raise SharedCoreABIError(f"shared-core export {name} is not memory")
        return export

    def _require_func(
        self, name: str, parameters: tuple[str, ...], results: tuple[str, ...]
    ) -> Func:
        export = self._export(name)
        if not isinstance(export, Func):
            raise SharedCoreABIError(f"shared-core export {name} is not a function")
        function_type = export.type(self._store)
        actual_parameters = tuple(map(str, function_type.params))
        actual_results = tuple(map(str, function_type.results))
        if actual_parameters != parameters or actual_results != results:
            raise SharedCoreABIError(
                f"shared-core export {name} has type "
                f"{actual_parameters} -> {actual_results}; "
                f"expected {parameters} -> {results}"
            )
        return export

    def _export(self, name: str) -> object:
        try:
            return self._instance.exports(self._store)[name]
        except KeyError as cause:
            raise SharedCoreABIError(f"missing shared-core export: {name}") from cause

    @staticmethod
    def _parse_envelope(operation: str, envelope_json: str) -> object:
        try:
            envelope = json.loads(
                envelope_json,
                object_pairs_hook=_unique_json_object,
                parse_constant=_reject_json_constant,
            )
        except (json.JSONDecodeError, ValueError) as cause:
            raise SharedCoreABIError(
                "dispatch returned an invalid JSON envelope"
            ) from cause
        if not isinstance(envelope, dict) or not isinstance(envelope.get("ok"), bool):
            raise SharedCoreABIError("dispatch envelope has no boolean ok field")
        if envelope["ok"]:
            if set(envelope) != {"ok", "value"}:
                raise SharedCoreABIError("successful dispatch envelope is malformed")
            return envelope["value"]
        if set(envelope) != {"ok", "error"}:
            raise SharedCoreABIError("failed dispatch envelope is malformed")
        detail = envelope["error"]
        if not isinstance(detail, str) or not detail:
            raise SharedCoreABIError("failed dispatch envelope has no error")
        raise SharedCoreOperationError(operation, detail)


_PROJECTION_KEYS: Final = {
    "canonicalTimer",
    "history",
    "tasks",
    "durationsMs",
    "autoStartBreaks",
    "selectedTaskId",
    "timerOutcomes",
    "winningOperationIds",
}
_PHASES: Final = {"focus", "short_break", "long_break"}
_TIMER_STATUSES: Final = {
    "running",
    "paused",
    "completed",
    "cancelled",
    "superseded",
}
_TERMINAL_STATUSES: Final = {"completed", "cancelled", "superseded"}
_OUTCOMES: Final = {"applied", "ignored", "rejected"}
_MIN_DURATION_MS: Final = 60_000
_MAX_DURATION_MS: Final = 14_400_000


def apply_projection_v2(
    dispatcher: SharedCoreDispatcher, input_value: object
) -> ProjectionApplyV2:
    """Use one strict adapter for production and injected SharedCore dispatchers."""
    value = dispatcher.dispatch("projection.apply.v2", input_value)
    copy_output = not getattr(dispatcher, "_returns_fresh_json", False)
    return _validated_projection(value, input_value, copy_output=copy_output)


_PENDING_DOMAINS: Final = (
    "commands",
    "taskOperations",
    "durationOperations",
    "autoStartOperations",
    "selectedTaskOperations",
)
_PROJECTION_BASE_KEYS: Final = {
    "canonicalTimer",
    "history",
    "tasks",
    "durationsMs",
    "autoStartBreaks",
    "selectedTaskId",
}


def checkpoint_projection_v1(
    dispatcher: SharedCoreDispatcher, input_value: object
) -> ProjectionCheckpointV1:
    """Fold the oldest settled pending items into a new projection base."""
    value = dispatcher.dispatch("projection.checkpoint.v1", input_value)
    copy_output = not getattr(dispatcher, "_returns_fresh_json", False)
    try:
        return _validated_checkpoint(value, input_value, copy_output=copy_output)
    except SharedCoreABIError as error:
        raise SharedCoreABIError(
            f"malformed projection.checkpoint.v1 output: {error}"
        ) from error


def _validated_checkpoint(
    value: object, input_value: object, *, copy_output: bool = True
) -> ProjectionCheckpointV1:
    output = _exact_object(value, {"checkpoint", "folded"}, label="output")
    base = validated_projection_base(output["checkpoint"], "checkpoint", source="checkpoint base")
    operations = _input_operations(input_value)
    folded = _exact_object(output["folded"], set(_PENDING_DOMAINS), label="folded")
    return ProjectionCheckpointV1(
        checkpoint=deepcopy(base) if copy_output else base,
        folded={
            domain: _folded_ids(folded[domain], operations[domain], domain)
            for domain in _PENDING_DOMAINS
        },
    )


def validated_projection_base(value: object, label: str, *, source: str) -> dict[str, Any]:
    """``value`` when it has the shape of a projection base.

    Raises :class:`SharedCoreABIError` "malformed ``source``: ..." naming
    ``label`` otherwise. Shape only: Core may still reject a base that passes.
    """
    try:
        return _validated_projection_base(value, label)
    except SharedCoreABIError as error:
        # The shared validators name projection.apply.v2 output. Name the
        # real source in place, so the type, cause and traceback stay.
        detail = str(error).removeprefix(_PROJECTION_ERROR_PREFIX)
        error.args = (f"malformed {source}: {detail}",)
        raise


def _validated_projection_base(value: object, label: str) -> dict[str, Any]:
    base = _exact_object(value, _PROJECTION_BASE_KEYS, label=label)
    _validated_timer(base["canonicalTimer"])
    _validated_history(base["history"])
    tasks = _validated_tasks(base["tasks"])
    _validated_durations(base["durationsMs"])
    if not isinstance(base["autoStartBreaks"], bool):
        raise _projection_error(f"{label}.autoStartBreaks is not boolean")
    selected_task_id = base["selectedTaskId"]
    if selected_task_id is not None:
        _nonempty_string(selected_task_id, f"{label}.selectedTaskId")
        if not any(task["id"] == selected_task_id for task in tasks):
            raise _projection_error(f"{label}.selectedTaskId is unavailable")
    return base


def _folded_ids(
    value: object, operations: list[dict[str, Any]], domain: str
) -> list[str]:
    """Folded IDs must be unique and name only items this call passed."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _projection_error(f"folded.{domain} is not a string list")
    passed = {operation.get("id") for operation in operations}
    if len(set(value)) != len(value) or not passed.issuperset(value):
        raise _projection_error(f"folded.{domain} names items the input did not pass")
    return list(value)


_COMPLETION_PLAN_KEYS: Final = {
    "expired",
    "commandEligible",
    "reserveGeneratedBreak",
    "selectedPhase",
    "queueAutoBreak",
    "generatedBreakEligible",
    "generatedBreakPhase",
    "sourceAlreadyAccepted",
}


def plan_timer_completion_v1(
    dispatcher: SharedCoreDispatcher, input_value: object
) -> TimerCompletionPlanV1:
    value = dispatcher.dispatch("timer.completionPlan.v1", input_value)
    if not isinstance(value, dict) or set(value) != _COMPLETION_PLAN_KEYS:
        raise _completion_plan_error("result has invalid fields")
    bool_keys = _COMPLETION_PLAN_KEYS - {"selectedPhase", "generatedBreakPhase"}
    if any(not isinstance(value[key], bool) for key in bool_keys):
        raise _completion_plan_error("result has non-boolean flags")
    selected = _completion_phase(value["selectedPhase"], "selectedPhase")
    generated = _completion_phase(
        value["generatedBreakPhase"], "generatedBreakPhase"
    )
    _validate_completion_relationships(value, input_value)
    return TimerCompletionPlanV1(
        value["expired"], value["commandEligible"],
        value["reserveGeneratedBreak"], selected, value["queueAutoBreak"],
        value["generatedBreakEligible"], generated,
        value["sourceAlreadyAccepted"],
    )


def _completion_projection_has_source(projection: object, source: object) -> bool:
    if not isinstance(projection, dict) or not isinstance(source, dict):
        return False
    timer = projection.get("canonicalTimer")
    history = projection.get("history")
    if not isinstance(timer, dict) or not isinstance(history, list):
        return False
    timer_id = source.get("timerId")
    command_id = source.get("commandId")
    return (
        isinstance(timer_id, str)
        and isinstance(command_id, str)
        and timer.get("id") == timer_id
        and timer.get("phase") == "focus"
        and timer.get("status") == "completed"
        and any(
            isinstance(item, dict)
            and item.get("timerId") == timer_id
            and item.get("commandId") == command_id
            and item.get("phase") == "focus"
            and item.get("status") == "completed"
            for item in history
        )
    )


def _generated_break_relationships_valid(
    value: dict[str, Any], input_object: dict[str, Any]
) -> bool:
    canonical = input_object.get("canonical")
    optimistic = input_object.get("optimistic")
    source = input_object.get("source")
    canonical_has_source = _completion_projection_has_source(canonical, source)
    source_accepted = (
        input_object.get("sourceFinishPending") is False and canonical_has_source
    )
    selected = canonical if (
        input_object.get("requireCanonical") is True or source_accepted
    ) else optimistic
    return not any(value[key] for key in (
        "expired", "commandEligible", "reserveGeneratedBreak", "queueAutoBreak",
    )) and value["selectedPhase"] is None and (
        value["generatedBreakEligible"]
        == (value["generatedBreakPhase"] is not None)
    ) and value["generatedBreakEligible"] == _completion_projection_has_source(
        selected, source
    ) and value["sourceAlreadyAccepted"] == source_accepted


def _validate_completion_relationships(
    value: dict[str, Any], input_value: object
) -> None:
    input_object = input_value if isinstance(input_value, dict) else None
    kind = input_object.get("kind") if input_object is not None else None
    if kind == "expiry":
        invalid = any(value[key] for key in (
            "commandEligible", "reserveGeneratedBreak", "queueAutoBreak",
            "generatedBreakEligible", "sourceAlreadyAccepted",
        )) or (not value["expired"] and (
            value["selectedPhase"] is not None
            or value["generatedBreakPhase"] is not None
        ))
    elif kind == "commandRequest":
        invalid = any(value[key] for key in (
            "expired", "queueAutoBreak", "generatedBreakEligible",
            "sourceAlreadyAccepted",
        )) or value["selectedPhase"] is not None or value[
            "generatedBreakPhase"
        ] is not None or (value["reserveGeneratedBreak"] and not value[
            "commandEligible"
        ])
    elif kind == "finishApplied":
        invalid = any(value[key] for key in (
            "expired", "commandEligible", "reserveGeneratedBreak",
            "generatedBreakEligible", "sourceAlreadyAccepted",
        )) or value["selectedPhase"] is None or value["generatedBreakPhase"] is not None
    elif kind == "generatedBreak":
        assert input_object is not None
        invalid = not _generated_break_relationships_valid(value, input_object)
    else:
        invalid = True
    if invalid:
        raise _completion_plan_error("result is internally inconsistent")


def _completion_phase(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _completion_plan_error(f"{label} is not a string or null")
    if value not in _PHASES:
        raise _completion_plan_error(f"{label} is invalid")
    return value


def _completion_plan_error(detail: str) -> SharedCoreABIError:
    return SharedCoreABIError(f"malformed timer.completionPlan.v1 output: {detail}")


_PROJECTION_ERROR_PREFIX: Final = "malformed projection.apply.v2 output: "
_TIMER_REQUIRED_KEYS: Final = frozenset(
    {
        "id",
        "phase",
        "status",
        "plannedDurationMs",
        "elapsedAtAnchorMs",
        "anchorAt",
    }
)
_TIMER_ALLOWED_KEYS: Final = _TIMER_REQUIRED_KEYS | frozenset(
    {"taskId", "startedByDeviceId", "lastIntent", "startedAt", "openEnded"}
)
_INTENT_KEYS: Final = frozenset({"type", "commandId", "occurredAt"})
_HISTORY_REQUIRED_KEYS: Final = frozenset(
    {"id", "timerId", "phase", "status", "plannedDurationMs"}
)
_HISTORY_ALLOWED_KEYS: Final = _HISTORY_REQUIRED_KEYS | frozenset(
    {
        "taskId",
        "commandId",
        "completedAt",
        "endedAt",
        "elapsedMs",
        "startedAt",
        "openEnded",
    }
)
_TASK_KEYS: Final = frozenset({"id", "title"})
_OUTCOME_KEYS: Final = frozenset({"outcome", "reason"})
_PENDING_OPERATION_KEYS: Final = frozenset(
    {
        "commands",
        "taskOperations",
        "durationOperations",
        "autoStartOperations",
        "selectedTaskOperations",
    }
)
_WINNERS_KEYS: Final = frozenset({"tasks", "durations", "autoStart", "selectedTask"})


def _projection_error(detail: str) -> SharedCoreABIError:
    return SharedCoreABIError(f"{_PROJECTION_ERROR_PREFIX}{detail}")


def _exact_object(
    value: object,
    required: set[str] | frozenset[str],
    *,
    optional: set[str] | frozenset[str] | None = None,
    label: str,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _projection_error(f"{label} is not an object")
    keys = value.keys()
    if optional is None:
        if keys != required:
            raise _projection_error(f"{label} has invalid fields")
    elif not (required <= keys <= (required | optional)):
        raise _projection_error(f"{label} has invalid fields")
    if not all(isinstance(key, str) for key in keys):
        raise _projection_error(f"{label} has a non-string field")
    return value


def _exact_known_object(
    value: object,
    required: frozenset[str],
    allowed: frozenset[str] | None,
    label: str,
) -> dict[str, Any]:
    if type(value) is not dict and not isinstance(value, dict):
        raise _projection_error(f"{label} is not an object")
    keys = value.keys()
    if allowed is None:
        if keys != required:
            raise _projection_error(f"{label} has invalid fields")
    elif not (required <= keys <= allowed):
        raise _projection_error(f"{label} has invalid fields")
    return value


def _nonempty_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise _projection_error(f"{label} is not a non-empty string")
    return value


def _integer(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _projection_error(f"{label} is not an integer")
    return value


@lru_cache(maxsize=2048)
def _rfc3339_status(timestamp: str) -> str | None:
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        return "is not RFC 3339"
    if parsed.tzinfo is None:
        return "has no UTC offset"
    return None


def _timestamp(value: object, label: str) -> str:
    timestamp = _nonempty_string(value, label)
    error = _rfc3339_status(timestamp)
    if error is not None:
        raise _projection_error(f"{label} {error}")
    return timestamp


def _duration(value: object, label: str) -> int:
    duration = _integer(value, label)
    if not _MIN_DURATION_MS <= duration <= _MAX_DURATION_MS:
        raise _projection_error(f"{label} is outside supported range")
    return duration


def _validated_open_ended(item: dict[str, Any], label: str) -> bool:
    if "openEnded" not in item:
        return False
    if item["openEnded"] is not True or item.get("phase") != "focus":
        raise _projection_error(f"{label}.openEnded is invalid")
    return True


def _validated_timer(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    timer = _exact_known_object(
        value, _TIMER_REQUIRED_KEYS, _TIMER_ALLOWED_KEYS, "canonicalTimer"
    )
    _nonempty_string(timer["id"], "canonicalTimer.id")
    if timer["phase"] not in _PHASES:
        raise _projection_error("canonicalTimer.phase is invalid")
    if timer["status"] not in _TIMER_STATUSES:
        raise _projection_error("canonicalTimer.status is invalid")
    planned = _duration(timer["plannedDurationMs"], "canonicalTimer.plannedDurationMs")
    open_ended = _validated_open_ended(timer, "canonicalTimer")
    elapsed_limit = _MAX_DURATION_MS if open_ended else planned
    elapsed = _integer(timer["elapsedAtAnchorMs"], "canonicalTimer.elapsedAtAnchorMs")
    if not 0 <= elapsed <= elapsed_limit:
        raise _projection_error("canonicalTimer.elapsedAtAnchorMs is invalid")
    _timestamp(timer["anchorAt"], "canonicalTimer.anchorAt")
    if "startedAt" in timer:
        _timestamp(timer["startedAt"], "canonicalTimer.startedAt")
    for key in ("taskId", "startedByDeviceId"):
        if key in timer:
            _nonempty_string(timer[key], f"canonicalTimer.{key}")
    if "lastIntent" in timer:
        intent = _exact_known_object(
            timer["lastIntent"], _INTENT_KEYS, None, "canonicalTimer.lastIntent"
        )
        _nonempty_string(intent["type"], "canonicalTimer.lastIntent.type")
        _nonempty_string(intent["commandId"], "canonicalTimer.lastIntent.commandId")
        _timestamp(intent["occurredAt"], "canonicalTimer.lastIntent.occurredAt")
    return timer


def _history_elapsed(value: object, limit: int, label: str) -> int:
    elapsed = _integer(value, label)
    if not 0 <= elapsed <= limit:
        raise _projection_error(f"{label} is outside the planned duration")
    return elapsed


def _validated_history_optional_fields(
    item: dict[str, Any], index: int, planned: int
) -> None:
    open_ended = _validated_open_ended(item, f"history[{index}]")
    elapsed_limit = _MAX_DURATION_MS if open_ended else planned
    if "elapsedMs" in item:
        elapsed = item["elapsedMs"]
        if type(elapsed) is not int or not 0 <= elapsed <= elapsed_limit:
            _history_elapsed(elapsed, elapsed_limit, f"history[{index}].elapsedMs")
    for key in ("taskId", "commandId"):
        if key in item:
            val = item[key]
            if type(val) is not str or not val:
                _nonempty_string(val, f"history[{index}].{key}")
    for key in ("startedAt", "completedAt", "endedAt"):
        if key in item:
            ts = item[key]
            if type(ts) is not str or not ts or _rfc3339_status(ts) is not None:
                _timestamp(ts, f"history[{index}].{key}")


def _validated_history_item(
    raw_item: object, index: int, ids: set[str], timer_ids: set[str]
) -> None:
    if type(raw_item) is not dict or not (
        _HISTORY_REQUIRED_KEYS <= raw_item.keys() <= _HISTORY_ALLOWED_KEYS
    ):
        _exact_known_object(
            raw_item, _HISTORY_REQUIRED_KEYS, _HISTORY_ALLOWED_KEYS, f"history[{index}]"
        )
    item = raw_item
    item_id = item["id"]
    timer_id = item["timerId"]
    if type(item_id) is not str or not item_id:
        item_id = _nonempty_string(item_id, "history.id")
    if type(timer_id) is not str or not timer_id:
        timer_id = _nonempty_string(timer_id, "history.timerId")
    if item_id in ids or timer_id in timer_ids:
        raise _projection_error("history identities are not unique")
    ids.add(item_id)
    timer_ids.add(timer_id)
    if item["phase"] not in _PHASES or item["status"] not in _TERMINAL_STATUSES:
        raise _projection_error(f"history[{index}] phase or status is invalid")
    planned = item["plannedDurationMs"]
    if type(planned) is not int or not 1 <= planned <= 10_800_000:
        planned = _duration(planned, "history.plannedDurationMs")
    _validated_history_optional_fields(item, index, planned)


def _validated_history(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise _projection_error("history is not an array")
    ids: set[str] = set()
    timer_ids: set[str] = set()
    for index, raw_item in enumerate(value):
        _validated_history_item(raw_item, index, ids, timer_ids)
    return value


def _validated_tasks(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise _projection_error("tasks is not an array")
    ids: set[str] = set()
    for index, raw_task in enumerate(value):
        if type(raw_task) is not dict or raw_task.keys() != _TASK_KEYS:
            _exact_known_object(raw_task, _TASK_KEYS, None, f"tasks[{index}]")
        task_id = _nonempty_string(raw_task["id"], "tasks.id")
        title = _nonempty_string(raw_task["title"], "tasks.title")
        if task_id in ids or len(title.encode("utf-8")) > 512:
            raise _projection_error("tasks contain invalid identity or title")
        ids.add(task_id)
    return value


def _validated_durations(value: object) -> dict[str, int]:
    durations = _exact_object(value, _PHASES, label="durationsMs")
    return {
        phase: _duration(durations[phase], f"durationsMs.{phase}")
        for phase in sorted(_PHASES)
    }


def _input_operations(input_value: object) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(input_value, dict) or not isinstance(
        input_value.get("pending"), dict
    ):
        raise _projection_error("adapter input has no pending object")
    pending = input_value["pending"]
    if pending.keys() != _PENDING_OPERATION_KEYS:
        raise _projection_error("adapter input pending fields are invalid")
    result: dict[str, list[dict[str, Any]]] = {}
    for key in _PENDING_OPERATION_KEYS:
        operations = pending[key]
        if not isinstance(operations, list) or not all(
            isinstance(operation, dict) for operation in operations
        ):
            raise _projection_error(f"adapter input pending.{key} is invalid")
        result[key] = operations
    return result


def _referenced_operation(
    operations: list[dict[str, Any]], winner_id: str, label: str
) -> dict[str, Any]:
    indexed: dict[str, dict[str, Any]] = {}
    for operation in operations:
        operation_id = _nonempty_string(operation.get("id"), f"input {label}.id")
        if operation_id in indexed:
            raise _projection_error(f"input {label} identities are not unique")
        indexed[operation_id] = operation
    try:
        return indexed[winner_id]
    except KeyError as cause:
        raise _projection_error(
            f"{label} winner is inconsistent: identity does not reference an input"
        ) from cause


def _group_operations(
    operations: list[dict[str, Any]], field: str, label: str
) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for operation in operations:
        key = operation.get(field)
        if not isinstance(key, str) or not key:
            _nonempty_string(key, f"input {label}.{field}")
        groups.setdefault(key, []).append(operation)
    return groups


def _validated_outcomes(
    value: object, commands: list[dict[str, Any]]
) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict):
        raise _projection_error("timerOutcomes is not an object")
    command_ids: set[str] = set()
    for command in commands:
        command_id = command.get("id")
        if not isinstance(command_id, str) or not command_id:
            _nonempty_string(command_id, "input command.id")
        if command_id in command_ids:
            raise _projection_error("timerOutcomes keys do not match pending commands")
        command_ids.add(command_id)
    if value.keys() != command_ids:
        raise _projection_error("timerOutcomes keys do not match pending commands")
    for command_id, raw_outcome in value.items():
        if type(raw_outcome) is not dict or raw_outcome.keys() != _OUTCOME_KEYS:
            _exact_known_object(
                raw_outcome, _OUTCOME_KEYS, None, f"timerOutcomes.{command_id}"
            )
        if raw_outcome["outcome"] not in _OUTCOMES or not isinstance(
            raw_outcome["reason"], str
        ):
            raise _projection_error(f"timerOutcomes.{command_id} is invalid")
    return value


def _validated_task_winners(
    value: object,
    groups: dict[str, list[dict[str, Any]]],
    projected_tasks: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    winners = _exact_object(value, set(groups), label="winningOperationIds.tasks")
    for task_id, group in groups.items():
        winner_id = _nonempty_string(
            winners[task_id], f"winningOperationIds.tasks.{task_id}"
        )
        winner = _referenced_operation(group, winner_id, "task")
        expected = (
            {"id": task_id, "title": winner.get("title")}
            if winner.get("type") == "upsert"
            else None
        )
        if projected_tasks.get(task_id) != expected:
            raise _projection_error("task winner is inconsistent")
    return winners


def _validated_duration_winners(
    value: object,
    groups: dict[str, list[dict[str, Any]]],
    durations: dict[str, int],
) -> dict[str, Any]:
    winners = _exact_object(value, set(groups), label="winningOperationIds.durations")
    for phase, group in groups.items():
        winner_id = _nonempty_string(
            winners[phase], f"winningOperationIds.durations.{phase}"
        )
        winner = _referenced_operation(group, winner_id, "duration")
        if durations.get(phase) != winner.get("durationMs"):
            raise _projection_error("duration winner is inconsistent")
    return winners


def _validated_scalar_winner(
    winners: dict[str, Any],
    operations: dict[str, list[dict[str, Any]]],
    output_key: str,
    operation_key: str,
    output_value: object,
    value_key: str,
    projected_tasks: dict[str, dict[str, Any]],
) -> str | None:
    group = operations[operation_key]
    raw_winner_id = winners[output_key]
    if not group:
        if raw_winner_id is not None:
            raise _projection_error(f"{output_key} winner must be null")
        return None
    winner_id = _nonempty_string(raw_winner_id, f"winningOperationIds.{output_key}")
    winner = _referenced_operation(group, winner_id, output_key)
    expected = winner.get(value_key)
    if output_key == "selectedTask" and expected not in projected_tasks:
        expected = None
    if output_value != expected:
        raise _projection_error(f"{output_key} value is inconsistent")
    return winner_id


def _validated_winners(
    value: object,
    operations: dict[str, list[dict[str, Any]]],
    *,
    tasks: list[dict[str, Any]],
    durations: dict[str, int],
    auto_start: bool,
    selected_task_id: str | None,
) -> ProjectionWinningOperationIds:
    winners = _exact_known_object(
        value, _WINNERS_KEYS, None, "winningOperationIds"
    )
    task_groups = _group_operations(operations["taskOperations"], "taskId", "task")
    duration_groups = _group_operations(
        operations["durationOperations"], "phase", "duration"
    )
    projected_tasks = {task["id"]: task for task in tasks}
    task_winners = _validated_task_winners(
        winners["tasks"], task_groups, projected_tasks
    )
    duration_winners = _validated_duration_winners(
        winners["durations"], duration_groups, durations
    )
    auto_winner = _validated_scalar_winner(
        winners,
        operations,
        "autoStart",
        "autoStartOperations",
        auto_start,
        "enabled",
        projected_tasks,
    )
    selected_winner = _validated_scalar_winner(
        winners,
        operations,
        "selectedTask",
        "selectedTaskOperations",
        selected_task_id,
        "taskId",
        projected_tasks,
    )
    return ProjectionWinningOperationIds(
        tasks=dict(task_winners),
        durations=dict(duration_winners),
        auto_start=auto_winner,
        selected_task=selected_winner,
    )


def _validated_projection(
    value: object, input_value: object, *, copy_output: bool = True
) -> ProjectionApplyV2:
    projection = _exact_object(value, _PROJECTION_KEYS, label="projection")
    timer = _validated_timer(projection["canonicalTimer"])
    history = _validated_history(projection["history"])
    tasks = _validated_tasks(projection["tasks"])
    durations = _validated_durations(projection["durationsMs"])
    auto_start = projection["autoStartBreaks"]
    if not isinstance(auto_start, bool):
        raise _projection_error("autoStartBreaks is not boolean")
    selected_task_id = projection["selectedTaskId"]
    if selected_task_id is not None:
        selected_task_id = _nonempty_string(selected_task_id, "selectedTaskId")
        if not any(task["id"] == selected_task_id for task in tasks):
            raise _projection_error("selectedTaskId is unavailable")
    operations = _input_operations(input_value)
    outcomes = _validated_outcomes(projection["timerOutcomes"], operations["commands"])
    winning_ids = _validated_winners(
        projection["winningOperationIds"],
        operations,
        tasks=tasks,
        durations=durations,
        auto_start=auto_start,
        selected_task_id=selected_task_id,
    )
    return ProjectionApplyV2(
        canonical_timer=deepcopy(timer) if copy_output else timer,
        history=deepcopy(history) if copy_output else history,
        tasks=deepcopy(tasks) if copy_output else tasks,
        durations_ms=durations,
        auto_start_breaks=auto_start,
        selected_task_id=selected_task_id,
        timer_outcomes=deepcopy(outcomes) if copy_output else outcomes,
        winning_operation_ids=winning_ids,
    )


@dataclass(frozen=True)
class StartParseResult:
    """Validated result from SharedCore ``start.parse.v1``."""

    action: str
    reason: str | None
    phase: str | None
    planned_duration_ms: int | None
    open_ended: bool
    task: dict[str, Any] | None
    position: str | None
    matches: list[str]


_START_PARSE_KEYS: Final = frozenset(
    {
        "schemaVersion",
        "action",
        "reason",
        "phase",
        "plannedDurationMs",
        "openEnded",
        "task",
        "position",
        "matches",
    }
)
_START_PARSE_ACTIONS: Final = frozenset(
    {
        "startFocus",
        "startBreak",
        "plan",
        "pause",
        "resume",
        "finish",
        "cancel",
        "skip",
        "none",
    }
)


@dataclass(frozen=True)
class DayPlanResult:
    """Validated result from SharedCore ``task.planDay.v1``."""

    today: list[dict[str, Any]]
    later: list[dict[str, Any]]
    plans: list[dict[str, Any]]
    edits: list[dict[str, Any]]


_DAY_PLAN_KEYS: Final = frozenset({"schemaVersion", "today", "later", "plans", "edits"})


def task_plan_day_v1(
    core: SharedCoreDispatcher,
    *,
    today: str,
    tasks: list[dict[str, Any]],
    plans: list[dict[str, Any]],
    change: dict[str, Any] | None,
) -> DayPlanResult:
    raw = core.dispatch(
        "task.planDay.v1",
        {
            "today": today,
            "tasks": tasks,
            "plans": plans,
            "change": change,
        },
    )
    parsed = _exact_object(raw, _DAY_PLAN_KEYS, label="task.planDay.v1")
    if parsed["schemaVersion"] != 1:
        raise SharedCoreABIError("task.planDay.v1 schemaVersion is invalid")
    for field in ("today", "later", "plans", "edits"):
        if not isinstance(parsed[field], list):
            raise SharedCoreABIError(f"task.planDay.v1 {field} is invalid")
    return DayPlanResult(
        today=deepcopy(parsed["today"]),
        later=deepcopy(parsed["later"]),
        plans=deepcopy(parsed["plans"]),
        edits=deepcopy(parsed["edits"]),
    )


def task_plans_v1(
    core: SharedCoreDispatcher,
    *,
    task_ids: list[str],
    plans: list[dict[str, Any]],
    changes: list[dict[str, Any]],
    now_ms: int,
) -> list[dict[str, Any]]:
    raw = core.dispatch(
        "task.plans.v1",
        {
            "taskIds": task_ids,
            "plans": plans,
            "changes": changes,
            "nowMs": now_ms,
        },
    )
    if not isinstance(raw, list):
        raise SharedCoreABIError("task.plans.v1 output is invalid")
    return deepcopy(raw)


def start_parse_v1(
    core: SharedCoreDispatcher,
    *,
    text: str,
    tasks: list[dict[str, Any]],
    selected_task_id: str | None,
    next_break_phase: str,
    timer_status: str,
) -> StartParseResult:
    raw = core.dispatch(
        "start.parse.v1",
        {
            "text": text,
            "tasks": tasks,
            "selectedTaskId": selected_task_id,
            "nextBreakPhase": next_break_phase,
            "timerStatus": timer_status,
        },
    )
    parsed = _exact_object(raw, _START_PARSE_KEYS, label="start.parse.v1")
    if parsed["schemaVersion"] != 1 or parsed["action"] not in _START_PARSE_ACTIONS:
        raise SharedCoreABIError("start.parse.v1 output is invalid")
    if not isinstance(parsed["openEnded"], bool) or not isinstance(parsed["matches"], list):
        raise SharedCoreABIError("start.parse.v1 output is invalid")
    return StartParseResult(
        action=parsed["action"],
        reason=parsed["reason"] if isinstance(parsed["reason"], str) else None,
        phase=parsed["phase"] if isinstance(parsed["phase"], str) else None,
        planned_duration_ms=(
            parsed["plannedDurationMs"]
            if type(parsed["plannedDurationMs"]) is int
            else None
        ),
        open_ended=parsed["openEnded"],
        task=dict(parsed["task"]) if isinstance(parsed["task"], dict) else None,
        position=parsed["position"] if isinstance(parsed["position"], str) else None,
        matches=[str(item) for item in parsed["matches"]],
    )


def timer_break_length_v1(
    core: SharedCoreDispatcher,
    break_phase: str,
    durations_ms: dict[str, int],
    history: list[dict[str, Any]],
) -> int:
    raw = core.dispatch(
        "timer.breakLength.v1",
        {
            "breakPhase": break_phase,
            "durationsMs": durations_ms,
            "history": history,
        },
    )
    if not isinstance(raw, dict) or set(raw) != {"schemaVersion", "durationMs"}:
        raise SharedCoreABIError("timer.breakLength.v1 output is invalid")
    if raw["schemaVersion"] != 1:
        raise SharedCoreABIError("timer.breakLength.v1 schemaVersion is invalid")
    duration = raw["durationMs"]
    if type(duration) is not int or not _MIN_DURATION_MS <= duration <= _MAX_DURATION_MS:
        raise SharedCoreABIError("timer.breakLength.v1 durationMs is invalid")
    return duration


@dataclass(frozen=True)
class LandscapeResult:
    """Validated result from SharedCore ``history.landscape.v1``."""

    window_start: str
    window_end: str
    near: tuple[tuple[int, int], ...]
    far: tuple[tuple[int, int], ...]
    peaks: tuple[dict[str, Any], ...]


_LANDSCAPE_KEYS: Final = frozenset(
    {"schemaVersion", "window", "near", "far", "peaks"}
)
_LANDSCAPE_WINDOW_KEYS: Final = frozenset({"start", "end"})


def _validated_landscape_points(
    raw: object, label: str
) -> tuple[tuple[int, int], ...]:
    if not isinstance(raw, list):
        raise SharedCoreABIError(f"{label} is invalid")
    points: list[tuple[int, int]] = []
    prev_x = -1
    for item in raw:
        if not isinstance(item, list) or len(item) != 2:
            raise SharedCoreABIError(f"{label} point is invalid")
        x, y = item[0], item[1]
        if (
            type(x) is not int
            or type(y) is not int
            or not 0 <= x <= 10_000
            or not 0 <= y <= 10_000
            or x < prev_x
        ):
            raise SharedCoreABIError(f"{label} point out of range")
        prev_x = x
        points.append((x, y))
    return tuple(points)


def history_landscape_v1(
    core: SharedCoreDispatcher,
    *,
    spans: list[dict[str, str]],
    history: list[dict[str, Any]],
) -> LandscapeResult:
    raw = core.dispatch(
        "history.landscape.v1",
        {"spans": spans, "history": history},
    )
    parsed = _exact_object(raw, _LANDSCAPE_KEYS, label="history.landscape.v1")
    if parsed["schemaVersion"] != 1:
        raise SharedCoreABIError("history.landscape.v1 schemaVersion is invalid")
    window = _exact_object(
        parsed["window"], _LANDSCAPE_WINDOW_KEYS, label="history.landscape.v1.window"
    )
    start = _timestamp(window["start"], "history.landscape.v1.window.start")
    end = _timestamp(window["end"], "history.landscape.v1.window.end")
    near = _validated_landscape_points(parsed["near"], "history.landscape.v1.near")
    far = _validated_landscape_points(parsed["far"], "history.landscape.v1.far")
    raw_peaks = parsed["peaks"]
    if not isinstance(raw_peaks, list) or not all(
        isinstance(peak, dict) for peak in raw_peaks
    ):
        raise SharedCoreABIError("history.landscape.v1 peaks is invalid")
    return LandscapeResult(
        window_start=start,
        window_end=end,
        near=near,
        far=far,
        peaks=tuple(deepcopy(peak) for peak in raw_peaks),
    )


def _read_packaged_wasm() -> bytes:
    resources = files("pomodorough").joinpath("resources")
    try:
        commit = resources.joinpath("CORE_COMMIT").read_text(encoding="ascii").strip()
        checksum = resources.joinpath(f"{WASM_RESOURCE}.sha256").read_text(
            encoding="ascii"
        )
        wasm = resources.joinpath(WASM_RESOURCE).read_bytes()
    except (FileNotFoundError, OSError) as cause:
        raise SharedCoreLoadError(
            "packaged shared-core resources are missing"
        ) from cause

    if commit != CORE_COMMIT:
        raise SharedCoreLoadError(
            f"shared-core commit mismatch: expected {CORE_COMMIT}, got {commit}"
        )
    fields = checksum.split()
    if fields != [CORE_SHA256, WASM_RESOURCE]:
        raise SharedCoreLoadError("packaged shared-core checksum manifest is invalid")
    return wasm


def _signed_i32(value: int) -> int:
    return value if value <= 0x7FFF_FFFF else value - (1 << 32)


__all__ = [
    "CORE_COMMIT",
    "CORE_SHA256",
    "WASM_RESOURCE",
    "DayPlanResult",
    "LandscapeResult",
    "ProjectionApplyV2",
    "ProjectionWinningOperationIds",
    "SharedCore",
    "SharedCoreABIError",
    "SharedCoreDispatcher",
    "SharedCoreError",
    "SharedCoreInputTooLargeError",
    "SharedCoreLoadError",
    "SharedCoreOperationError",
    "StartParseResult",
    "TimerCompletionPlanV1",
    "apply_projection_v2",
    "history_landscape_v1",
    "plan_timer_completion_v1",
    "start_parse_v1",
    "task_plan_day_v1",
    "task_plans_v1",
    "timer_break_length_v1",
]
