import unittest
from datetime import datetime

from iroh_protocol_cases import (
    SECRET,
)

from pomodorough.iroh_protocol import (
    b64url_decode,
    b64url_encode,
    room_id_for_secret,
    valid_identifier,
    valid_room_id,
)
from pomodorough.storage_canonical_reconciliation import generated_break_day_bounds


class PositiveUnitTests(unittest.TestCase):
    def test_generated_break_day_bounds_accept_unix_epoch_cross_platform(self) -> None:
        start, end = generated_break_day_bounds(0)

        start_time = datetime.fromisoformat(start.replace("Z", "+00:00"))
        end_time = datetime.fromisoformat(end.replace("Z", "+00:00"))
        self.assertLessEqual(start_time.timestamp(), 0)
        self.assertGreater(end_time.timestamp(), 0)
        self.assertLessEqual((end_time - start_time).total_seconds(), 26 * 60 * 60)

    def test_base64url_and_identity_validators_accept_protocol_boundaries(self) -> None:
        encoded = b64url_encode(bytes(range(32)))

        self.assertEqual(b64url_decode(encoded), bytes(range(32)))
        self.assertTrue(valid_room_id(room_id_for_secret(SECRET)))
        for identifier in ("12345678", "device.with:allowed-chars_1"):
            with self.subTest(identifier=identifier):
                self.assertTrue(valid_identifier(identifier))

if __name__ == "__main__":
    unittest.main()
