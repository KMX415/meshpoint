"""Optional service lifecycle and two synthetic endpoints, with only the RF hardware replaced."""
import asyncio
import base64
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.auth import dependencies as auth
from src.api.auth.jwt_session import JwtSessionService
from src.api.routes import plugin_routes
from src.config import AppConfig
from src.coordinator import PipelineCoordinator
from src.models.packet import RawCapture
from src.models.signal import SignalMetrics
from src.plugins.runtime import PluginRuntime
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin
from src.transmit.duty_cycle import DutyCycleTracker
from src.transmit.tx_service import TxService

SERVICE = """
from fastapi import APIRouter
router = APIRouter()

@router.get("/api/fixture/inbox")
def inbox():
    return {"admin": True}

class Service:
    def __init__(self, ctx):
        self.radio = ctx.private_app
    async def start(self):
        pass
    async def stop(self):
        pass

def register(reg):
    reg.inbox = []
    def receive(data, **meta):
        reg.inbox.append((data, meta))
    reg.add_payload_handler(256, b"Q", receive)
    reg.add_router(router)
    reg.add_service("sample", Service)
"""
BODY = b"Q\x00\xff" + bytes(range(197))
PEER = 0x12341234
LOCAL = 0x12345678


def install(root, name="sample", code=SERVICE):
    plugin = root / name
    (plugin / "backend").mkdir(parents=True)
    (plugin / "plugin.toml").write_text(
        f'name="{name}"\nversion="1"\nmeshpoint_api=1\nprovides=["service","routes"]\n',
        encoding="utf-8",
    )
    (plugin / "backend" / "__init__.py").write_text(code, encoding="utf-8")


async def endpoint(root, node=LOCAL, *, tx_enabled=True, code=SERVICE, channel=1,
                   channel_name="private", platform="gateway"):
    install(root, code=code)
    cfg = AppConfig()
    cfg.storage.database_path = ":memory:"
    cfg.transmit.enabled = tx_enabled
    cfg.transmit.node_id = node
    cfg.device.platform = platform
    cfg.radio.frequency_mhz = 906.875
    cfg.plugins["sample"] = {"enabled": True, "channel": channel}
    if channel_name is not None:
        cfg.plugins["sample"]["channel_name"] = channel_name
    pipeline = PipelineCoordinator(cfg)
    pipeline._crypto.add_channel_key("private", base64.b64encode(bytes(range(16))).decode())
    pipeline._store_packet = AsyncMock()
    pipeline._notify_callbacks = Mock()
    pipeline._publish_mqtt = Mock()
    pipeline._relay.process_packet = AsyncMock()
    wire = []

    def send(packet, *, before_submit):
        if not before_submit(25):
            return -1
        wire.append(bytes(packet.payload[:packet.size]))
        return 0

    wrapper = SimpleNamespace(_started=True, _generation=1, send=send)
    source = SimpleNamespace(name="concentrator", _wrapper=wrapper, _receive_epoch=ReceiveEpoch())
    pipeline.capture_coordinator._sources.append(source)
    duty = DutyCycleTracker(max_duty_percent=1)
    tx = TxService(wrapper=wrapper, transmit_config=cfg.transmit, radio_config=cfg.radio,
                   crypto=pipeline._crypto, duty_tracker=duty, persist_derived_node_id=False)
    runtime = PluginRuntime(root, cfg)
    runtime.discover()
    api = FastAPI()
    runtime.mount(api)
    await runtime.start(pipeline, None, tx_service=tx if tx_enabled else None)
    state = runtime.states["sample"]
    app = runtime.live[0][1].radio if runtime.live else None
    return SimpleNamespace(runtime=runtime, state=state, cfg=cfg, app=app, tx=tx, wire=wire,
                           source=source, duty=duty, api=api, pipeline=pipeline)


def capture(receiver, frame):
    origin = ReceiveOrigin("main", "main", "test", receiver.source._receive_epoch,
                           (906875000, 250, 11, 0x2B))
    return RawCapture(frame, SignalMetrics(906.875, 11, 250, -65, 4.5),
                      "concentrator", if_chain=8, receive_origin=origin)


