"""No hardware access: allocation, persistence, provenance and fail-closed dispatch."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.config import (
    AppConfig,
    RadioConfig,
    TransmitConfig,
    load_config,
    save_additional_receive,
)
from src.radio.additional_receive import AdditionalReceive, build_receive_plan
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin, permits_packet_tx
from src.capture.concentrator_source import ConcentratorCaptureSource
from src.models.packet import Packet, PacketType, Protocol, RawCapture
from src.models.signal import SignalMetrics
from src.coordinator import PipelineCoordinator
from src.transmit.tx_service import TxService
from src.transmit.meshtastic_inbound_handler import MeshtasticInboundHandler
from src.relay.relay_manager import RelayManager
from src.relay.meshtastic_transmitter import MeshtasticTransmitter


def radio(region="US", frequency=906.875):
    return RadioConfig(region=region, frequency_mhz=frequency)


def network(id="slow", slot=27, **extra):
    return {
        "id": id,
        "label": id,
        "enabled": True,
        "preset": "LONG_SLOW",
        "tuning": {"kind": "slot", "slot": slot},
        **extra,
    }


def explicit(*networks):
    return {"version": 1, "mode": "explicit", "networks": list(networks)}


def packet(role="receive_only", kind=PacketType.TEXT):
    return Packet(
        "abc",
        "11111111",
        "22222222",
        Protocol.MESHTASTIC,
        kind,
        hop_limit=3,
        decrypted=True,
        want_ack=True,
        capture_source="concentrator",
        receive_origin=ReceiveOrigin(
            "rx", role, "test", ReceiveEpoch(), (906875000, 250, 11, 0x2B)
        ),
    )


def service():
    wrapper = MagicMock()
    wrapper.send.return_value = 0
    wrapper.get_time_on_air.return_value = 120
    return TxService(
        wrapper=wrapper,
        crypto=None,
        channel_plan=None,
        transmit_config=TransmitConfig(enabled=True),
        meshcore_tx=None,
        duty_tracker=None,
        radio_config=radio(),
        device_id="synthetic-test",
        persist_derived_node_id=False,
    )


@pytest.mark.parametrize(
    "region,center,slot,expected",
    [
        ("US", 906.875, 27, 905312500),
        ("US", 906.875, 6, 902687500),
        ("EU_868", 869.525, 1, 869462500),
        ("EU_868", 869.525, 2, 869587500),
        ("ANZ", 916.0, 6, 915687500),
        ("IN", 865.4625, 6, 865687500),
    ],
)
def test_standard_slots_preserve_main(region, center, slot, expected):
    r = radio(region, center)
    baseline, _ = build_receive_plan(r, {})
    plan, rows = build_receive_plan(r, explicit(network(slot=slot)))
    assert rows[0]["frequency_hz"] == expected
    assert plan.single_sf_channel == baseline.single_sf_channel
    assert plan.radio_0_freq_hz == baseline.radio_0_freq_hz
    assert r == radio(region, center)
    plan.validate_rf_mapping()


def test_us_both_defaults_rejected_eu_both_fit():
    with pytest.raises(ValueError, match="cannot fit"):
        build_receive_plan(radio(), explicit(network(), network("mod", 6)))
    plan, rows = build_receive_plan(
        radio("EU_868", 869.525), explicit(network(slot=1), network("mod", 2))
    )
    assert len(rows) == 2
    assert {r["rf_chain"] for r in rows} == {0}
    assert plan.single_sf_channel.bandwidth_khz == 250


@pytest.mark.parametrize(
    "settings",
    [
        {"mode": "explicit", "allow_transmit": True},
        explicit(network(enabled="yes")),
        explicit(network(slot=True)),
        explicit(
            network(tuning={"kind": "slot", "slot": 2, "frequency_hz": 905312500})
        ),
        explicit(network(preset="LONG_FAST")),
        {"version": 2},
        explicit(network(), network()),
        explicit(*[network(str(i), i + 1) for i in range(9)]),
    ],
)
def test_strict_schema(settings):
    with pytest.raises(ValidationError):
        AdditionalReceive.model_validate(settings)


@pytest.mark.parametrize(
    "nets",
    [
        [network(slot=209)],
        [network(tuning={"kind": "frequency", "frequency_hz": 902000000})],
        [network(), network("duplicate")],
    ],
)
def test_bad_frequencies_never_allocate(nets):
    with pytest.raises(ValueError):
        build_receive_plan(radio(), explicit(*nets))


def test_empty_explicit_disables_only_additional_receivers():
    base, _ = build_receive_plan(radio(), {})
    plan, rows = build_receive_plan(radio(), explicit())
    assert not rows and not plan.multi_sf_channels
    assert plan.single_sf_channel == base.single_sf_channel
    assert plan.radio_0_freq_hz == base.radio_0_freq_hz


def test_save_reload_and_restart_plan_preserve_keys(tmp_path, monkeypatch):
    path = tmp_path / "local.yaml"
    path.write_text(
        'radio:\n  region: US\n  frequency_mhz: 906.875\nmeshtastic:\n  channel_keys:\n    dummy: "bad"\ntransmit:\n  enabled: true\n'
    )
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    save_additional_receive(explicit(network()))
    first = load_config(str(path))
    second = load_config(str(path))
    assert first.meshtastic.channel_keys == {"dummy": "bad"}
    assert first.transmit.enabled
    assert first.radio == second.radio
    a = ConcentratorCaptureSource(
        radio_config=first.radio, additional_receive=first.additional_receive
    )
    b = ConcentratorCaptureSource(
        radio_config=second.radio, additional_receive=second.additional_receive
    )
    assert a._channel_plan == b._channel_plan
    assert a._receive_revision == b._receive_revision


def test_atomic_save_failure_keeps_previous_file(tmp_path, monkeypatch):
    path = tmp_path / "local.yaml"
    path.write_text("radio: {frequency_mhz: 906.875}\n")
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    old = path.read_bytes()
    with (
        patch("os.replace", side_effect=PermissionError("test")),
        pytest.raises(OSError),
    ):
        save_additional_receive(explicit(network()))
    assert path.read_bytes() == old
    assert not list(tmp_path.glob(".receive-*"))


@pytest.fixture
def api(monkeypatch):
    from src.api.routes import config_routes as routes
    from src.api.auth.dependencies import require_admin

    cfg = AppConfig(radio=radio())
    monkeypatch.setattr(routes, "_config", cfg)
    monkeypatch.setattr(
        routes, "_receive_status_provider", lambda: {"revision": "old", "running": True}
    )
    monkeypatch.setattr(routes, "_is_node_platform", lambda: False)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(subject="test")
    return TestClient(app), routes, cfg


def test_api_preview_save_and_active_plan(api, monkeypatch):
    client, routes, cfg = api
    save = MagicMock()
    monkeypatch.setattr(routes, "save_additional_receive", save)
    url = "/api/config/additional-receive"
    assert client.post(url + "/preview", json=explicit(network())).status_code == 200
    save.assert_not_called()
    result = client.put(url, json=explicit(network()))
    assert result.status_code == 200 and result.json()["restart_required"]
    assert cfg.radio == radio()
    data = client.get(url).json()
    assert data["active"]["revision"] == "old" and data["restart_required"]
    assert data["listeners"][0]["frequency_hz"] == 905312500
    assert (
        client.put(url, json=explicit(network(), network("mod", 6))).status_code == 422
    )
    assert save.call_count == 1


def test_api_failed_save_keeps_memory(api, monkeypatch):
    client, routes, cfg = api
    monkeypatch.setattr(
        routes, "save_additional_receive", MagicMock(side_effect=OSError())
    )
    assert (
        client.put(
            "/api/config/additional-receive", json=explicit(network())
        ).status_code
        == 500
    )
    assert cfg.additional_receive == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [PacketType.TEXT, PacketType.TRACEROUTE, PacketType.NODEINFO, PacketType.TELEMETRY],
)
async def test_receive_only_handler_and_direct_tx_denied(kind):
    p = packet(kind=kind)
    tx = service()
    await MeshtasticInboundHandler(tx, 0x22222222).handle(p)
    for method in [
        tx.send_routing_ack,
        tx.send_traceroute_reply,
        tx.send_telemetry_reply,
    ]:
        assert not (await method(p)).success
    assert not (await tx.send_raw_relay(bytes(24), original=p)).success
    assert not (await tx.send_raw_relay(bytes(24))).success
    tx._wrapper.send.assert_not_called()


def test_unknown_concentrator_fails_closed():
    p = packet()
    p.receive_origin = None
    assert not permits_packet_tx(p)


@pytest.mark.asyncio
async def test_receive_only_cannot_poison_relay_dedup_or_serial_send():
    relay = RelayManager(enabled=True)
    p = packet()
    p.destination_id = "ffffffff"
    assert relay.evaluate(p).reason == "receive_only_network"
    p.receive_origin = ReceiveOrigin("main", "main", "test", ReceiveEpoch())
    assert relay.evaluate(p).should_relay
    legacy = MeshtasticTransmitter(SimpleNamespace(serial_port="", serial_baud=115200))
    legacy._connected = True
    legacy._interface = MagicMock()
    p.receive_origin = ReceiveOrigin("extra", "receive_only", "test", ReceiveEpoch())
    legacy.transmit(p)
    legacy._send_meshtastic(p)
    legacy._interface.sendData.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        PacketType.TEXT,
        PacketType.TRACEROUTE,
        PacketType.NODEINFO,
        PacketType.TELEMETRY,
        PacketType.ROUTING,
    ],
)
async def test_pipeline_isolates_storage_callbacks_and_exports_before_side_effects(
    kind,
):
    coord = PipelineCoordinator.__new__(PipelineCoordinator)
    coord._router = MagicMock()
    p = packet(kind=kind)
    coord._router.decode.return_value = p
    coord._store_packet = AsyncMock()
    coord._notify_callbacks = MagicMock()
    coord._relay = SimpleNamespace(process_packet=AsyncMock())
    coord._publish_mqtt = MagicMock()
    coord._record_stats = MagicMock()
    raw = RawCapture(
        b"dummy",
        SignalMetrics(906.875, 11, 250),
        "concentrator",
        receive_origin=p.receive_origin,
    )
    await coord._process_capture(raw)
    coord._router.decode.assert_not_called()
    coord._store_packet.assert_not_called()
    coord._notify_callbacks.assert_not_called()
    coord._relay.process_packet.assert_not_called()
    coord._publish_mqtt.assert_not_called()
    raw.receive_origin = ReceiveOrigin("main", "main", "test", ReceiveEpoch())
    await coord._process_capture(raw)
    coord._store_packet.assert_awaited_once()
    coord._notify_callbacks.assert_called_once()
    coord._relay.process_packet.assert_awaited_once()
    coord._publish_mqtt.assert_called_once()


@pytest.mark.asyncio
async def test_stale_queued_reply_is_rejected_but_manual_main_send_works():
    tx = service()
    p = packet("main")
    await tx._native_tx_lock.acquire()
    task = asyncio.create_task(tx._send_native(object(), 120, trigger=p))
    await asyncio.sleep(0)
    p.receive_origin.epoch.active = False
    tx._native_tx_lock.release()
    assert await task == -3
    tx._wrapper.send.assert_not_called()
    assert await tx._send_native(object(), 120) == 0
    tx._wrapper.send.assert_called_once()


@pytest.mark.asyncio
async def test_start_restart_and_fallback_preserve_main_service():
    source = ConcentratorCaptureSource(
        radio_config=radio(), additional_receive=explicit(network())
    )
    source._wrapper = MagicMock()
    main = deepcopy(source._channel_plan.single_sf_channel)
    await source.start()
    old = source._receive_epoch
    await source.restart_pipeline()
    assert not old.active and source._receive_epoch.active
    assert source._channel_plan.single_sf_channel == main
    await source.stop()
    assert not source._receive_epoch.active
    source._wrapper.start.side_effect = [RuntimeError("synthetic failure"), None]
    await source.start()
    assert source._running and not source._channel_plan.multi_sf_channels
    assert source._channel_plan.single_sf_channel == main
    assert source.receive_status()["error"]


def test_capture_classifies_by_if_frequency_and_modulation():
    source = ConcentratorCaptureSource(
        radio_config=radio(), additional_receive=explicit(network())
    )
    source._receive_epoch = ReceiveEpoch()
    p = SimpleNamespace(if_chain=8, frequency_hz=906875000)
    signal = SignalMetrics(
        frequency_mhz=906.875, bandwidth_khz=250, spreading_factor=11
    )
    assert source._receive_origin(p, signal).role == "main"
    p.if_chain = 0
    p.frequency_hz = 905312500
    signal.bandwidth_khz = 125
    assert source._receive_origin(p, signal).role == "receive_only"
    p.frequency_hz += 125000
    assert source._receive_origin(p, signal).role == "unknown"
    assert source.receive_status()["listeners"][0]["packets"] == 1


@pytest.mark.asyncio
async def test_changed_main_settings_reject_old_capture():
    tx = service()
    p = packet("main")
    tx._radio_config.frequency_mhz = 907.125
    assert not (await tx.send_routing_ack(p)).success
    assert await tx._send_native(object(), 120, trigger=p) == -3
    tx._wrapper.send.assert_not_called()


def test_api_requires_admin():
    from src.api.routes import config_routes as routes

    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    for method, url in [
        ("get", "/api/config/additional-receive"),
        ("post", "/api/config/additional-receive/preview"),
        ("put", "/api/config/additional-receive"),
    ]:
        response = getattr(client, method)(
            url, **({"json": explicit()} if method != "get" else {})
        )
        assert response.status_code in (401, 403)


@pytest.mark.asyncio
async def test_passive_flood_cannot_fill_main_queue():
    from src.capture.capture_coordinator import CaptureCoordinator

    coord = CaptureCoordinator(max_queue_size=1)
    coord._running = True

    async def captures():
        for _ in range(20):
            yield RawCapture(
                b"extra",
                SignalMetrics(905.3125, 12, 125),
                "concentrator",
                receive_origin=packet().receive_origin,
            )
        yield RawCapture(
            b"main",
            SignalMetrics(906.875, 11, 250),
            "concentrator",
            receive_origin=packet("main").receive_origin,
        )

    await coord._run_source(SimpleNamespace(packets=captures, name="concentrator"))
    assert coord.queue_size == 1
    assert (await coord._queue.get()).payload == b"main"


@pytest.mark.asyncio
async def test_tx_enabled_start_admits_main_capture_but_isolates_extra():
    from src.api.server import _inject_tx_gain_into_source
    from src.capture.capture_coordinator import CaptureCoordinator
    from src.hal.sx1302_wrapper import ConcentratorPacket, BW_125KHZ, BW_250KHZ

    source = ConcentratorCaptureSource(
        radio_config=radio(), additional_receive=explicit(network())
    )
    source._wrapper = MagicMock()
    capture = CaptureCoordinator()
    capture._sources = [source]
    _inject_tx_gain_into_source(SimpleNamespace(capture_coordinator=capture))
    await source.start()
    source._wrapper.receive.return_value = [
        ConcentratorPacket(b"extra", 905312500, -60, 5, 12, BW_125KHZ, 1, True, 0, 0),
        ConcentratorPacket(b"main", 906875000, -60, 5, 11, BW_250KHZ, 1, True, 0, 8),
    ]
    stream = source.packets()
    extra, main = await anext(stream), await anext(stream)
    await stream.aclose()
    assert permits_packet_tx(main), "TX startup must activate the receive epoch"
    assert not permits_packet_tx(extra)

    async def captures():
        yield extra
        yield main

    capture._running = True
    await capture._run_source(SimpleNamespace(packets=captures, name="concentrator"))
    assert capture.queue_size == 1
    queued = await capture._queue.get()
    pipeline = PipelineCoordinator.__new__(PipelineCoordinator)
    pipeline._router = MagicMock()
    pipeline._router.decode.return_value = packet("main")
    pipeline._store_packet = AsyncMock()
    pipeline._notify_callbacks = MagicMock()
    pipeline._relay = SimpleNamespace(process_packet=AsyncMock())
    pipeline._publish_mqtt = MagicMock()
    pipeline._record_stats = MagicMock()
    await pipeline._process_capture(queued)
    pipeline._store_packet.assert_awaited_once()
    await source.restart_pipeline()
    assert not permits_packet_tx(main)
    stream = source.packets()
    await anext(stream)
    restarted_main = await anext(stream)
    assert permits_packet_tx(restarted_main)
    await stream.aclose()
    await source.stop()
    assert not permits_packet_tx(restarted_main)


@pytest.mark.asyncio
@pytest.mark.parametrize("late_reset", [False, True])
async def test_tx_start_preserves_receive_fallback_and_reset_order(monkeypatch, late_reset):
    from src.api.server import _inject_tx_gain_into_source, RAK2287_TX_GAIN_LUT

    monkeypatch.setenv("CONCENTRATOR_LATE_RESET", "1" if late_reset else "0")
    source = ConcentratorCaptureSource(
        radio_config=radio(), additional_receive=explicit(network())
    )
    source._wrapper = MagicMock()
    source._wrapper.start.side_effect = [RuntimeError("synthetic startup failure"), None]
    coord = SimpleNamespace(capture_coordinator=SimpleNamespace(_sources=[source]))
    _inject_tx_gain_into_source(coord)
    await source.start()
    assert source._receive_epoch.active and source.is_running
    assert source.receive_status()["error"]
    assert not source._channel_plan.multi_sf_channels
    assert source._wrapper.configure_tx_gain.call_count == 2
    source._wrapper.configure_tx_gain.assert_called_with(0, RAK2287_TX_GAIN_LUT)
    calls = [c[0] for c in source._wrapper.mock_calls]
    expected = (["load", "configure", "configure_tx_gain", "reset", "start"]
                if late_reset else ["load", "reset", "configure", "configure_tx_gain", "start"])
    assert calls[:5] == expected
    assert calls[5:] == ["stop", *expected, "set_syncword"]
    await source.stop()
