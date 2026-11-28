"""RF traceroute regressions using dummy channels and a mocked HAL."""
import base64
from unittest.mock import AsyncMock, Mock

import pytest

from src.config import TransmitConfig
from src.decode.crypto_service import CryptoService
from src.decode.meshtastic_decoder import MeshtasticDecoder
from src.models.packet import Packet, PacketType, Protocol
from src.transmit.meshtastic_inbound_handler import MeshtasticInboundHandler
from src.transmit.tx_service import TxService


@pytest.fixture
def service():
    crypto = CryptoService()
    crypto.add_channel_key("broken", "abc")
    crypto.add_channel_key("private", base64.b64encode(bytes(range(16))).decode())
    svc = TxService(wrapper=Mock(), crypto=crypto,
                    transmit_config=TransmitConfig(enabled=True, node_id=0x12345678),
                    primary_channel_name="LongFast", persist_derived_node_id=False)
    svc._get_airtime = AsyncMock(return_value=100)
    svc._send_native = AsyncMock(return_value=0)
    return svc


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [0, 2])
async def test_request_round_trip_on_selected_channel(service, channel):
    result = await service.send_traceroute("!abcdef01", channel=channel, hop_limit=5)
    assert result.success
    hal_packet = service._send_native.call_args.args[0]
    frame = bytes(hal_packet.payload[:hal_packet.size])
    decoded = MeshtasticDecoder(service._crypto).decode(frame)
    assert decoded.decrypted
    assert decoded.packet_type == PacketType.TRACEROUTE
    assert decoded.destination_id == "abcdef01"
    assert decoded.hop_limit == decoded.hop_start == 5
    assert decoded.channel_hash == service._resolve_channel(channel)[0]
    from meshtastic.protobuf import mesh_pb2
    inner = mesh_pb2.Data()
    inner.ParseFromString(service._crypto.decrypt_meshtastic(
        frame[16:], int(result.packet_id, 16), service.source_node_id,
        key=service._resolve_channel(channel)[1]))
    assert inner.want_response
    assert decoded.want_ack
    if channel:
        assert not MeshtasticDecoder(CryptoService()).decode(frame).decrypted


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"channel": 1}, {"channel": 3}, {"channel": -1}, {"channel": 8},
    {"hop_limit": -1}, {"hop_limit": 8},
    {"destination": "broadcast"}, {"destination": "12345678"},
    {"destination": "invalid"},
])
async def test_invalid_request_never_transmits(service, kwargs):
    arguments = {"destination": "abcdef01", **kwargs}
    assert not (await service.send_traceroute(**arguments)).success
    service._send_native.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disabled", "no_wrapper", "companion", "no_key"])
async def test_unavailable_native_path_never_transmits(service, mode):
    if mode == "disabled":
        service._config.enabled = False
    elif mode == "no_wrapper":
        service._wrapper = None
    elif mode == "companion":
        service._meshtasticd_tx = Mock(connected=True)
    else:
        service._crypto = CryptoService(default_key_b64="")
    assert not (await service.send_traceroute("abcdef01")).success
    service._send_native.assert_not_awaited()


@pytest.mark.asyncio
async def test_duty_budget_blocks_probe(service):
    service._duty = Mock()
    service._duty.check_budget.return_value = False
    result = await service.send_traceroute("abcdef01")
    assert not result.success
    assert "Duty cycle" in result.error
    service._send_native.assert_not_awaited()


@pytest.mark.asyncio
async def test_rf_failure_is_reported(service):
    service._send_native.return_value = -1
    assert not (await service.send_traceroute("abcdef01")).success


@pytest.mark.asyncio
async def test_response_does_not_trigger_another_response(service):
    service.send_traceroute_reply = AsyncMock()
    packet = Packet(packet_id="00000001", protocol=Protocol.MESHTASTIC, packet_type=PacketType.TRACEROUTE,
                    source_id="abcdef01", destination_id="12345678", decrypted=True,
                    decoded_payload={"request_id": 123})
    await MeshtasticInboundHandler(service, service.source_node_id).handle(packet)
    service.send_traceroute_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_includes_transit_and_deduplicates(tmp_path):
    from src.storage.database import DatabaseManager
    from src.storage.packet_repository import PacketRepository
    db = DatabaseManager(str(tmp_path / "packets.db"))
    await db.connect()
    try:
        repo = PacketRepository(db)
        packet = Packet(packet_id="00000002", protocol=Protocol.MESHTASTIC,
                        packet_type=PacketType.TRACEROUTE, source_id="abcdef01",
                        destination_id="12345678", decrypted=True,
                        decoded_payload={"route": ["11111111"], "route_back": ["22222222"]})
        await repo.insert(packet)
        await repo.insert(packet)
        for node in ["abcdef01", "12345678", "11111111", "22222222"]:
            assert len(await repo.get_traceroutes_for_node(node)) == 1
            assert await repo.get_traceroutes_for_node(node, offset=1) == []
        assert await repo.get_traceroutes_for_node("33333333") == []
    finally:
        await db.disconnect()


def test_traceroute_api_requires_admin():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.api.routes.messages import router
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.post("/api/messages/traceroute/abcdef01").status_code in (401, 403)