@pytest.mark.asyncio
async def test_two_services_exchange_binary_frames_and_share_live_budget(tmp_path):
    a = await endpoint(tmp_path / "a")
    b = await endpoint(tmp_path / "b", PEER)
    try:
        for sender, receiver in ((a, b), (b, a)):
            assert await asyncio.to_thread(sender.app.remaining_budget_ms) == 36000
            result = await sender.app.send(BODY, dest=receiver.app.node_id, channel=1, hop_limit=0)
            assert result.success and result.status == "completed"
            assert sender.app.remaining_budget_ms() == 35975
            packet = capture(receiver, sender.wire.pop())
            for _ in range(2):
                await receiver.pipeline._process_capture(packet)
            await asyncio.sleep(0)
            assert receiver.state.registration.inbox == [
                (BODY, dict(from_id=sender.app.node_id, to_id=receiver.app.node_id,
                            channel=1, packet_id=result.packet_id, rssi=-65, snr=4.5))
            ]
            receiver.pipeline._store_packet.assert_not_awaited()
            receiver.pipeline._notify_callbacks.assert_not_called()
            receiver.pipeline._publish_mqtt.assert_not_called()
            receiver.pipeline._relay.process_packet.assert_not_awaited()
            assert not receiver.wire
        a.duty.record_tx(3600)
        a.duty.max_duty_percent = 0.1
        assert a.app.remaining_budget_ms() == 0
        denied = await a.app.send(BODY, PEER, 1)
        assert denied.status == "rejected" and "duty" in denied.error.lower()
        assert not a.wire
        a.duty.max_duty_percent = 1
        assert a.app.remaining_budget_ms() == 32375
    finally:
        await a.runtime.stop()
        await b.runtime.stop()


@pytest.mark.asyncio
async def test_receive_only_service_and_wrong_channel_or_prefix(tmp_path):
    a = await endpoint(tmp_path / "a")
    b = await endpoint(tmp_path / "b", PEER, tx_enabled=False)
    assert b.app.remaining_budget_ms() == 0
    assert (await b.app.send(BODY, LOCAL, 1)).status == "rejected"
    for data, channel in [(BODY, 0), (b"Zother", 1), (BODY, True)]:
        assert (await a.app.send(data, PEER, channel)).status == "rejected"
    assert not a.wire
    for data, channel in [(BODY, 0), (b"Zother", 1), (BODY, 1)]:
        result = await a.tx.send_private_app(data, PEER, channel, permitted=lambda: True)
        assert result.success
        await b.pipeline._process_capture(capture(b, a.wire.pop()))
    await asyncio.sleep(0)
    assert [item[0] for item in b.state.registration.inbox] == [BODY]
    assert not b.wire
    await a.runtime.stop()
    await b.runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["stop", "disabled", "radio", "identity", "channel", "key", "epoch"])
async def test_revoke_queued_work_before_delivery_and_tx(tmp_path, change):
    a = await endpoint(tmp_path / "a")
    b = await endpoint(tmp_path / "b", PEER)
    await a.app.send(BODY, PEER, 1)
    async with b.tx._native_tx_lock:
        pending = asyncio.create_task(b.app.send(BODY, LOCAL, 1))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await b.pipeline._process_capture(capture(b, a.wire.pop()))
        if change == "stop":
            await b.runtime.stop()
            assert b.pipeline.private_app_rx is None
        elif change == "disabled":
            b.cfg.plugins["sample"]["enabled"] = False
        elif change == "radio":
            b.cfg.radio.frequency_mhz += 0.25
        elif change == "identity":
            b.pipeline.set_gateway_node_id(0x87654321)
        elif change == "channel":
            b.cfg.plugins["sample"]["channel"] = 0
        elif change == "key":
            b.pipeline._crypto.add_channel_key("private", base64.b64encode(bytes(range(1, 17))).decode())
        else:
            b.source._receive_epoch.active = False
            b.source._receive_epoch = ReceiveEpoch()
    assert (await pending).status == "rejected"
    assert b.app.remaining_budget_ms() == 0
    assert not b.state.registration.inbox and not b.wire
    await a.runtime.stop()
    await b.runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [False, -1, 8, "1"])
async def test_no_silent_channel_coercion(tmp_path, channel):
    endpoint_ = await endpoint(tmp_path, channel=channel)
    assert endpoint_.state.status == "failed"
    assert endpoint_.pipeline.private_app_rx is None


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [
    '1, b"Q", receive', '256, b"", receive', '256, "Q", receive', '256, b"Q", None',
    '256, b"Q", receive)\n    reg.add_payload_handler(256, b"QX", receive',
])
async def test_invalid_registration_never_activates(tmp_path, replacement):
    e = await endpoint(tmp_path, code=SERVICE.replace('256, b"Q", receive', replacement))
    assert e.state.status == "failed" and e.state.registration is None
    assert e.pipeline.private_app_rx is None


@pytest.mark.asyncio
async def test_start_failure_and_unsupported_platform(tmp_path):
    failed = await endpoint(tmp_path / "failed", code=SERVICE.replace(
        "async def start(self):", "async def start(self):\n        raise ValueError()"))
    assert failed.state.status == "failed" and failed.pipeline.private_app_rx is None
    node = await endpoint(tmp_path / "node", platform="node")
    assert node.state.status == "loaded" and node.app is None and not node.pipeline.private_app_rx
    await node.runtime.stop()


