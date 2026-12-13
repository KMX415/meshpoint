"""Shared display preferences must survive reload without changing unrelated settings."""
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.audit.dependencies import get_audit_writer
from src.api.routes import config_routes
from src.config import load_config
from tests.auth_test_helpers import override_as_admin, override_as_viewer

URL = "/api/config/dashboard/display-units"
METRIC = {"temperature": "celsius", "distance": "metric"}
IMPERIAL = {"temperature": "fahrenheit", "distance": "imperial"}


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    path = tmp_path / "local.yaml"
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    path.write_text("dashboard: {theme: sunlight, web_terminal_enabled: true}\ndevice: {device_name: test}\n")
    monkeypatch.setattr(config_routes, "_config", load_config())
    app = FastAPI()
    app.include_router(config_routes.router)
    app.dependency_overrides[get_audit_writer] = lambda: MagicMock()
    override_as_admin(app)
    with TestClient(app) as client:
        yield client, path


def test_upgrade_and_save_across_restart(dashboard):
    client, path = dashboard
    before = path.read_bytes()
    assert client.get(URL).json() is None
    assert path.read_bytes() == before
    for units in (METRIC, IMPERIAL, {"temperature": "celsius", "distance": "imperial"}):
        assert client.put(URL, json=units).json() == {"saved": True, "restart_required": False}
        assert client.get(URL).json() == units
        config_routes._config = load_config()
        assert client.get(URL).json() == units
        saved = yaml.safe_load(path.read_text())
        assert saved["dashboard"] == {"theme": "sunlight", "web_terminal_enabled": True, "display_units": units}
        assert saved["device"] == {"device_name": "test"}


def test_viewer_can_only_read(dashboard):
    client, path = dashboard
    assert client.put(URL, json=METRIC).status_code == 200
    override_as_viewer(client.app)
    before = path.read_bytes()
    assert client.get(URL).json() == METRIC
    assert client.put(URL, json=IMPERIAL).status_code == 403
    assert path.read_bytes() == before


@pytest.mark.parametrize("bad", [
    {}, {"temperature": "celsius"}, dict(METRIC, distance="km"),
    dict(METRIC, temperature=False), dict(METRIC, web_terminal_enabled=True),
])
def test_invalid_values_are_rejected_on_save_and_ignored_on_load(dashboard, bad):
    client, path = dashboard
    before = path.read_bytes()
    assert client.put(URL, json=bad).status_code == 422
    assert path.read_bytes() == before
    path.write_text(yaml.safe_dump({"dashboard": {"display_units": bad}}))
    assert load_config().dashboard.display_units is None


def test_failed_save_keeps_previous_units(dashboard, monkeypatch):
    client, path = dashboard
    assert client.put(URL, json=IMPERIAL).status_code == 200
    before = path.read_bytes()
    monkeypatch.setattr(config_routes, "save_section_to_yaml", MagicMock(side_effect=OSError("full")))
    assert client.put(URL, json=METRIC).status_code == 500
    assert client.get(URL).json() == IMPERIAL
    assert path.read_bytes() == before
