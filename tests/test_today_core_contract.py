from __future__ import annotations

import json
import unittest
from pathlib import Path

from pomodorough.shared_core import SharedCore, SharedCoreOperationError


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "today-v1.json"


class TodayCoreContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.core = SharedCore()
        cls.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    def test_today_v1_fixture_has_all_thirty_cases(self) -> None:
        self.assertEqual(self.fixture["schemaVersion"], 1)
        self.assertEqual(len(self.fixture["cases"]), 30)

    def test_today_v1_cases_match_bundled_shared_core(self) -> None:
        for case in self.fixture["cases"]:
            with self.subTest(
                operation=case["operation"], name=case["name"]
            ):
                if "error" in case:
                    with self.assertRaises(SharedCoreOperationError) as error:
                        self.core.dispatch(case["operation"], case["input"])
                    self.assertIn(case["error"], str(error.exception))
                else:
                    actual = self.core.dispatch(case["operation"], case["input"])
                    self.assertEqual(actual, case["output"])


if __name__ == "__main__":
    unittest.main()