@pytest.mark.asyncio
async def test_binding_failure_keeps_dashboard_up_and_late_handlers_out(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("src.plugins.private_app.private_app_slot",
                        Mock(side_effect=ValueError("secret-channel-canary")))
    e = await endpoint(tmp_path)
    assert e.state.status == "loaded" and e.app is None
    assert e.pipeline.private_app_rx is None
    assert "secret-channel-canary" not in caplog.text
    with pytest.raises(ValueError):
        e.state.registration.add_payload_handler(256, b"other", lambda *args: None)
    await e.runtime.stop()


@pytest.mark.asyncio
async def test_service_routes_are_admin_only_even_if_plugin_does_not_check(tmp_path, monkeypatch):
    e = await endpoint(tmp_path)
    jwt = JwtSessionService("test-private-app-" + "x" * 32, expiry_minutes=60, session_version=1)
    monkeypatch.setattr(auth, "_jwt_service", jwt)
    with TestClient(e.api) as client:
        for role, expected in [("viewer", 403), ("admin", 200)]:
            client.cookies.set("meshpoint_session", jwt.issue(role, role))
            assert client.get("/api/fixture/inbox").status_code == expected
    await e.runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "previous-slot-name", ""])
async def test_secondary_slot_cannot_change_identity_on_restart(tmp_path, name):
    e = await endpoint(tmp_path, channel_name=name)
    assert e.app is None and "channel" in e.runtime.private_error("sample")
    assert e.pipeline.private_app_rx is None
    await e.runtime.stop()


@pytest.mark.asyncio
async def test_primary_by_default_and_stale_epoch_is_visible(tmp_path):
    e = await endpoint(tmp_path, channel=0, channel_name=None)
    assert not e.runtime.private_error("sample")
    assert (await e.app.send(BODY, PEER)).success
    e.source._receive_epoch = ReceiveEpoch()
    assert "restart" in e.runtime.private_error("sample")
    assert e.app.remaining_budget_ms() == 0
    await e.runtime.stop()


@pytest.mark.asyncio
async def test_live_disable_revokes_handles_and_waits_for_handler_cleanup(tmp_path, monkeypatch):
    code = SERVICE.replace("def receive(data, **meta):", """
    import asyncio
    reg.entered = asyncio.Event()
    reg.stopped = False
    async def receive(data, **meta):
        reg.entered.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            reg.stopped = True
    """)
    a = await endpoint(tmp_path / "a")
    b = await endpoint(tmp_path / "b", PEER, code=code)
    reg = b.state.registration
    await a.app.send(BODY, PEER, 1)
    await b.pipeline._process_capture(capture(b, a.wire.pop()))
    await asyncio.wait_for(reg.entered.wait(), 1)
    monkeypatch.setattr(plugin_routes, "saved_plugin_section", lambda _, fallback: fallback)
    monkeypatch.setattr(plugin_routes, "save_section_to_yaml", lambda *args: None)
    router = plugin_routes.build_router(b.runtime)
    configure = next(route.endpoint for route in router.routes if route.name == "configure")
    for enabled in (False, True):
        await configure("sample", plugin_routes.EnablePlugin(enabled=enabled),
                        SimpleNamespace(subject="admin"), SimpleNamespace(timed_action=lambda **kw: nullcontext()))
        assert reg.stopped and b.app.remaining_budget_ms() == 0
        assert (await b.app.send(BODY, LOCAL, 1)).status == "rejected"
    assert "restart" in b.runtime.private_error("sample")
    await a.runtime.stop()
    await b.runtime.stop()


@pytest.mark.asyncio
async def test_callback_error_is_redacted_and_does_not_stop_delivery(tmp_path, caplog):
    code = SERVICE.replace("reg.inbox.append((data, meta))", """
        if not reg.inbox:
            reg.inbox.append(None)
            raise RuntimeError("test-error-canary")
        reg.inbox.append((data, meta))""")
    a = await endpoint(tmp_path / "a")
    b = await endpoint(tmp_path / "b", PEER, code=code)
    for _ in range(2):
        await a.app.send(BODY, PEER, 1)
        await b.pipeline._process_capture(capture(b, a.wire.pop()))
    await asyncio.sleep(0)
    assert b.state.registration.inbox[1][0] == BODY
    assert "test-error-canary" not in caplog.text
    assert "handler failed" in caplog.text
    await a.runtime.stop()
    await b.runtime.stop()


def test_overlapping_services_do_not_both_get_the_same_prefix(tmp_path):
    install(tmp_path, name="first")
    install(tmp_path, name="second", code=SERVICE.replace("/inbox", "/other").replace('b"Q"', 'b"QA"'))
    cfg = AppConfig()
    cfg.plugins.update(first={"enabled": True}, second={"enabled": True})
    runtime = PluginRuntime(tmp_path, cfg)
    runtime.discover()
    runtime.mount(FastAPI())
    assert runtime.states["first"].status == "loaded"
    assert runtime.states["second"].status == "failed"
    assert runtime.states["second"].registration is None
