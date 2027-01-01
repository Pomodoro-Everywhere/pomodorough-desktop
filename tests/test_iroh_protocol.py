from __future__ import annotations

import subprocess
import sys
import unittest

from pomodorough.iroh_protocol import (
    room_id_for_secret,
)


class IrohProtocolTests(unittest.TestCase):

    def test_room_id_vector(self) -> None:
        self.assertEqual(
            room_id_for_secret(bytes(range(32))),
            "Z_qLtnvZQsi-d2Giw1lvj7yy1x20hyE4jUgODkFsQBs",
        )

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
