"""Transmit settings and native airtime accounting, with no radio attached."""

import asyncio
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes import config_routes as routes
from src.config import AppConfig, load_config
from src.transmit.duty_cycle import DutyCycleTracker
from src.transmit.tx_service import TxService
from tests.auth_test_helpers import override_as_admin


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    path = tmp_path / "local.yaml"
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    cfg = AppConfig()
    cfg.transmit.enabled = True
    cfg.transmit.node_id = 0x12345678
    service = TxService(
        wrapper=Mock(send=Mock(return_value=0)), transmit_config=cfg.transmit,
        duty_tracker=DutyCycleTracker(max_duty_percent=10),
        persist_derived_node_id=False,
    )
    monkeypatch.setattr(routes, "_config", cfg)
    monkeypatch.setattr(routes, "_tx_service", service)
    app = FastAPI()
    app.include_router(routes.router)
    override_as_admin(app)
    with TestClient(app) as client:
        yield client, cfg, service, path


def test_full_form_changes_live_limit_without_losing_airtime(gateway):
    client, cfg, service, path = gateway
    tracker = service._duty
    tracker.record_tx(1_000)
    # The dashboard submits all visible controls even for a duty-only edit.
    response = client.put("/api/config/transmit", json={
        "enabled": True, "tx_power_dbm": cfg.transmit.tx_power_dbm,
        "max_duty_cycle_percent": 1,
        "relay": {"enabled": cfg.relay.enabled, "max_relay_per_minute": cfg.relay.max_relay_per_minute},
    })
    assert response.status_code == 200
    assert response.json()["restart_required"] is False
    assert load_config(str(path)).transmit.max_duty_cycle_percent == 1
    assert service._duty is tracker
    assert tracker.max_duty_percent == 1
    assert tracker.check_budget(35_000)
    assert not tracker.check_budget(35_001)
    status = client.get("/api/config").json()
    assert status["transmit"]["max_duty_cycle_percent"] == 1
    assert status["duty_cycle"]["remaining_ms"] == 35_000


def test_lower_below_usage_then_raise_keeps_original_expiry(gateway, monkeypatch):
    client, _, service, _ = gateway
    clock = Mock(monotonic=Mock(return_value=0))
    monkeypatch.setattr("src.transmit.duty_cycle.time", clock)
    tracker = service._duty
    tracker.record_tx(40_000)
    clock.monotonic.return_value = 60
    tracker.record_tx(2_000)
    assert client.put("/api/config/transmit", json={"max_duty_cycle_percent": 1}).is_success
    assert tracker.remaining_budget_ms() == 0
    assert not tracker.check_budget(1)
    assert client.put("/api/config/transmit", json={"max_duty_cycle_percent": 2}).is_success
    assert tracker.remaining_budget_ms() == 30_000
    clock.monotonic.return_value = 3601
    assert tracker.remaining_budget_ms() == 70_000


@pytest.mark.parametrize("invalid", [
    {"max_duty_cycle_percent": 0},
    {"max_duty_cycle_percent": 101},
    {"max_duty_cycle_percent": 1, "hop_limit": 8},
    {"max_duty_cycle_percent": 1, "relay": {"max_relay_per_minute": 601}},
])
def test_rejected_settings_leave_config_and_tracker_alone(gateway, invalid):
    client, cfg, service, path = gateway
    assert client.put("/api/config/transmit", json=invalid).status_code == 400
    assert cfg.transmit.max_duty_cycle_percent is None
    assert service._duty.max_duty_percent == 10
    assert not path.exists()


def test_failed_save_does_not_apply_limit(gateway, monkeypatch):
    client, cfg, service, _ = gateway
    service._duty.record_tx(1_000)
    monkeypatch.setattr(routes, "save_section_to_yaml", Mock(side_effect=PermissionError))
    res = client.put("/api/config/transmit", json={
        "max_duty_cycle_percent": 1, "enabled": False, "relay": {"enabled": True},
    })
    assert res.status_code == 403
    assert cfg.transmit.enabled and not cfg.relay.enabled
    assert cfg.transmit.max_duty_cycle_percent is None
    assert service._duty.remaining_budget_ms() == 359_000


@pytest.mark.parametrize("change", [
    {"enabled": False},
    {"relay": {"enabled": True}},
    {"relay": {"max_relay_per_minute": 7}},
])
def test_combined_save_preserves_other_fields_and_real_restart_prompt(gateway, change):
    client, cfg, service, path = gateway
    path.write_text(
        "transmit:\n  enabled: true\n  hop_limit: 5\nrelay:\n  burst_size: 3\n",
        encoding="utf-8",
    )
    service._duty.record_tx(5_000)
    res = client.put("/api/config/transmit", json={"max_duty_cycle_percent": 1, **change})
    assert res.status_code == 200
    assert res.json()["restart_required"] is True
    assert service._duty.remaining_budget_ms() == 31_000
    saved = load_config(str(path))
    assert saved.transmit.max_duty_cycle_percent == 1
    assert saved.transmit.hop_limit == 5
    assert saved.relay.burst_size == 3
    assert cfg.transmit.enabled == saved.transmit.enabled == change.get("enabled", True)
    for field, value in change.get("relay", {}).items():
        assert getattr(cfg.relay, field) == getattr(saved.relay, field) == value


def test_unrelated_edit_keeps_automatic_limit_and_usage(gateway):
    client, cfg, service, _ = gateway
    service._duty.record_tx(1_000)
    res = client.put("/api/config/transmit", json={"hop_limit": 2})
    assert res.status_code == 200
    assert cfg.transmit.max_duty_cycle_percent is None
    assert service._duty.remaining_budget_ms() == 359_000


def test_limit_saved_without_running_transmitter(gateway, monkeypatch):
    client, cfg, _, path = gateway
    cfg.transmit.enabled = False
    monkeypatch.setattr(routes, "_tx_service", None)
    res = client.put("/api/config/transmit", json={"max_duty_cycle_percent": 0.5})
    assert res.status_code == 200
    assert load_config(str(path)).transmit.max_duty_cycle_percent == 0.5


@pytest.mark.asyncio
async def test_queued_packet_rechecks_new_limit_before_radio_send(gateway, monkeypatch):
    _, _, service, _ = gateway
    service._duty.record_tx(35_990)
    estimated = asyncio.Event()

    async def airtime(packet):
        estimated.set()
        return 20

    monkeypatch.setattr(service, "_get_airtime", airtime)
    async with service._native_tx_lock:
        pending = asyncio.create_task(service._send_built_packet(b"test", 1, label="test"))
        await asyncio.wait_for(estimated.wait(), 1)
        await routes.update_transmit(routes.TransmitUpdate(max_duty_cycle_percent=1))
    result = await asyncio.wait_for(pending, 1)
    assert not result.success and "duty" in result.error.lower()
    service._wrapper.send.assert_not_called()
    assert service._duty.remaining_budget_ms() == 10
