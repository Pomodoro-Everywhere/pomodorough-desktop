import unittest

from iroh_protocol_cases import (
    auto_start_record,
    duration_record,
    genesis_record,
    selected_task_record,
    task_record,
    timer_record,
)

from pomodorough.iroh_protocol import (
    validate_record,
)


class PositiveIntegrationTests(unittest.TestCase):

    def test_all_supported_operation_domains_validate_together(self) -> None:
        records = (
            genesis_record(),
            timer_record(),
            task_record(),
            duration_record(),
            auto_start_record(),
            selected_task_record(),
        )
        for record in records:
            with self.subTest(domain=record["domain"]):
                self.assertIs(validate_record(record), record)

if __name__ == "__main__":
    unittest.main()
