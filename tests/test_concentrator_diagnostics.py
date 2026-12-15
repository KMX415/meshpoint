"""Exercise diagnostics through the real radio configuration and HTTP paths."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.api import server
from src.api.auth import dependencies
from src.api.auth.jwt_session import JwtSessionService
from src.capture.concentrator_source import ConcentratorCaptureSource
from src.config import AppConfig
from src.hal import sx1302_wrapper as hal

URL = "/api/concentrator/channels"


@pytest.fixture
def gateway(monkeypatch):
    cfg = AppConfig()
    cfg.capture.sources = ["concentrator"]
    cfg.radio.frequency_mhz = 906.875
    cfg.additional_receive = {"mode": "explicit", "networks": [{
        "id": "main", "label": "private label", "preset": "LONG_SLOW",
        "tuning": {"kind": "slot", "slot": 120},
    }]}
    src = ConcentratorCaptureSource(radio_config=cfg.radio, additional_receive=cfg.additional_receive)
    lib = src._wrapper._lib = MagicMock()
    for op in ("lgw_board_setconf", "lgw_rxrf_setconf", "lgw_rxif_setconf",
               "lgw_start", "lgw_stop", "sx1302_lora_syncword"):
        getattr(lib, op).return_value = 0
    monkeypatch.setattr(src._wrapper, "load", lambda: None)
    monkeypatch.setattr(src._wrapper, "reset", lambda: None)
    monkeypatch.setattr(hal, "configure_multi_sf_preamble", lambda lib: None)
    monkeypatch.setattr(hal, "configure_service_preamble", lambda lib: None)
    return cfg, src, lib


@pytest.mark.asyncio
async def test_accepted_channels_independent_counts_and_no_radio_io(gateway):
    _, src, lib = gateway
    await src.start()
    lib.reset_mock()
    main = SimpleNamespace(if_chain=8, frequency_hz=906875000)
    extra = SimpleNamespace(if_chain=0, frequency_hz=916937500)
    src._receive_origin(main, SimpleNamespace(bandwidth_khz=250, spreading_factor=11))
    src._receive_origin(extra, SimpleNamespace(bandwidth_khz=125))
    src._receive_origin(extra, SimpleNamespace(bandwidth_khz=125))
    src._receive_origin(extra, SimpleNamespace(bandwidth_khz=250))
    data = src.channel_snapshot()
    assert data["started"] and data["syncword"] == 0x2B
    assert data["multisf_preamble"] == data["service_preamble"] == 16
    rows = data["channels"]
    assert [row["if_chain"] for row in rows] == list(range(9))
    assert rows[8]["packets"] == 1 and rows[8]["last_received"]
    assert rows[8]["rf_chain"] == 0 and rows[8]["spreading_factor"] == 11
    assert rows[0]["packets"] == 2 and rows[0]["last_received"]
    assert rows[0]["rf_chain"] == 1 and rows[0]["bandwidth_khz"] == 125
    assert rows[0]["frequency_hz"] == 916937500
    assert all(not row["enabled"] for row in rows[1:8])
    for row in (rows[0], rows[8]):
        assert row["frequency_hz"] == data["rf_centers_hz"][row["rf_chain"]] + row["if_offset_hz"]
    rows[0]["enabled"] = False
    assert src.channel_snapshot()["channels"][0]["enabled"]
    assert not lib.mock_calls
    await src.stop()
    assert src.channel_snapshot() == {"started": False, "channels": []}


@pytest.mark.asyncio
async def test_no_stale_snapshot_on_fallback_failed_sync_or_restart(gateway):
    _, src, lib = gateway
    lib.lgw_start.side_effect = [-1, 0]
    lib.sx1302_lora_syncword.return_value = -1
    await src.start()
    data = src.channel_snapshot()
    assert data["fallback"] and data["syncword"] is None
    assert not any(row["enabled"] for row in data["channels"][:8])
    assert data["channels"][8]["enabled"] and data["multisf_preamble"] is None
    await src.stop()
    lib.lgw_rxif_setconf.return_value = -1
    with pytest.raises(RuntimeError, match="setconf"):
        await src.start()
    assert src.channel_snapshot()["channels"] == []
    assert src._wrapper.channel_snapshot()["channels"] == []


@pytest.mark.asyncio
async def test_authenticated_read_only_endpoint_and_plan_drift(gateway, tmp_path, monkeypatch):
    cfg, src, lib = gateway
    cfg.storage.database_path = str(tmp_path / "test.db")
    cfg.web_auth.jwt_secret = "diagnostics-test-" + "x" * 32
    cfg.web_auth.admin_password_hash = "test-setup-complete"
    await src.start()
    lib.reset_mock()
    pipeline = SimpleNamespace(capture_coordinator=SimpleNamespace(_sources=[src]))
    monkeypatch.setattr(server, "pipeline", pipeline)
    client = TestClient(server.create_app(cfg))
    jwt = JwtSessionService(cfg.web_auth.jwt_secret, 60, 1)
    try:
        assert client.get(URL).status_code == 401
        client.headers["Authorization"] = "Bearer " + jwt.issue("viewer", "viewer")
        viewer = client.get(URL)
        assert viewer.status_code == 200 and "private label" not in viewer.text
        assert viewer.json()["plan_state"] == "current"
        client.headers["Authorization"] = "Bearer " + jwt.issue("admin", "admin")
        assert client.get(URL).json()["channels"][0]["label"] == "private label"
        for verb in ("POST", "PUT", "DELETE", "PATCH"):
            assert client.request(verb, URL).status_code == 405
        cfg.radio.sync_word = 0x12
        assert client.get(URL).json()["plan_state"] != "current"
        cfg.radio.sync_word = 0x2B
        cfg.additional_receive["networks"][0]["tuning"]["slot"] = 121
        pending = client.get(URL).json()
        assert pending["plan_state"] == "pending"
        assert pending["channels"][0]["frequency_hz"] == 916937500
        cfg.additional_receive["networks"][0]["tuning"]["slot"] = 99999
        assert client.get(URL).json()["plan_state"] == "invalid"
        pipeline.capture_coordinator._sources.clear()
        assert not client.get(URL).json()["started"]
        cfg.capture.sources = ["serial"]
        assert not client.get(URL).json()["available"]
        assert not lib.mock_calls
    finally:
        dependencies.reset_auth()
