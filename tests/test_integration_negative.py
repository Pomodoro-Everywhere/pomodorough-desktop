import unittest

from iroh_protocol_cases import (
    duration_record,
    genesis_record,
    task_record,
    timer_record,
)

from pomodorough.iroh_protocol import (
    IrohProtocolError,
    validate_record,
)


class NegativeIntegrationTests(unittest.TestCase):

    def test_operation_records_reject_domain_specific_semantic_corruption(self) -> None:
        scenarios = (
            (timer_record(), "timerId", "short"),
            (timer_record(), "deviceSequence", 0),
            (timer_record(), "type", "unknown"),
            (timer_record(), "phase", "unknown"),
            (timer_record(), "plannedDurationMs", 59_999),
            (timer_record(), "observedElapsedMs", True),
            (timer_record(), "taskId", "short"),
            (task_record(), "taskId", "short"),
            (task_record(), "title", "Different title"),
            (duration_record(), "phase", "unknown"),
            (duration_record(), "durationMs", 59_999),
        )
        for record, key, value in scenarios:
            record["operation"][key] = value
            with self.subTest(domain=record["domain"], key=key), self.assertRaises(
                IrohProtocolError
            ):
                validate_record(record)

    def test_genesis_rejects_noncanonical_collections_settings_and_identities(self) -> None:
        mutations = (
            lambda operation: operation.update(history={}),
            lambda operation: operation.update(tasks={}),
            lambda operation: operation.update(tasks=[{"id": "bad", "title": "Task"}]),
            lambda operation: operation.update(
                tasks=[
                    {"id": "task-duplicate-0001", "title": "Task"},
                    {"id": "task-duplicate-0001", "title": "Task"},
                ]
            ),
            lambda operation: operation.update(selectedTaskId="short"),
            lambda operation: operation.update(autoStartBreaks=1),
            lambda operation: operation.update(hlcWallMs=0, hlcCounter=1),
            lambda operation: operation.update(canonicalTimer={}),
            lambda operation: operation.update(extra=True),
        )
        for mutation in mutations:
            record = genesis_record()
            mutation(record["operation"])
            with self.subTest(operation=record["operation"]), self.assertRaises(
                IrohProtocolError
            ):
                validate_record(record)

if __name__ == "__main__":
    unittest.main()
