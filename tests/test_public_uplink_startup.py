"""Offline RC integration: startup hooks, local-only data and preserved settings."""

import asyncio
import base64
import json
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.api import server
from src.cli import setup_wizard
from src.config import AppConfig
from src.models.device_identity import DeviceIdentity
from tests.test_public_advert import DIRECT, EXPORT, FLOOD, PORT, SCOPED, SENT, framed
from tests.test_public_native import PRIVATE, PRIVATE_B64, native, wire


def config():
    cfg = AppConfig()
    cfg.device.device_id = "lab"
    cfg.radio.frequency_mhz = 906.875
    cfg.capture.sources = ["meshcore_usb"]
    cfg.capture.meshcore_usb.auto_detect = False
    cfg.upstream.enabled = True
    cfg.upstream.auth_token = "synthetic"
    cfg.upstream.url = "wss://example.invalid/"
    return cfg


@pytest.mark.asyncio
async def test_rc_startup_binds_both_input_paths_before_capture(tmp_path):
    cfg = config()
    cfg.storage.database_path = str(tmp_path / "test.db")
    pipe = server._build_pipeline(cfg)
    source, = server._find_meshcore_sources(pipe)
    local = []
    pipe.on_packet(local.append)
    client = server._build_upstream(cfg, DeviceIdentity(device_id="lab"), pipe)
    assert source._public_log_callback == client.offer_log
    assert client._settings is cfg and client._crypto is pipe._crypto
    pipe._crypto.add_channel_key("lab-private", PRIVATE_B64)
    client._connection = SimpleNamespace(send=AsyncMock())
    client._running = client._connected = True
    session = SimpleNamespace(active=lambda: True)
    with patch("src.api.upstream_client.time", return_value=SENT):
        for raw in (wire(), wire(body=b"hidden", key=PRIVATE)):
            pkt = native(pipe._crypto, raw)
            pkt.signal.rssi, pkt.signal.snr = -90, 4.25
            for callback in pipe._on_packet_callbacks:
                callback(pkt)
        source._public_log_callback(session, FLOOD)
        await client._flush_buffer()
    assert len(local) == 2
    events = [json.loads(c.args[0]) for c in client._connection.send.await_args_list]
    assert [e["public_evidence"]["schema"] for e in events] == [4, 3]
    assert events[0]["public_evidence"]["signal"] == {"rssi": -90, "snr": 4.25}
    assert all(set(e) == {"type", "device_id", "timestamp", "public_evidence"} for e in events)
    await client.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [None, ""])
