import builtins
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch


from pomodorough.iroh_protocol import (
    IrohProtocolError,
    _ticket_endpoint_id,
    b64url_decode,
    room_id_for_secret,
    valid_identifier,
    valid_room_id,
)


class NegativeUnitTests(unittest.TestCase):

    def test_base64url_rejects_noncanonical_and_malformed_inputs(self) -> None:
        for value in (None, "", "a", "a=", "+w", "%%%%", "é"):
            with self.subTest(value=value), self.assertRaisesRegex(
                IrohProtocolError, "Malformed"
            ):
                b64url_decode(value)  # type: ignore[arg-type]

    def test_identity_validators_reject_wrong_types_shapes_and_versions(self) -> None:
        invalid_identifiers = (None, "short", " startsbad", "bad/slash", "x" * 129)
        for value in invalid_identifiers:
            with self.subTest(kind="identifier", value=value):
                self.assertFalse(valid_identifier(value))

        for value in (None, "not-base64", "YQ", "A" * 42):
            with self.subTest(kind="room", value=value):
                self.assertFalse(valid_room_id(value))

    def test_room_secret_requires_exact_bytes(self) -> None:
        for value in (b"", b"x" * 31, b"x" * 33, bytearray(32)):
            with self.subTest(value_type=type(value).__name__), self.assertRaisesRegex(
                IrohProtocolError, "exactly 32"
            ):
                room_id_for_secret(value)  # type: ignore[arg-type]

    def test_default_ticket_parser_classifies_missing_and_malformed_native_runtime(
        self,
    ) -> None:
        real_import = builtins.__import__

        def unavailable(name: str, *args: object, **kwargs: object) -> object:
            if name == "iroh":
                raise ImportError("missing native runtime")
            return real_import(name, *args, **kwargs)

        with (
            patch.object(builtins, "__import__", side_effect=unavailable),
            self.assertRaisesRegex(IrohProtocolError, "unavailable"),
        ):
            _ticket_endpoint_id("endpoint-ticket")

        native = SimpleNamespace(
            EndpointTicket=SimpleNamespace(
                from_string=lambda _value: (_ for _ in ()).throw(ValueError("bad"))
            )
        )
        with (
            patch.dict(sys.modules, {"iroh": native}),
            self.assertRaisesRegex(IrohProtocolError, "malformed"),
        ):
            _ticket_endpoint_id("endpoint-ticket")

if __name__ == "__main__":
    unittest.main()
