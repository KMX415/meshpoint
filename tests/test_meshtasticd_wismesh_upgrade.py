"""The WisMesh daemon owns persisted radio state after fresh provisioning."""

import queue
import stat
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from meshtastic.protobuf import channel_pb2, config_pb2, localonly_pb2

from src.capture import meshtasticd_config_sync as sync
from src.capture.meshtasticd_bridge_worker import _BridgeWorker
from src.capture.meshtasticd_control import MeshtasticdWriteLoraRequest, apply_write_lora
from src.config import AppConfig


def _interface(region="EU_868", channel=""):
    iface = MagicMock()
    node = iface.localNode
    node.localConfig = localonly_pb2.LocalConfig()
    lora = node.localConfig.lora
    lora.region = config_pb2.Config.LoRaConfig.RegionCode.Value(region)
    lora.modem_preset = config_pb2.Config.LoRaConfig.ModemPreset.Value("SHORT_FAST")
    lora.channel_num = 7
    lora.tx_power = 11
    lora.tx_enabled = False
    primary = channel_pb2.Channel()
    primary.settings.name = channel
    primary.settings.psk = b"synthetic-key-01"
    node.channels = [primary]
    node.getChannelByChannelIndex.return_value = primary
    return iface


class TestWisMeshUpgrade(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.marker = Path(tmp.name) / sync._WISMESH_PENDING.name
        self.enterContext(patch.object(sync, "_WISMESH_PENDING", self.marker))
        self.config = AppConfig()
        self.config.device.platform = "node"
        self.config.capture.sources = ["meshtasticd"]
        self.config.radio.region = "US"
        self.config.meshtastic.primary_channel_name = "LongFast"

    def _connect_twice(self, first, second):
        settings = sync.build_sync_settings_from_config(self.config)
        worker = _BridgeWorker(
            host=self.config.capture.meshtasticd.host,
            port=4403,
            default_frequency_mhz=906.875,
            pkt_queue=queue.Queue(),
            cmd_queue=queue.Queue(),
            resp_queue=queue.Queue(),
            sync_settings_dict=asdict(settings) if settings else None,
        )
        module = "src.capture.meshtasticd_bridge_worker"
        with (
            patch(f"{module}.LockedTCPInterface", side_effect=[first, second]),
            patch(f"{module}.force_close_tcp_interface"),
            patch("pubsub.pub.subscribe"),
            patch("pubsub.pub.unsubscribe"),
        ):
            worker._connect_locked_tcp()
            self.assertIs(worker._iface, first)
            worker._reconnect_tcp("synthetic reconnect")
            self.assertIs(worker._iface, second)

    def _assert_untouched(self, iface, snapshot):
        node = iface.localNode
        self.assertEqual(node.localConfig.SerializeToString(), snapshot[0])
        self.assertEqual(node.channels[0].SerializeToString(), snapshot[1])
        node.writeConfig.assert_not_called()
        node.writeChannel.assert_not_called()
        node.setOwner.assert_not_called()
        iface.sendPosition.assert_not_called()

    def test_upgrade_preserves_configured_and_intentionally_unset_radios(self):
        first, second = _interface(), _interface(region="UNSET", channel="Other")
        before = [
            (i.localNode.localConfig.SerializeToString(), i.localNode.channels[0].SerializeToString())
            for i in (first, second)
        ]
        self._connect_twice(first, second)
        self._assert_untouched(first, before[0])
        self._assert_untouched(second, before[1])

    def test_fresh_local_daemon_bootstraps_once_even_across_reconnect(self):
        self.marker.touch()
        first, second = _interface(region="UNSET"), _interface(region="UNSET")
        self._connect_twice(first, second)
        self.assertFalse(self.marker.exists())
        self.assertEqual(first.localNode.localConfig.lora.region, config_pb2.Config.LoRaConfig.US)
        self.assertEqual(first.localNode.channels[0].settings.name, "LongFast")
        self.assertEqual(first.localNode.channels[0].settings.psk, b"synthetic-key-01")
        self.assertFalse(first.localNode.localConfig.lora.tx_enabled)
        first.localNode.writeChannel.assert_called_once_with(0)
        second.localNode.writeConfig.assert_not_called()
        second.localNode.writeChannel.assert_not_called()
        self.assertIsNone(sync.build_sync_settings_from_config(self.config))

    def test_stale_fresh_marker_cannot_reconfigure_existing_daemon(self):
        self.marker.touch()
        first, second = _interface(), _interface(region="UNSET")
        self._connect_twice(first, second)
        self.assertFalse(self.marker.exists())
        for iface in (first, second):
            iface.localNode.writeConfig.assert_not_called()
            iface.localNode.writeChannel.assert_not_called()

    def test_partial_config_does_not_count_as_unset_region(self):
        self.marker.touch()
        first, second = _interface(), _interface(region="UNSET")
        first.localNode.localConfig.ClearField("lora")
        self._connect_twice(first, second)
        first.localNode.writeConfig.assert_not_called()
        first.localNode.writeChannel.assert_not_called()
        second.localNode.writeChannel.assert_called_once_with(0)
        self.assertFalse(self.marker.exists())

    def test_fresh_marker_cannot_provision_another_daemon(self):
        self.marker.touch()
        daemon = self.config.capture.meshtasticd
        for host, port in (("example.invalid", 4403), ("127.0.0.1", 4488)):
            with self.subTest(host=host, port=port):
                daemon.host, daemon.port = host, port
                self.assertIsNone(sync.build_sync_settings_from_config(self.config))

    def test_worker_rejects_marker_replaced_with_a_symlink(self):
        self.marker.touch()
        settings = sync.build_sync_settings_from_config(self.config)
        self.assertIsNotNone(settings)
        iface = _interface(region="UNSET")
        with patch.object(Path, "lstat") as lstat:
            lstat.return_value.st_mode = stat.S_IFLNK
            self.assertIsNone(sync.build_sync_settings_from_config(self.config))
            sync.sync_meshtasticd_config(iface, settings)
        self.assertTrue(self.marker.exists())
        iface.localNode.writeConfig.assert_not_called()
        iface.localNode.writeChannel.assert_not_called()

    def test_explicit_wismesh_radio_controls_remain_writable(self):
        node = _interface().localNode
        apply_write_lora(node, MeshtasticdWriteLoraRequest(
            region="US", modem_preset="LONG_FAST", primary_channel_name="Example",
        ))
        node.writeConfig.assert_called_with("lora")
        node.writeChannel.assert_called_once_with(0)
        self.assertEqual(node.channels[0].settings.name, "Example")

    def test_pimesh_seed_still_runs_once_without_wismesh_marker(self):
        for board in ("pimesh-v1", "pimesh-v2"):
            with self.subTest(board=board):
                self.config.device.radio_hat = board
                settings = sync.build_sync_settings_from_config(self.config)
                self.assertTrue(settings.initialize_once)
                marker = self.marker.with_name(board)
                with patch.object(sync, "Path", return_value=marker):
                    first, second = _interface(), _interface()
                    sync.sync_meshtasticd_config(first, settings)
                    sync.sync_meshtasticd_config(second, settings)
                    self.assertTrue(marker.exists())
                    self.assertEqual(first.localNode.localConfig.lora.tx_power, 22)
                    second.localNode.writeConfig.assert_not_called()

    def test_optional_gateway_bridge_still_syncs_without_wismesh_marker(self):
        self.config.device.platform = "gateway"
        gateway = _interface()
        sync.sync_meshtasticd_config(gateway, sync.build_sync_settings_from_config(self.config))
        gateway.localNode.writeConfig.assert_called_with("lora")
