"""Decoder keeps the sender's OK-to-MQTT bit from Data.bitfield."""

from __future__ import annotations

import unittest

from meshtastic.protobuf import mesh_pb2

from src.decode.meshtastic_decoder import ok_to_mqtt_from_bitfield, read_ok_to_mqtt


def _data(bitfield=None) -> bytes:
    data = mesh_pb2.Data(portnum=67, payload=b"\x0d\x00\x00\xa0\x41")
    if bitfield is not None:
        data.bitfield = bitfield
    return data.SerializeToString()


class TestOkToMqttDecode(unittest.TestCase):
    def test_bit_set(self) -> None:
        self.assertIs(read_ok_to_mqtt(_data(1)), True)

    def test_bit_cleared_with_other_bits(self) -> None:
        self.assertIs(read_ok_to_mqtt(_data(2)), False)  # want_response only

    def test_bitfield_absent_is_unknown(self) -> None:
        self.assertIsNone(read_ok_to_mqtt(_data()))

    def test_api_dict_values(self) -> None:
        self.assertIs(ok_to_mqtt_from_bitfield(3), True)
        self.assertIs(ok_to_mqtt_from_bitfield(0), False)
        self.assertIsNone(ok_to_mqtt_from_bitfield(None))
