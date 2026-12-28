"""Tests for Configuration → Meshradar upstream API routes."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.auth.dependencies import require_admin
from src.api.auth.jwt_session import ROLE_ADMIN, SessionClaims
from src.api.routes import upstream_config_routes as upstream_module
from src.config import UpstreamConfig


def _admin_claims() -> SessionClaims:
    return SessionClaims(subject="admin", role=ROLE_ADMIN, session_version=1)


def _build_app() -> FastAPI:
    app = FastAPI()
    app.dependency_overrides[require_admin] = _admin_claims
    app.include_router(upstream_module.router)
    return app


class TestUpstreamUpdate(unittest.TestCase):
    def setUp(self) -> None:
        cfg = MagicMock()
        cfg.upstream = UpstreamConfig(enabled=True, auth_token="existing")
        upstream_module._config = cfg
        self.client = TestClient(_build_app())

    def tearDown(self) -> None:
        upstream_module.reset_routes()

    def test_does_not_accept_enabled_field(self) -> None:
        with patch("src.api.routes.upstream_config_routes.save_section_to_yaml") as mock_save:
            resp = self.client.put(
                "/api/config/upstream",
                json={
                    "enabled": False,
                    "url": "wss://api.meshradar.io",
                    "reconnect_interval_seconds": 15,
                    "buffer_max_size": 4000,
                    "auth_token_unchanged": True,
                },
            )
        self.assertEqual(resp.status_code, 200)
        saved = mock_save.call_args[0][1]
        self.assertNotIn("enabled", saved)
        self.assertTrue(upstream_module._config.upstream.enabled)

    def test_existing_key_stays_on_configured_origin(self):
        server = upstream_module._config.upstream
        server.url = "wss://test.example.invalid/original"
        with patch.object(upstream_module, "save_section_to_yaml") as save:
            for url in ("wss://other.invalid", "wss://test.example.invalid:444",
                        "ws://test.example.invalid", "wss://user@test.example.invalid"):
                resp = self.client.put("/api/config/upstream", json={"url": url})
                self.assertEqual(resp.status_code, 400)
            save.assert_not_called()
            resp = self.client.put("/api/config/upstream", json={"buffer_max_size": 100})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(save.call_args.args[1]["url"], server.url)
            self.assertEqual(server.url, "wss://test.example.invalid/original")
            self.assertNotIn("auth_token", save.call_args.args[1])
            self.assertEqual(server.auth_token, "existing")

    def test_failed_save_does_not_mutate_active_target(self):
        server = upstream_module._config.upstream
        original = server.url, server.auth_token
        with patch.object(upstream_module, "save_section_to_yaml", side_effect=PermissionError):
            resp = self.client.put("/api/config/upstream", json={
                "url": "wss://other.invalid", "auth_token": "synthetic",
                "auth_token_unchanged": False,
            })
            self.assertEqual(resp.status_code, 403)
            self.assertEqual((server.url, server.auth_token), original)

    def test_partial_save_preserves_endpoint_key_and_retry_settings(self):
        from src.api.routes.config_enrichment import enrich_config_payload
        from src.config import AppConfig

        cfg = AppConfig()
        upstream_module.init_routes(cfg)
        cfg.upstream = UpstreamConfig(
            enabled=True, auth_token="existing", url="wss://test.invalid/path?demo=hidden",
            reconnect_interval_seconds=35, buffer_max_size=6000,
        )
        status = enrich_config_payload(cfg, {})["upstream"]
        self.assertEqual(status["url"], "")
        self.assertTrue(status["url_redacted"])
        with patch.object(upstream_module, "save_section_to_yaml") as save:
            resp = self.client.put("/api/config/upstream", json={"buffer_max_size": 7000})
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("hidden", resp.text)
            self.assertNotIn("existing", resp.text)
            self.assertEqual(cfg.upstream.url, "wss://test.invalid/path?demo=hidden")
            self.assertEqual(cfg.upstream.reconnect_interval_seconds, 35)
            self.assertEqual(cfg.upstream.buffer_max_size, 7000)
            self.assertNotIn("auth_token", save.call_args.args[1])
            resp = self.client.put("/api/config/upstream", json={"reconnect_interval_seconds": 12})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(cfg.upstream.buffer_max_size, 7000)

    def test_disabling_reporting_does_not_allow_erasing_activation_key(self):
        upstream_module._config.upstream.enabled = False
        with patch.object(upstream_module, "save_section_to_yaml") as save:
            resp = self.client.put("/api/config/upstream", json={
                "auth_token_unchanged": False, "auth_token": " ",
            })
            self.assertEqual(resp.status_code, 400)
            save.assert_not_called()
        self.assertEqual(upstream_module._config.upstream.auth_token, "existing")

    def test_status_omits_enabled(self) -> None:
        status = upstream_module.build_upstream_status(upstream_module._config.upstream)
        self.assertNotIn("enabled", status)
