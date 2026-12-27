from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.config import AppConfig
from src.models.packet import Packet, PacketType, Protocol


@pytest.mark.asyncio
@pytest.mark.parametrize('protocol,channel', [('meshcore', 0), ('meshcore', 3)])
async def test_incoming_native_channel_uses_receiver_slot(protocol, channel):
    from src.api.server import _setup_message_interception

    cfg = AppConfig()
    coord = MagicMock()
    coord.node_repo._db = AsyncMock()
    coord.node_repo._db.fetch_one.return_value = None
    repo = SimpleNamespace(save_received=AsyncMock(return_value=(1, False)))
    resolver = SimpleNamespace(resolve=AsyncMock(return_value='Peer'))
    coroutines = []
    packet = Packet('42', '123456789012', f'channel:{channel}', Protocol.MESHCORE,
                    PacketType.TEXT, channel_hash=channel, decoded_payload={'text': 'test'})
    with (
        patch('src.api.message_name_resolver.MessageNameResolver', return_value=resolver),
        patch('src.api.server.ws_manager.broadcast', new=AsyncMock()),
    ):
        _setup_message_interception(coord, repo, cfg)
        callback = coord.on_packet.call_args.args[0]
        with patch('asyncio.get_running_loop') as loop:
            loop.return_value.create_task.side_effect = coroutines.append
            callback(packet)
        for coroutine in coroutines:
            await coroutine
    values = repo.save_received.await_args.kwargs
    assert values['node_id'] == f'broadcast:{protocol}:{channel}'
    assert values['channel'] == channel


@pytest.mark.asyncio
async def test_keyed_inbound_routing_preserves_slots_after_bad_key():
    """A keyed reply must retain the remote hash and the original local PSK slot."""
    import base64

    from src.api.server import _setup_message_interception
    from src.coordinator import PipelineCoordinator
    from src.transmit.meshtastic_builder import MeshtasticPacketBuilder
    from src.transmit.tx_service import BROADCAST_ADDR_MT, TxService

    cfg = AppConfig()
    control_key = bytes(range(16))
    ops_key = bytes(range(16, 32))
    meshcore_key = bytes([0xAB] * 16)
    cfg.radio.frequency_mhz = 906.875
    cfg.meshtastic.primary_channel_name = "LongFast"
    cfg.meshtastic.channel_keys = {
        "Broken": "AQ",
        "Control": base64.b64encode(control_key).decode(),
        "Ops": base64.b64encode(ops_key).decode(),
    }
    cfg.meshcore.channel_keys = {"MeshOps": meshcore_key.hex()}
    cfg.transmit.enabled = True
    cfg.transmit.node_id = 0x12345678
    coord = PipelineCoordinator(cfg)
    coord._setup_channel_keys()
    coord._node_repo = MagicMock()
    crypto = coord._crypto
    builder = MeshtasticPacketBuilder(crypto)
    decoder = coord._router.meshtastic_decoder

    # Use a remote hash absent from the local channel map. MeshCore-only keys
    # must never create a keyed Meshtastic conversation.
    keys = [None, control_key, ops_key, meshcore_key]
    packets = [
        decoder.decode(builder.build_text_message(
            f"msg-{i}", BROADCAST_ADDR_MT, 0xAABBCCDD, i, channel_key=key, channel_hash=0xFE,
        ))
        for i, key in enumerate(keys, start=1)
    ]
    assert [p.matched_channel_index for p in packets] == [0, 2, 3, None]
    assert not packets[-1].decrypted

    repo = SimpleNamespace(save_received=AsyncMock(return_value=(1, False)))
    resolver = SimpleNamespace(resolve=AsyncMock(return_value="Peer"))
    coroutines = []
    with (
        patch("src.api.message_name_resolver.MessageNameResolver", return_value=resolver),
        patch("src.api.server.ws_manager.broadcast", new=AsyncMock()),
    ):
        _setup_message_interception(coord, repo, cfg)
        with patch("asyncio.get_running_loop") as loop:
            loop.return_value.create_task.side_effect = coroutines.append
            for packet in packets:
                coord._notify_callbacks(packet)
        for coroutine in coroutines:
            await coroutine

    recorded = [
        (call.kwargs["channel"], call.kwargs["node_id"])
        for call in repo.save_received.await_args_list
    ]
    assert recorded == [(i, f"broadcast:meshtastic:keyed:{i}:0xfe") for i in (0, 2, 3)]

    wrapper = MagicMock()
    wrapper.send.return_value = 0
    wrapper.get_time_on_air.return_value = 50
    tx = TxService(
        wrapper=wrapper, crypto=crypto, transmit_config=cfg.transmit, radio_config=cfg.radio,
        primary_channel_name=cfg.meshtastic.primary_channel_name, persist_derived_node_id=False,
    )
    # The unavailable slot and the following MeshCore-only key must both fail closed.
    for channel in (1, 4):
        result = await tx.send_text("blocked", BROADCAST_ADDR_MT, channel=channel)
        assert not result.success
    wrapper.send.assert_not_called()

    reply = await tx.send_text("reply to ops", BROADCAST_ADDR_MT, channel=recorded[2][0], echo_hash=0xFE)
    assert reply.success
    sent = wrapper.send.call_args.args[0]
    raw = bytes(sent.payload[:sent.size])
    assert raw[13] == 0xFE
    packet_id = int.from_bytes(raw[8:12], "little")
    source_id = int.from_bytes(raw[4:8], "little")
    plaintext = crypto.decrypt_meshtastic(raw[16:], packet_id, source_id, key=ops_key)
    assert b"reply to ops" in plaintext
    for wrong_key in (None, control_key):
        assert b"reply to ops" not in crypto.decrypt_meshtastic(raw[16:], packet_id, source_id, key=wrong_key)
