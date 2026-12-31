from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

from pomodorough.iroh_protocol import (
    IrohProtocolError,
    record_digest,
    room_id_for_secret,
    validate_record,
)
from pomodorough.storage import utc_timestamp


class IrohProtocolTests(unittest.TestCase):
    def test_canonical_fixture_selected_task_records_are_strictly_valid(self) -> None:
        fixture = json.loads(
            (Path(__file__).parent / "fixtures" / "protocol-fixtures-v1.json").read_text()
        )

        genesis = fixture["irohGenesisRecord"]
        selected = fixture["irohSelectedTaskRecord"]
        self.assertIsNone(validate_record(genesis)["operation"]["selectedTaskId"])
        self.assertIsNone(validate_record(selected)["operation"]["taskId"])
        self.assertEqual(
            set(selected["operation"]),
            {"id", "taskId", "occurredAt", "hlcWallMs", "hlcCounter"},
        )

        for record, key in ((genesis, "selectedTaskId"), (selected, "taskId")):
            with self.subTest(domain=record["domain"], mutation="omitted"):
                changed = json.loads(json.dumps(record))
                changed["operation"].pop(key)
                with self.assertRaises(IrohProtocolError):
                    validate_record(changed)
            with self.subTest(domain=record["domain"], mutation="unknown"):
                changed = json.loads(json.dumps(record))
                changed["operation"]["unknown"] = True
                with self.assertRaises(IrohProtocolError):
                    validate_record(changed)

    def test_room_id_vector(self) -> None:
        self.assertEqual(
            room_id_for_secret(bytes(range(32))),
            "Z_qLtnvZQsi-d2Giw1lvj7yy1x20hyE4jUgODkFsQBs",
        )

    def test_canonical_digest_matches_cross_client_vector(self) -> None:
        record = {
            "domain": "autoStart",
            "deviceId": "device-test0001",
            "operation": {
                "id": "auto-start-operation-peer0001",
                "enabled": True,
                "occurredAt": "1970-01-01T00:16:40Z",
                "hlcWallMs": 1_000_000,
                "hlcCounter": 0,
            },
        }
        self.assertEqual(
            record_digest(record),
            "ViRTrF---kkCpXCRyxUvXbeZSas4Iyal_dtSbi4TTzE",
        )

    def test_auto_start_wire_record_uses_wrapper_device(self) -> None:
        record = {
            "domain": "autoStart",
            "deviceId": "device-alpha",
            "operation": {
                "id": "operation-alpha",
                "enabled": True,
                "occurredAt": utc_timestamp(1_786_000_000_000),
                "hlcWallMs": 1_786_000_000_000,
                "hlcCounter": 0,
            },
        }
        self.assertEqual(len(record_digest(record)), 43)
        record["operation"]["deviceId"] = "device-alpha"
        with self.assertRaises(IrohProtocolError):
            record_digest(record)

    def test_cli_and_tui_import_without_iroh(self) -> None:
        script = """
import builtins
real_import = builtins.__import__
def blocked(name, *args, **kwargs):
    if name == 'iroh' or name.startswith('iroh.'):
        raise ImportError('iroh deliberately unavailable')
    return real_import(name, *args, **kwargs)
builtins.__import__ = blocked
import pomodorough.cli, pomodorough.tui, pomodorough.terminal
"""
        completed = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=False
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == "__main__":
    unittest.main()
