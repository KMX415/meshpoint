"""Synthetic receive pipeline and upgrade coverage for #200."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from src.api.routes import device
from src.models.device_identity import DeviceIdentity

from src.config import AppConfig
from src.coordinator import PipelineCoordinator
from src.models.node import Node
from src.models.packet import Packet, PacketType, Protocol, RawCapture
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin
from src.storage.node_repository import NodeRepository
from src.storage.packet_repository import PacketRepository
from src.storage.telemetry_repository import TelemetryRepository


class TestOwnNodeEcho(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = AppConfig()
        config.transmit.enabled = False
        config.transmit.node_id = 0x0000ABCD
        config.storage.database_path = ":memory:"
        c = self.coord = PipelineCoordinator(config)
        await c.database.connect()
        self.addAsyncCleanup(c.database.disconnect)
        c._node_repo = NodeRepository(c.database, c.local_meshtastic_id)
        c._packet_repo = PacketRepository(c.database)
        c._telemetry_repo = TelemetryRepository(c.database)
        c._relay.process_packet = AsyncMock()
        c._publish_mqtt = Mock()
        c._notify_callbacks = Mock()
        c._record_stats = Mock()

    async def receive(self, source, kind, data, protocol=Protocol.MESHTASTIC):
        packet = Packet("1", source, "ffffffff", protocol, kind, decoded_payload=data)
        c = self.coord
        c._router.decode = Mock(return_value=packet)
        origin = ReceiveOrigin("main", "main", "test", ReceiveEpoch())
        await c._process_capture(RawCapture(b"", None, "concentrator", receive_origin=origin))
        self.assertIs(packet.receive_origin, origin)
        c._notify_callbacks.assert_called_with(packet)
        c._relay.process_packet.assert_awaited_with(packet)
        c._publish_mqtt.assert_called_with(packet)
        c._record_stats.assert_called_with(packet)

    async def test_unidentified_concentrator_capture_stops_before_echo_handling(self):
        c = self.coord
        c._router.decode = Mock()
        await c._process_capture(RawCapture(b"", None, "concentrator"))
        c._router.decode.assert_not_called()
        c._notify_callbacks.assert_not_called()
        c._relay.process_packet.assert_not_awaited()
        c._publish_mqtt.assert_not_called()
        self.assertEqual(await c.packet_repo.get_count(), 0)

    async def test_own_echo_keeps_packet_pipeline_without_peer_state(self):
        c = self.coord
        await self.receive("!0000ABCD", PacketType.NODEINFO, {"long_name": "Echo"})
        await self.receive("0000abcd", PacketType.POSITION, {"latitude": 1, "longitude": 2})
        await self.receive("abcd", PacketType.TELEMETRY, {"battery_level": 99})
        self.assertEqual(await c.packet_repo.get_count(), 3)
        self.assertEqual(await c.database.fetch_all("SELECT * FROM nodes"), [])
        self.assertEqual(await c.database.fetch_all("SELECT * FROM telemetry"), [])
        self.assertEqual(c._last_node_update, {})
        await self.receive("0000abce", PacketType.NODEINFO, {"long_name": "Remote"})
        self.assertEqual((await c.node_repo.get_by_id("0000abce")).long_name, "Remote")

    async def test_existing_echo_hidden_before_limit_without_mutation(self):
        c = self.coord
        repo = c.node_repo
        await repo.upsert(Node("0000abce", latitude=1, longitude=2, role="CLIENT"))
        await repo.upsert(Node("0000abcd", latitude=3, longitude=4, role="ROUTER"))
        before = await repo.get_by_id("0000abcd")
        await self.receive("0000abcd", PacketType.POSITION, {"latitude": 5, "longitude": 6})
        await self.receive("0000abcd", PacketType.ENCRYPTED, None)
        self.assertEqual(await repo.get_by_id("0000abcd"), before)
        self.assertEqual([n.node_id for n in await repo.get_all(1)], ["0000abce"])
        self.assertEqual([n["node_id"] for n in await repo.get_all_with_signal(1)], ["0000abce"])
        self.assertEqual([n.node_id for n in await repo.get_with_position()], ["0000abce"])
        self.assertEqual(await repo.get_count(), 1)
        self.assertEqual(await repo.get_active_count(protocol="meshtastic"), 1)
        self.assertEqual(await repo.get_distribution("role"), {"CLIENT": 1})
        c.set_gateway_node_id(0xFEED)
        self.assertEqual(await repo.get_count(), 2)

    async def test_derived_id_is_dashboard_only_and_short_old_id_is_hidden(self):
        config = AppConfig()
        config.device.device_id = "synthetic-device"
        c = PipelineCoordinator(config)
        identity = DeviceIdentity()
        with patch.object(device, "_identity", identity), patch.object(device, "_local_id", c.local_meshtastic_id):
            result = await device.device_info()
        self.assertRegex(result["meshtastic_node_id"], r"^[0-9a-f]{8}$")
        self.assertNotIn("meshtastic_node_id", identity.to_dict())
        repo = self.coord.node_repo
        await repo.upsert(Node("!ABCD"))
        self.assertEqual(await repo.get_count(), 0)

    async def test_meshcore_same_id_still_discovered(self):
        c = self.coord
        c._router.meshcore_decoder.extract_node_update = Mock(
            return_value=Node("0000abcd", protocol="meshcore"))
        await self.receive("0000abcd", PacketType.NODEINFO, {"long_name": "MC"}, Protocol.MESHCORE)
        self.assertEqual(await c.node_repo.get_count(), 1)
        self.assertEqual((await c.node_repo.get_all())[0].protocol, "meshcore")

    async def test_unknown_identity_and_late_daemon_handshake(self):
        c = self.coord
        for reserved in (0, 0xffffffff):
            c.set_gateway_node_id(reserved)
            self.assertIsNone(c.local_meshtastic_id())
        c._config.device.platform = "node"
        bridge = SimpleNamespace(name="meshtasticd", local_node_id_hex=None)
        c.capture_coordinator.add_source(bridge)
        await self.receive("0000abcd", PacketType.NODEINFO, {"long_name": "Peer"})
        self.assertEqual(await c.node_repo.get_count(), 1)
        bridge.local_node_id_hex = "!0000ABCD"
        self.assertEqual(await c.node_repo.get_count(), 0)
        await self.receive("0000abcd", PacketType.NODEINFO, {"long_name": "Echo"})
        self.assertEqual((await c.node_repo.get_by_id("0000abcd")).long_name, "Peer")
        bridge.local_node_id_hex = "0000abce"
        self.assertEqual(await c.node_repo.get_count(), 1)