async def test_late_usb_discovery_and_reconnect_bind_only_fresh_public_logs(
    tmp_path, monkeypatch, configured,
):
    """Drive actual SDK framing, handshake and RC discovery with no physical I/O."""
    from meshcore import serial_cx
    from src.capture import meshcore_usb_detect as detect, meshcore_usb_source as usb

    cfg = config()
    cfg.storage.database_path = str(tmp_path / "late.db")
    cfg.capture.meshcore_usb.auto_detect = True
    cfg.capture.meshcore_usb.serial_port = configured
    pipe = server._build_pipeline(cfg)
    source, = server._find_meshcore_sources(pipe)
    client = server._build_upstream(cfg, DeviceIdentity(device_id="lab"), pipe)
    client._connection = SimpleNamespace(send=AsyncMock())
    client._running = client._connected = True
    ports, protocols, commands = [], [], []
    replies = {
        1: (bytes([5, 1, 10, 20]) + bytes(range(32)) + bytes(12)
            + struct.pack("<IIBB", 900000, 62500, 7, 5) + b"lab"),
        22: bytes([13, 3, 10, 8]) + bytes(76),
        10: bytes([10]),
    }

    async def connect(loop, factory, port, **kwargs):
        assert port == PORT
        proto = factory()
        protocols.append(proto)
        serial = SimpleNamespace(port=port, is_open=True)

        def write(frame):
            command = frame[3]
            commands.append(command)
            reply = framed(replies[command])
            loop.call_soon(proto.data_received, reply[:2])
            loop.call_soon(proto.data_received, reply[2:])

        transport = SimpleNamespace(
            serial=serial, write=write, is_closing=lambda: not serial.is_open,
            close=lambda: setattr(serial, "is_open", False),
        )
        proto.connection_made(transport)
        return transport, proto

    monkeypatch.setattr("serial.tools.list_ports.comports", lambda: [])
    monkeypatch.setattr("serial.Serial.open", lambda *_: pytest.fail("physical port"))
    monkeypatch.setattr(serial_cx.serial_asyncio, "create_serial_connection", connect)
    monkeypatch.setattr(detect, "find_serial_candidates", lambda *_: ports[:])
    monkeypatch.setattr(usb, "_RECONNECT_BASE_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(usb.time, "time", lambda: SENT - 1)
    monkeypatch.setattr("src.api.upstream_client.time", lambda: SENT)
    try:
        await source.start()
        assert source.late_attach and not protocols and source._public_session is None
        ports.append(PORT)
        await asyncio.wait_for(asyncio.shield(source._reconnect_task), 3)
        first, = protocols
        prior = source._public_session
        assert prior.active() and commands == [1, 22, 10]
        await source.start()
        assert source._public_session is prior
        first.data_received(framed(FLOOD) + framed(FLOOD)[:10])
        assert client.buffer_size == 1
        source._trigger_reconnect("synthetic timeout")
        assert not prior.active()
        await asyncio.wait_for(asyncio.shield(source._reconnect_task), 3)
        _, current = protocols
        assert commands == [1, 22, 10] * 2
        assert source._public_session is not prior and source._public_session.active()
        first.data_received(framed(FLOOD)[10:] + framed(FLOOD))
        group = FLOOD[:3] + b"\x15" + FLOOD[4:]
        for rejected in (DIRECT, SCOPED, EXPORT, group):
            current.data_received(framed(rejected))
        await client._flush_buffer()
        client._connection.send.assert_not_awaited()
        current.data_received(framed(FLOOD))
        await client._flush_buffer()
        client._connection.send.assert_awaited_once()
        sent = json.loads(client._connection.send.await_args.args[0])
        assert sent["public_evidence"] == {
            "schema": 3, "protocol": "meshcore",
            "receive_log": base64.b64encode(FLOOD).decode("ascii"),
        }
        await asyncio.sleep(0)
    finally:
        await source.stop()
        await client.stop()
    assert source._public_session is None


@pytest.mark.parametrize("disabled", [False, "false", 1, None])
@pytest.mark.asyncio
async def test_rc_startup_skips_public_inputs_without_explicit_enable(disabled, tmp_path):
    cfg = config()
    cfg.storage.database_path = str(tmp_path / "test.db")
    cfg.upstream.enabled = disabled
    pipe = server._build_pipeline(cfg)
    source, = server._find_meshcore_sources(pipe)
    client = server._build_upstream(cfg, DeviceIdentity(device_id="lab"), pipe)
    assert source._public_log_callback is None
    await client.start()
    assert client._task is None
    assert client.buffer_size == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_service_lifespan_installs_public_hooks_before_capture(tmp_path, monkeypatch, legacy):
    """Exercise the real dashboard factory with no serial device or external I/O."""
    from pathlib import Path

    from fastapi.testclient import TestClient

    from scripts.provision_config import (
        generate_device_id, generate_local_config, write_config_to_rootfs,
    )
    from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
    from src.config import load_config
    from tests.auth_test_helpers import override_as_admin

    if legacy:
        expected_id = generate_device_id()
        local = write_config_to_rootfs(
            tmp_path, generate_local_config("Legacy", "synthetic", 0, 0), expected_id,
        )
        original = local.read_bytes()
        cfg = load_config(str(local))
        cfg.capture.sources = ["meshcore_usb"]
    else:
        local = tmp_path / "local.yaml"
        cfg = config()
        expected_id = cfg.device.device_id
    cfg.capture.meshcore_usb.auto_detect = True
    cfg.transmit.enabled = False
    cfg.storage.database_path = str(tmp_path / "lab.db")
    cfg.dashboard.static_dir = str(Path(__file__).resolve().parents[1] / "frontend")
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(local))
    seen = []

    async def no_port(source):
        # Called from source.start(). The legacy startup created the uploader
        # only after pipeline.start(), so it could never attach this early.
        seen.append(source._public_log_callback)
        return None

    async def wait_for_close():
        await asyncio.Event().wait()

    ws = SimpleNamespace(send=AsyncMock(), recv=wait_for_close)
    with (
        patch.object(server, "validate_activation") as activation,
        patch.object(MeshcoreUsbCaptureSource, "_resolve_port", no_port),
        patch("src.api.upstream_client._DirectConnection") as connection,
    ):
        connection.return_value.__aenter__.return_value = ws
        app = server.create_app(cfg)
        override_as_admin(app)
        with TestClient(app) as dashboard:
            activation.assert_called_once_with(cfg)
            assert dashboard.get("/").status_code == 200
            assert dashboard.get("/api/config").json()["upstream"]["auth_token_set"]
            uplink = server.upstream
            assert seen == [uplink.offer_log]
            assert uplink._settings is cfg and uplink._crypto is server.pipeline._crypto
            assert server.pipeline._on_packet_callbacks.count(uplink.send_packet) == 1
            assert uplink.is_connected
            ws.send.assert_awaited_once()
            registration = json.loads(ws.send.await_args.args[0])
            assert set(registration) == {"type", "device", "timestamp"}
            assert registration["device"] == {"device_id": expected_id}
            assert uplink._build_auth_headers()["X-Device-Id"] == expected_id
        assert not uplink.is_connected and uplink._task is None
    if legacy:
        assert local.read_bytes() == original


@pytest.mark.parametrize("entered", ["", "replacement"])
def test_setup_preserves_existing_opt_out(entered):
    saved = {"upstream": {"auth_token": "saved", "enabled": False, "url": "wss://custom.invalid"}}
    changes = {}
    with (
        patch.object(setup_wizard, "_prompt", return_value=entered),
        patch("src.activation.verify_license_key", return_value=True),
    ):
        setup_wizard._step_api_key(changes, saved)
    assert setup_wizard._deep_merge(saved, changes)["upstream"] == {
        **saved["upstream"], "auth_token": entered or "saved",
    }
