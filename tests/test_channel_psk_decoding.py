"""Pin the #186 Meshtastic PSK rules that test_channel_key_startup does not cover."""

import base64
import unittest

from src.decode.crypto_service import CryptoService

A = bytes([1] * 16)
C = bytes([3] * 16)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


class TestChannelPskDecoding(unittest.TestCase):
    def test_whitespace_wrapped_psk_still_loads(self):
        for value in (_b64(A) + "\n", " " + _b64(A), _b64(A)[:8] + "\n" + _b64(A)[8:]):
            with self.subTest(value=value):
                crypto = CryptoService()
                crypto.add_channel_key("Wrapped", value)
                self.assertEqual(crypto.get_channel_key("Wrapped"), A)

    def test_non_string_psk_reserves_unavailable_slot(self):
        for value in (1234, None):
            with self.subTest(value=value):
                crypto = CryptoService()
                with self.assertLogs("src.decode.crypto_service", level="WARNING"):
                    crypto.add_channel_key("Odd", value)
                    crypto.add_channel_key("After", _b64(C))
                self.assertIsNone(crypto.get_channel_key("Odd"))
                self.assertEqual(crypto.get_all_keys()[1:], [None, C])

    def test_bad_psk_in_middle_keeps_neighbour_slots(self):
        crypto = CryptoService()
        with self.assertLogs("src.decode.crypto_service", level="WARNING"):
            crypto.add_channel_key("First", _b64(A))
            crypto.add_channel_key("Broken", _b64(A).rstrip("="))
            crypto.add_channel_key("Last", _b64(C))
        self.assertEqual(crypto.get_all_keys()[1:], [A, None, C])

    def test_invalid_symbols_are_rejected_not_discarded(self):
        crypto = CryptoService()
        with self.assertLogs("src.decode.crypto_service", level="WARNING"):
            crypto.add_channel_key("Junk", _b64(A) + "!!")
        self.assertIsNone(crypto.get_channel_key("Junk"))


if __name__ == "__main__":
    unittest.main()
