"""Regression tests for malformed Meshtastic channel keys at startup (#186)."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import server as server_module
from src.api.channel_hash_resolver import ChannelHashResolver
from src.api.routes import config_routes as config_module
from src.api.routes import messages as messages_module
from src.config import AppConfig, load_config
from src.coordinator import PipelineCoordinator
from src.decode.crypto_service import CryptoService
from src.models.packet import Packet, PacketType, Protocol
from src.transmit.meshtastic_builder import MeshtasticPacketBuilder
from src.transmit.tx_service import BROADCAST_ADDR_MT, TxService
from tests.auth_test_helpers import override_as_admin

# Synthetic dummy keys only (never real secrets).
VALID_PRIVATE_KEY_B64 = "wLvS00jm+SlCkdkZ6DRZXvLoqoSgPT+3vh8zX+MJoyQ="
SECOND_PRIVATE_KEY_B64 = "1PG7OiApB1nwvP+rz05pAQ=="
VALID_MESHCORE_KEY_HEX = "f708715569f4ee34c273f8f32d32e0e8"
MALFORMED_PADDING_KEY = "AQ"
MALFORMED_DISTINCT_KEY = "bad-padding-secret-AQ"


def _write_config(
    path: Path,
    channel_keys: dict[str, str],
    *,
    db_path: Path | None = None,
    static_dir: Path | None = None,
    transmit_enabled: bool = False,
) -> str:
    data: dict = {
        "meshtastic": {
            "primary_channel_name": "LongFast",
            "default_key_b64": "AQ==",
            "channel_keys": channel_keys,
        },
        "capture": {
            "sources": [],
            "meshcore_usb": {"auto_detect": False},
        },
        "radio": {"spectral_scan_interval_seconds": 0},
        "relay": {"enabled": False},
        "mqtt": {"enabled": False},
        "upstream": {"enabled": False},
        "transmit": {
            "enabled": transmit_enabled,
            "node_id": 0x12345678,
            "nodeinfo": {"interval_minutes": 0},
            "telemetry": {"interval_minutes": 0},
            "position": {"interval_minutes": 0},
        },
    }
    if db_path is not None:
        data["storage"] = {"database_path": str(db_path)}
    if static_dir is not None:
        data["dashboard"] = {"static_dir": str(static_dir)}
    text = yaml.safe_dump(data, sort_keys=False)
    path.write_text(text, encoding="utf-8")
    return text


def _make_static_dir(base: Path) -> Path:
    static_dir = base / "static"
    auth_dir = static_dir / "auth"
    auth_dir.mkdir(parents=True)
    (static_dir / "index.html").write_text("<html>dashboard</html>", encoding="utf-8")
    (auth_dir / "login.html").write_text("<html>login</html>", encoding="utf-8")
    (auth_dir / "setup.html").write_text("<html>setup</html>", encoding="utf-8")
    return static_dir


def _reset_route_globals() -> None:
    config_module._config = None
    config_module._crypto = None
    config_module._tx_service = None
    config_module._channel_hash_resolver = None
    messages_module._config = None
    messages_module._tx_service = None
    messages_module._meshcore_tx = None


def test_setup_channel_keys_skips_malformed_entry_and_warns_without_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg_path = tmp_path / "local.yaml"
    original = _write_config(
        cfg_path,
        {
            "Example": MALFORMED_DISTINCT_KEY,
            "Control": VALID_PRIVATE_KEY_B64,
        },
    )
    cfg = load_config(str(cfg_path))
    coord = PipelineCoordinator(cfg)

    with caplog.at_level(logging.WARNING, logger="src.coordinator"):
        coord._setup_channel_keys()

    assert coord._crypto.get_channel_key("Example") is None
    assert coord._crypto.get_channel_key("Control") is not None
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "Example" in message
    assert "meshtastic.channel_keys.Example" in message
    assert MALFORMED_DISTINCT_KEY not in message
    assert VALID_PRIVATE_KEY_B64 not in message
    assert cfg_path.read_text(encoding="utf-8") == original

    resolver = ChannelHashResolver()
    resolver.rebuild(coord._crypto, "LongFast", cfg.meshtastic.channel_keys)
    control_hash = coord._crypto.compute_channel_hash(
        "Control", coord._crypto.get_channel_key("Control")
    )
    assert resolver.lookup(control_hash) == 2


def test_setup_channel_keys_handles_issue_dummy_padding_value(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg_path = tmp_path / "local.yaml"
    _write_config(
        cfg_path,
        {
            "Control": "AQ==",
            "Example": MALFORMED_PADDING_KEY,
        },
    )
    cfg = load_config(str(cfg_path))
    coord = PipelineCoordinator(cfg)

    with caplog.at_level(logging.WARNING, logger="src.coordinator"):
        coord._setup_channel_keys()

    assert coord._crypto.get_channel_key("Control") is not None
    assert coord._crypto.get_channel_key("Example") is None
    assert any("Example" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_malformed_channel_cannot_send_via_public_fallback_and_valid_channel_works() -> None:
    cfg = AppConfig()
    cfg.radio.frequency_mhz = 906.875
    cfg.meshtastic.primary_channel_name = "LongFast"
    cfg.meshtastic.default_key_b64 = "AQ=="
    cfg.meshtastic.channel_keys = {
        "Example": MALFORMED_DISTINCT_KEY,
        "Control": VALID_PRIVATE_KEY_B64,
    }
    cfg.transmit.enabled = True
    cfg.transmit.node_id = 0x12345678

    coord = PipelineCoordinator(cfg)
    coord._setup_channel_keys()

    wrapper = Mock()
    wrapper.send = Mock(return_value=0)
    wrapper.get_time_on_air = Mock(return_value=50)
    tx = TxService(
        wrapper=wrapper,
        crypto=coord._crypto,
        transmit_config=cfg.transmit,
        radio_config=cfg.radio,
        primary_channel_name=cfg.meshtastic.primary_channel_name,
        persist_derived_node_id=False,
        meshtastic_config=cfg.meshtastic,
    )

    bad_result = await tx.send_text(
        "should not transmit",
        BROADCAST_ADDR_MT,
        protocol="meshtastic",
        channel=1,
    )
    assert bad_result.success is False
    assert "Example" in bad_result.error
    assert MALFORMED_DISTINCT_KEY not in bad_result.error
    wrapper.send.assert_not_called()

    # Serial USB DM path must refuse the malformed channel before lookup or TX.
    serial_source = Mock()
    serial_source.name = "serial"
    serial_source.connected = True
    serial_source.resolve_channel_index = Mock(return_value=0)
    serial_source.send_text = Mock()
    with patch.object(
        tx, "_resolve_serial_send_source", AsyncMock(return_value=serial_source)
    ):
        dm_result = await tx.send_text(
            "should not transmit dm",
            0x11223344,
            protocol="meshtastic",
            channel=1,
        )
    assert dm_result.success is False
    assert "Example" in dm_result.error
    serial_source.resolve_channel_index.assert_not_called()
    serial_source.send_text.assert_not_called()

    # Valid private channel at index 2 must keep its own key and hash.
    good_result = await tx.send_text(
        "hello control",
        BROADCAST_ADDR_MT,
        protocol="meshtastic",
        channel=2,
    )
    assert good_result.success is True
    wrapper.send.assert_called_once()
    sent_pkt = wrapper.send.call_args.args[0]
    raw = bytes(sent_pkt.payload[: sent_pkt.size])
    control_key = coord._crypto.get_channel_key("Control")
    expected_hash = coord._crypto.compute_channel_hash("Control", control_key)
    assert raw[13] == expected_hash

    packet_id = int.from_bytes(raw[8:12], "little")
    source_id = int.from_bytes(raw[4:8], "little")
    decrypted_control = coord._crypto.decrypt_meshtastic(
        raw[16:], packet_id, source_id, key=control_key
    )
    decrypted_public = coord._crypto.decrypt_meshtastic(
        raw[16:], packet_id, source_id, key=coord._crypto.get_all_keys()[0]
    )
    assert decrypted_control is not None
    assert b"hello control" in decrypted_control
    assert decrypted_public is None or b"hello control" not in decrypted_public


@pytest.mark.asyncio
async def test_out_of_range_secondary_channel_refuses_fallback_without_meshtastic_config() -> None:
    crypto = CryptoService("AQ==")
    wrapper = Mock()
    wrapper.send = Mock(return_value=0)
    wrapper.get_time_on_air = Mock(return_value=50)
    tx = TxService(
        wrapper=wrapper,
        crypto=crypto,
        transmit_config=AppConfig().transmit,
        primary_channel_name="LongFast",
        persist_derived_node_id=False,
    )
    tx._config.enabled = True
    tx._builder = MeshtasticPacketBuilder(crypto)

    result = await tx.send_text(
        "must fail closed",
        BROADCAST_ADDR_MT,
        protocol="meshtastic",
        channel=1,
    )
    assert result.success is False
    wrapper.send.assert_not_called()


def test_dashboard_startup_availability_and_single_entry_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg_path = tmp_path / "local.yaml"
    db_path = tmp_path / "meshpoint.db"
    static_dir = _make_static_dir(tmp_path)
    original_yaml = _write_config(
        cfg_path,
        {
            "Example": MALFORMED_DISTINCT_KEY,
            "Control": VALID_PRIVATE_KEY_B64,
        },
        db_path=db_path,
        static_dir=static_dir,
        transmit_enabled=True,
    )
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(cfg_path))
    cfg = load_config(str(cfg_path))

    fake_wrapper = Mock()
    fake_wrapper.send = Mock(return_value=0)
    fake_wrapper.get_time_on_air = Mock(return_value=50)

    try:
        with (
            patch.object(server_module, "validate_activation"),
            patch.object(server_module, "warn_if_stale_so_files"),
            patch.object(
                server_module, "_get_concentrator_wrapper", return_value=fake_wrapper
            ),
            caplog.at_level(logging.WARNING),
        ):
            app = server_module.create_app(cfg)
            override_as_admin(app)
            with TestClient(app) as client:
                root_res = client.get("/", follow_redirects=False)
                assert root_res.status_code == 302
                assert root_res.headers["location"] == "/setup"

                ch_res = client.get("/api/messages/channels")
                assert ch_res.status_code == 200
                mt_channels = [
                    ch for ch in ch_res.json() if ch["protocol"] == "meshtastic"
                ]
                assert [(ch["channel"], ch["name"]) for ch in mt_channels] == [
                    (0, "LongFast"),
                    (2, "Control"),
                ]

                cfg_res = client.get("/api/config")
                assert cfg_res.status_code == 200
                cfg_channels = cfg_res.json()["channels"]
                example_row = next(
                    ch for ch in cfg_channels if ch["name"] == "Example"
                )
                assert example_row["hash"] == "--"

                bad_send = client.post(
                    "/api/messages/send",
                    json={
                        "text": "blocked send",
                        "destination": "broadcast",
                        "protocol": "meshtastic",
                        "channel": 1,
                    },
                )
                assert bad_send.status_code == 200
                assert bad_send.json()["success"] is False
                fake_wrapper.send.assert_not_called()

                log_text = "\n".join(rec.getMessage() for rec in caplog.records)
                assert "Example" in log_text
                assert MALFORMED_DISTINCT_KEY not in log_text
                assert VALID_PRIVATE_KEY_B64 not in log_text
                assert cfg_path.read_text(encoding="utf-8") == original_yaml

                # Fix only the malformed entry and confirm it loads and sends.
                update_res = client.put(
                    "/api/config/channels",
                    json={
                        "channels": [
                            {"index": 0, "name": "LongFast", "enabled": True},
                            {
                                "index": 1,
                                "name": "Example",
                                "psk_b64": "AQ==",
                                "enabled": True,
                            },
                            {
                                "index": 2,
                                "name": "Control",
                                "psk_b64": VALID_PRIVATE_KEY_B64,
                                "enabled": True,
                            },
                        ]
                    },
                )
                assert update_res.status_code == 200

                ch_after = client.get("/api/messages/channels")
                assert ch_after.status_code == 200
                mt_after = [
                    ch
                    for ch in ch_after.json()
                    if ch["protocol"] == "meshtastic"
                ]
                assert [(ch["channel"], ch["name"]) for ch in mt_after] == [
                    (0, "LongFast"),
                    (1, "Example"),
                    (2, "Control"),
                ]

                ok_send = client.post(
                    "/api/messages/send",
                    json={
                        "text": "recovered send",
                        "destination": "broadcast",
                        "protocol": "meshtastic",
                        "channel": 1,
                    },
                )
                assert ok_send.status_code == 200
                assert ok_send.json()["success"] is True
                fake_wrapper.send.assert_called_once()
    finally:
        _reset_route_globals()


def test_put_meshcore_channels_preserves_valid_meshtastic_keys_and_warns_without_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg_path = tmp_path / "local.yaml"
    _write_config(
        cfg_path,
        {
            "Example": MALFORMED_DISTINCT_KEY,
            "Control": VALID_PRIVATE_KEY_B64,
        },
    )
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(cfg_path))
    cfg = load_config(str(cfg_path))
    crypto = CryptoService(cfg.meshtastic.default_key_b64)
    crypto.add_channel_key("Control", VALID_PRIVATE_KEY_B64)
    resolver = ChannelHashResolver()

    app = FastAPI()
    app.include_router(config_module.router)
    override_as_admin(app)
    config_module.init_routes(
        config=cfg,
        crypto=crypto,
        channel_hash_resolver=resolver,
    )
    try:
        client = TestClient(app)
        with caplog.at_level(logging.WARNING, logger="src.api.routes.config_routes"):
            res = client.put(
                "/api/config/meshcore/channels",
                json={"channels": [{"name": "MeshOps", "key_hex": VALID_MESHCORE_KEY_HEX}]},
            )

        assert res.status_code == 200
        assert crypto.get_channel_key("Example") is None
        assert crypto.get_channel_key("Control") is not None
        assert crypto.get_channel_key("MeshOps") is not None

        control_hash = crypto.compute_channel_hash(
            "Control", crypto.get_channel_key("Control")
        )
        assert resolver.lookup(control_hash) == 2

        log_text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "Example" in log_text
        assert "meshtastic.channel_keys.Example" in log_text
        assert MALFORMED_DISTINCT_KEY not in log_text
        assert VALID_PRIVATE_KEY_B64 not in log_text
        assert VALID_MESHCORE_KEY_HEX not in log_text
    finally:
        _reset_route_globals()


def test_put_channels_rejects_invalid_base64_before_mutating_or_persisting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "local.yaml"
    original_yaml = _write_config(
        cfg_path,
        {
            "Example": MALFORMED_DISTINCT_KEY,
            "Control": VALID_PRIVATE_KEY_B64,
        },
    )
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(cfg_path))
    cfg = load_config(str(cfg_path))
    crypto = CryptoService(cfg.meshtastic.default_key_b64)
    crypto.add_channel_key("Control", VALID_PRIVATE_KEY_B64)
    resolver = ChannelHashResolver()
    resolver.rebuild(crypto, cfg.meshtastic.primary_channel_name, cfg.meshtastic.channel_keys)
    control_hash = crypto.compute_channel_hash(
        "Control", crypto.get_channel_key("Control")
    )

    app = FastAPI()
    app.include_router(config_module.router)
    override_as_admin(app)
    config_module.init_routes(
        config=cfg,
        crypto=crypto,
        channel_hash_resolver=resolver,
    )
    try:
        client = TestClient(app)
        res = client.put(
            "/api/config/channels",
            json={
                "channels": [
                    {"index": 0, "name": "RenamedPrimary", "enabled": True},
                    {
                        "index": 1,
                        "name": "Example",
                        "psk_b64": MALFORMED_DISTINCT_KEY,
                        "enabled": True,
                    },
                    {
                        "index": 2,
                        "name": "Control",
                        "psk_b64": VALID_PRIVATE_KEY_B64,
                        "enabled": True,
                    },
                ]
            },
        )

        assert res.status_code == 400
        detail = res.json()["detail"]
        assert "Example" in detail
        assert MALFORMED_DISTINCT_KEY not in detail
        assert cfg.meshtastic.primary_channel_name == "LongFast"
        assert cfg.meshtastic.channel_keys == {
            "Example": MALFORMED_DISTINCT_KEY,
            "Control": VALID_PRIVATE_KEY_B64,
        }
        assert cfg_path.read_text(encoding="utf-8") == original_yaml
        assert crypto.get_channel_key("Control") is not None
        assert resolver.lookup(control_hash) == 2
    finally:
        _reset_route_globals()


def test_put_channels_guards_crypto_add_errors_without_key_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg_path = tmp_path / "local.yaml"
    _write_config(cfg_path, {"Control": VALID_PRIVATE_KEY_B64})
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(cfg_path))
    cfg = load_config(str(cfg_path))
    crypto = CryptoService(cfg.meshtastic.default_key_b64)
    real_add = crypto.add_channel_key

    def _reject_example(name: str, key_b64: str) -> None:
        if name == "Example":
            raise ValueError("bad key payload")
        real_add(name, key_b64)

    crypto.add_channel_key = _reject_example
    resolver = ChannelHashResolver()

    app = FastAPI()
    app.include_router(config_module.router)
    override_as_admin(app)
    config_module.init_routes(
        config=cfg,
        crypto=crypto,
        channel_hash_resolver=resolver,
    )
    try:
        client = TestClient(app)
        with caplog.at_level(logging.WARNING, logger="src.api.routes.config_routes"):
            res = client.put(
                "/api/config/channels",
                json={
                    "channels": [
                        {"index": 0, "name": "LongFast", "enabled": True},
                        {
                            "index": 1,
                            "name": "Example",
                            "psk_b64": "AQ==",
                            "enabled": True,
                        },
                        {
                            "index": 2,
                            "name": "Control",
                            "psk_b64": VALID_PRIVATE_KEY_B64,
                            "enabled": True,
                        },
                    ]
                },
            )

        assert res.status_code == 200
        assert crypto.get_channel_key("Example") is None
        assert crypto.get_channel_key("Control") is not None
        control_hash = crypto.compute_channel_hash(
            "Control", crypto.get_channel_key("Control")
        )
        assert resolver.lookup(control_hash) == 2
        log_text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "Example" in log_text
        assert "AQ==" not in log_text
    finally:
        _reset_route_globals()


@pytest.mark.asyncio
async def test_keyed_inbound_routing_remaps_matched_channel_index_after_skipped_entry() -> None:
    cfg = AppConfig()
    cfg.radio.frequency_mhz = 906.875
    cfg.meshtastic.primary_channel_name = "LongFast"
    cfg.meshtastic.default_key_b64 = "AQ=="
    cfg.meshtastic.channel_keys = {
        "Example": MALFORMED_DISTINCT_KEY,
        "Control": VALID_PRIVATE_KEY_B64,
        "Ops": SECOND_PRIVATE_KEY_B64,
    }
    cfg.meshcore.channel_keys = {"MeshOps": VALID_MESHCORE_KEY_HEX}
    cfg.transmit.enabled = True
    cfg.transmit.node_id = 0x12345678

    coord = PipelineCoordinator(cfg)
    coord._setup_channel_keys()
    coord._node_repo = Mock()
    coord._node_repo._db = AsyncMock()
    coord._node_repo._db.fetch_one.return_value = None

    repo = SimpleNamespace(save_received=AsyncMock(return_value=(1, False)))
    name_resolver = SimpleNamespace(resolve=AsyncMock(return_value="Peer"))
    coroutines = []
    with (
        patch("src.api.message_name_resolver.MessageNameResolver", return_value=name_resolver),
        patch("src.api.server.ws_manager.broadcast", new=AsyncMock()),
    ):
        server_module._setup_message_interception(coord, repo, cfg)
        callback = coord._on_packet_callbacks[-1]

        # key_index 0 = primary default key, 1 = Control (cfg 2),
        # 2 = Ops (cfg 3), 3 = MeshOps (MeshCore only -> unmapped).
        cases = [
            (0, 0, "broadcast:meshtastic:keyed:0:0xfe"),
            (1, 2, "broadcast:meshtastic:keyed:2:0xfe"),
            (2, 3, "broadcast:meshtastic:keyed:3:0xfe"),
            (3, 0, "broadcast:meshtastic:unmapped:0xfe"),
        ]
        with patch("asyncio.get_running_loop") as loop:
            loop.return_value.create_task.side_effect = coroutines.append
            for idx, _expected_ch, _expected_node in cases:
                pkt = Packet(
                    packet_id=f"0000000{idx}",
                    source_id="aabbccdd",
                    destination_id="ffffffff",
                    protocol=Protocol.MESHTASTIC,
                    packet_type=PacketType.TEXT,
                    channel_hash=0xFE,
                    matched_channel_index=idx,
                    decoded_payload={"text": f"msg-{idx}"},
                )
                callback(pkt)
        for coro in coroutines:
            await coro

    recorded = [
        (call.kwargs["channel"], call.kwargs["node_id"])
        for call in repo.save_received.await_args_list
    ]
    assert recorded == [(exp_ch, exp_node) for _, exp_ch, exp_node in cases]

    # Replying with the recorded keyed channel index must encrypt with Ops's key.
    wrapper = Mock()
    wrapper.send = Mock(return_value=0)
    wrapper.get_time_on_air = Mock(return_value=50)
    tx = TxService(
        wrapper=wrapper,
        crypto=coord._crypto,
        transmit_config=cfg.transmit,
        radio_config=cfg.radio,
        primary_channel_name=cfg.meshtastic.primary_channel_name,
        persist_derived_node_id=False,
        meshtastic_config=cfg.meshtastic,
    )
    ops_ch = recorded[2][0]
    reply = await tx.send_text(
        "reply to ops",
        BROADCAST_ADDR_MT,
        protocol="meshtastic",
        channel=ops_ch,
        echo_hash=0xFE,
    )
    assert reply.success is True
    sent_pkt = wrapper.send.call_args.args[0]
    raw = bytes(sent_pkt.payload[: sent_pkt.size])
    assert raw[13] == 0xFE
    packet_id = int.from_bytes(raw[8:12], "little")
    source_id = int.from_bytes(raw[4:8], "little")
    ops_key = coord._crypto.get_channel_key("Ops")
    control_key = coord._crypto.get_channel_key("Control")
    decrypted_ops = coord._crypto.decrypt_meshtastic(
        raw[16:], packet_id, source_id, key=ops_key
    )
    decrypted_control = coord._crypto.decrypt_meshtastic(
        raw[16:], packet_id, source_id, key=control_key
    )
    assert decrypted_ops is not None and b"reply to ops" in decrypted_ops
    assert decrypted_control is None or b"reply to ops" not in decrypted_control
