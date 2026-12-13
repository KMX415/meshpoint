"""Follow-up to #186: a malformed saved MeshCore channel key must not stop startup."""

import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api import server
from src.config import load_config
from src.decode.crypto_service import CryptoService
from tests.auth_test_helpers import override_as_admin

VALID_MC_HEX = "22" * 16
# Unquoted in YAML, an all-digit hex key loads as an int, not a str.
ALL_DIGIT_HEX = "1" * 32
BAD_VALUES = ["zzzz-not-hex", "abc", 1234, None, "aa", "ff" * 32, "00 " * 16, "   "]


class TestMeshcoreChannelKeyLoading(unittest.TestCase):
    def test_compatible_keys_load_and_display_canonically(self):
        from src.api.routes.config_routes import _meshcore_key_hex_for_response
        crypto = CryptoService()
        for key in ("", "0" * 32, "0" * 64):
            crypto.add_meshcore_channel_key("Zero", key)
            self.assertEqual(crypto._meshcore_keys["Zero"], bytes(16))
            self.assertEqual(_meshcore_key_hex_for_response(key), "0" * 32)
        for bad in (None, "   ", 0):
            self.assertNotIn(_meshcore_key_hex_for_response(bad), ("", "0" * 32))

    def test_bad_meshcore_key_is_skipped_with_warning(self):
        for bad in BAD_VALUES:
            with self.subTest(bad=bad):
                crypto = CryptoService()
                with self.assertLogs("src.decode.crypto_service", level="WARNING") as logs:
                    crypto.add_meshcore_channel_key("BadMc", bad)
                self.assertNotIn("BadMc", crypto._meshcore_keys)
                self.assertNotIn(None, crypto.get_all_keys())
                output = " ".join(logs.output)
                self.assertIn("BadMc", output)
                if bad:
                    self.assertNotIn(str(bad), output)

    def test_bad_meshcore_key_does_not_block_later_keys(self):
        crypto = CryptoService()
        with self.assertLogs("src.decode.crypto_service", level="WARNING"):
            crypto.add_meshcore_channel_key("BadMc", "zzzz-not-hex")
        crypto.add_meshcore_channel_key("GoodMc", VALID_MC_HEX)
        self.assertEqual(crypto._meshcore_keys["GoodMc"], bytes.fromhex(VALID_MC_HEX))

    def test_bad_meshcore_key_does_not_shift_meshtastic_slots(self):
        private = bytes(range(16))
        clean = CryptoService()
        clean.add_channel_key("Working", base64.b64encode(private).decode())
        expected = clean.get_all_keys()

        crypto = CryptoService()
        crypto.add_channel_key("Working", base64.b64encode(private).decode())
        with self.assertLogs("src.decode.crypto_service", level="WARNING"):
            crypto.add_meshcore_channel_key("BadMc", "zzzz-not-hex")
        self.assertEqual(crypto.get_all_keys(), expected)

    def test_reload_drops_stale_key_when_entry_becomes_invalid(self):
        crypto = CryptoService()
        crypto.add_meshcore_channel_key("Mc", VALID_MC_HEX)
        with self.assertLogs("src.decode.crypto_service", level="WARNING"):
            crypto.add_meshcore_channel_key("Mc", "zzzz-not-hex")
        self.assertNotIn("Mc", crypto._meshcore_keys)


class TestMeshcoreChannelKeyStartup(unittest.TestCase):
    def _meshcore_rows(self, client):
        response = client.get("/api/config")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["meshcore"]["channel_keys"]

    def test_dashboard_survives_bad_meshcore_keys_and_recovers_after_edit(self):
        private = bytes(range(16))
        valid_mt = base64.b64encode(private).decode()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "local.yaml"
            path.write_text(
                "meshtastic:\n"
                f"  channel_keys:\n    Working: '{valid_mt}'\n"
                "meshcore:\n"
                "  channel_keys:\n"
                "    BadHex: 'zzzz-not-hex'\n"
                f"    Digits: {ALL_DIGIT_HEX}\n"
                f"    GoodMc: '{VALID_MC_HEX}'\n"
            )
            original = path.read_bytes()
            with patch.dict(os.environ, CONCENTRATOR_CONFIG=str(path)):
                cfg = load_config(str(path))
                self.assertIsInstance(cfg.meshcore.channel_keys["Digits"], int)
                cfg.storage.database_path = str(Path(tmp) / "test.db")
                cfg.capture.sources = []
                cfg.capture.meshcore_usb.auto_detect = False
                cfg.upstream.enabled = False
                cfg.transmit.enabled = False
                cfg.dashboard.static_dir = str(Path(__file__).resolve().parents[1] / "frontend")
                app = server.create_app(cfg)
                override_as_admin(app)
                with patch.object(server, "validate_activation"), self.assertLogs(
                    "src.decode.crypto_service", level="WARNING"
                ) as logs, TestClient(app) as client:
                    self.assertEqual(client.get("/").status_code, 200)
                    self.assertEqual(path.read_bytes(), original)
                    crypto = server.pipeline._crypto
                    self.assertEqual(crypto.get_channel_key("Working"), private)
                    self.assertEqual(crypto._meshcore_keys["GoodMc"], bytes.fromhex(VALID_MC_HEX))
                    self.assertNotIn("BadHex", crypto._meshcore_keys)
                    self.assertNotIn("Digits", crypto._meshcore_keys)

                    rows = self._meshcore_rows(client)
                    self.assertEqual([row["name"] for row in rows], ["BadHex", "Digits", "GoodMc"])
                    self.assertEqual(rows[1]["key_hex"], ALL_DIGIT_HEX)
                    self.assertEqual(
                        [row["key_unavailable"] for row in rows], [True, True, False]
                    )

                    # Repair like the UI: keep shown values, retype only the bad hex.
                    channels = [{"name": row["name"], "key_hex": row["key_hex"]} for row in rows]
                    channels[0]["key_hex"] = VALID_MC_HEX
                    response = client.put("/api/config/meshcore/channels", json={"channels": channels})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(crypto._meshcore_keys["BadHex"], bytes.fromhex(VALID_MC_HEX))
                    self.assertEqual(crypto._meshcore_keys["Digits"], bytes.fromhex(ALL_DIGIT_HEX))
                    self.assertEqual(crypto.get_channel_key("Working"), private)
                    rows = self._meshcore_rows(client)
                    self.assertEqual(
                        [row["key_unavailable"] for row in rows], [False, False, False]
                    )
                    self.assertEqual(
                        load_config(str(path)).meshcore.channel_keys["Digits"], ALL_DIGIT_HEX
                    )
                output = " ".join(logs.output)
                self.assertIn("BadHex", output)
                self.assertIn("Digits", output)
                self.assertNotIn("zzzz-not-hex", output)
                self.assertNotIn(ALL_DIGIT_HEX, output)


if __name__ == "__main__":
    unittest.main()
