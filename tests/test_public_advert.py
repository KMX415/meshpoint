"""Synthetic firmware vectors and actual SDK framing. Never open a port."""

import asyncio
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from meshcore import EventType, MeshCore
from meshcore.serial_cx import SerialConnection

from src.api.public_advert import _valid_point, eligible_log
from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource


SENT = 1_700_000_000
PORT = "/dev/ttyUSB0"
# Synthetic host build of MeshCore a2921870ce519bc05db29e1a8aa6d717ba19624c.
FLOOD = bytes.fromhex(
    "8804a1110003a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8"
    "00f15365840dc6950216f065131eba8bdf721057cc9b8b3f2b49aa76299345432b2f13634"
    "ff302d879f836f485e7edb1eb88164eaebb7af2fb849c79c014f7a172d4900c9158978602"
    "1cacc3fb4c6974652074657374"
)
DIRECT = FLOOD[:3] + b"\x12" + FLOOD[4:]
EXPORT = b"\x0b" + FLOOD[3:]
SCOPED = FLOOD[:3] + b"\x10\xbb\x6b\x00\x00" + FLOOD[4:]


def signed(app, *, signer=None, sent=SENT):
    if signer is None:
        signer = Ed25519PrivateKey.generate()
    prefix = signer.public_key().public_bytes_raw() + struct.pack("<I", sent)
    return FLOOD[:5] + prefix + signer.sign(prefix + app) + app


def framed(record):
    return b">" + len(record).to_bytes(2, "little") + record


class AdvertTests(unittest.TestCase):
    def test_original_log_only(self):
        self.assertTrue(eligible_log(FLOOD, SENT))
        self.assertTrue(eligible_log(FLOOD, SENT + 59))
        self.assertFalse(eligible_log(FLOOD, SENT - 1))
        self.assertFalse(eligible_log(FLOOD, SENT + 60))
        for bad in (DIRECT, SCOPED, EXPORT, FLOOD[3:], FLOOD[:-1], bytearray(FLOOD),
                    b"\x89" + FLOOD[1:], b"", None, FLOOD + bytes(54)):
            self.assertFalse(eligible_log(bad, SENT))
        for header in range(256):
            record = FLOOD[:3] + bytes([header]) + FLOOD[4:]
            self.assertEqual(eligible_log(record, SENT), header == 0x11)
        for i in range(5, len(FLOOD)):
            damaged = FLOOD[:i] + bytes([FLOOD[i] ^ 1]) + FLOOD[i+1:]
            self.assertFalse(eligible_log(damaged, SENT))
        # Signal and path are observations. They are not signed.
        for path, size, good in [(0x41, 2, True), (0x81, 3, True), (0xc0, 0, False),
                                 (0x96, 66, False)]:
            raw = FLOOD[:4] + bytes([path]) + bytes(size) + FLOOD[5:]
            self.assertEqual(eligible_log(raw, SENT), good)

    def test_valid_signature_does_not_authorize_arbitrary_contents(self):
        for app in (b"\x81Name", b"\x82Name", b"\x83Name", b"\x84Name",
                    b"\x11" + struct.pack("<ii", 90_000_000, -180_000_000)):
            self.assertTrue(eligible_log(signed(app), SENT))
        for app in (b"\x01", b"\x81", b"\x01Name", b"\x81 ", b"\x81\xff",
                    b"\x81x\x00", b"\x81<", b"\x81&", b"\x81>", b"\x80bad",
                    b"\x85bad", b"\xa1ext", b"\xc1ext", b"\x81" + bytes(32),
                    b"\x11" + bytes(7), b"\x11" + bytes(8),
                    b"\x11" + struct.pack("<ii", -90_000_001, 1),
                    b"\x11" + struct.pack("<ii", 1, 180_000_001)):
            self.assertFalse(eligible_log(signed(app), SENT))

    def test_literal_ampersand_with_and_without_position(self):
        for prefix in (b"\x81", b"\x91" + struct.pack("<ii", 1, 2)):
            for name in (b"R&D", b"Lab 2 & Lab 3", b"Caf\xc3\xa9 & 4"):
                with self.subTest(flags=prefix[0], name=name):
                    record = signed(prefix + name)
                    self.assertTrue(eligible_log(record, SENT + 59))
                    self.assertFalse(eligible_log(record, SENT + 60))
                    # A different valid name cannot reuse the signature.
                    self.assertFalse(eligible_log(record[:-1] + b"X", SENT))
                    for route in (b"\x12", b"\x10\xbb\x6b\x00\x00"):
                        self.assertFalse(eligible_log(record[:3] + route + record[4:], SENT))
                    self.assertFalse(eligible_log(b"\x0b" + record[3:], SENT))
            for name in (b"&", b" & ", b"&&", b"A&<b>", b"A&B>", b"A&amp;B",
                         b"A&#60;B", b"A&\x00B", b"A&\nB", b"A&\xe2\x80\xaeB", b"A&\xffB"):
                with self.subTest(flags=prefix[0], name=name):
                    self.assertFalse(eligible_log(signed(prefix + name), SENT))
        self.assertFalse(eligible_log(signed(b"\x91" + bytes(8) + b"R&D"), SENT))
        self.assertTrue(eligible_log(signed(b"\x81Lab-1"), SENT))

    def test_bad_keys_are_rejected(self):
        self.assertTrue(_valid_point(FLOOD[5:37]))
        for number in (0, 1, 2**255 - 20, 2**255 - 19, 2**256 - 1):
            key = number.to_bytes(32, "little")
            self.assertFalse(eligible_log(FLOOD[:5] + key + FLOOD[37:], SENT))


class SerialTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []
        self.enterContext(patch("serial.tools.list_ports.comports", return_value=[]))
        self.enterContext(patch("serial.Serial.open", side_effect=AssertionError("physical port")))
        self.source = MeshcoreUsbCaptureSource(serial_port=PORT)
        self.addAsyncCleanup(self.source.stop)
        self.enterContext(patch("src.capture.meshcore_usb_source.time.time", return_value=SENT - 1))

    def observe(self, session, raw):
        self.seen.append((session, raw))

    async def boot(self, *, partial=False, port=PORT):
        source = self.source
        cx = SerialConnection(port, 115200)
        proto = cx.MCSerialClientProtocol(cx)

        async def connect(mc):
            mc.connection_manager._is_connected = True
            proto.connection_made(SimpleNamespace(
                serial=SimpleNamespace(port=port, is_open=True), is_closing=lambda: False))
            mc._reader.dispatcher = SimpleNamespace(dispatch=source._on_event)
            mc.disconnect = mc.start_auto_message_fetching = mc.stop_auto_message_fetching = AsyncMock()
            cx.set_disconnect_callback(AsyncMock())
            if partial:
                proto.data_received(framed(FLOOD)[:10])
            return object()

        with (patch("src.capture.meshcore_serial.create_serial_connection", return_value=cx),
              patch.object(MeshCore, "connect", connect),
              patch.object(source, "_cache_device_info_on_connect", AsyncMock())):
            await source.start()
        self.assertTrue(source.connected)
        return proto

    async def test_moved_alias_retires_queued_log_but_keeps_local_reader(self):
        from src.api.upstream_client import UpstreamClient
        from src.config import AppConfig
        from src.models.device_identity import DeviceIdentity

        pin = "/dev/serial/by-id/lab"
        target = {pin: PORT}
        posix = SimpleNamespace(name="posix", path=SimpleNamespace(realpath=target.get))
        self.enterContext(patch("src.capture.meshcore_usb_source.os", posix))
        self.enterContext(patch("src.api.upstream_client.time", return_value=SENT))
        cfg = AppConfig()
        cfg.device.device_id = "test"
        cfg.upstream.enabled = True
        cfg.upstream.url = "wss://example.invalid/"
        cfg.upstream.auth_token = "synthetic"
        client = UpstreamClient(cfg.upstream, DeviceIdentity(device_id="test"), settings=cfg)
        client._connection = SimpleNamespace(send=AsyncMock())
        client._running = client._connected = True
        self.addAsyncCleanup(client.stop)
        self.source._configured_port = pin
        self.source.set_public_log_callback(client.offer_log)
        proto = await self.boot(port=pin)
        session = self.source._public_session
        proto.data_received(framed(FLOOD))
        self.assertEqual(client.buffer_size, 1)
        target[pin] = "/dev/ttyACM1"
        await client._flush_buffer()
        self.assertFalse(session.active())
        self.assertIsNone(self.source._public_session)
        target[pin] = PORT
        proto.data_received(framed(FLOOD))
        await asyncio.sleep(0)
        self.assertEqual(self.source._queue.qsize(), 2)
        self.assertEqual(client.buffer_size, 0)
        client._connection.send.assert_not_awaited()

    async def test_alias_switched_during_open_stays_local(self):
        pin = "/dev/serial/by-id/lab"
        resolve = iter([PORT, "/dev/ttyACM1"])
        posix = SimpleNamespace(name="posix", path=SimpleNamespace(realpath=lambda _: next(resolve)))
        self.enterContext(patch("src.capture.meshcore_usb_source.os", posix))
        self.source._configured_port = pin
        self.source.set_public_log_callback(self.observe)
        proto = await self.boot(port=pin)
        self.assertIsNone(self.source._public_session)
        proto.data_received(framed(FLOOD))
        await asyncio.sleep(0)
        self.assertFalse(self.seen)
        self.assertEqual(self.source._queue.qsize(), 1)

    async def test_fragmented_coalesced_and_feedback(self):
        source = self.source
        source.set_public_log_callback(self.observe)
        feedback = AsyncMock()
        source.set_rx_log_callback(feedback)
        proto = await self.boot()
        sequence = b"".join(map(framed, (DIRECT, SCOPED, FLOOD, EXPORT)))
        for i in range(0, len(sequence), 7):
            proto.data_received(sequence[i:i+7])
        self.assertEqual([r for _, r in self.seen], [FLOOD])
        self.assertTrue(self.seen[0][0].active())
        await asyncio.sleep(0)
        stream = source.packets()
        try:
            await asyncio.wait_for(anext(stream), 1)
        finally:
            await stream.aclose()
        self.assertEqual(feedback.await_count, 3)
        self.assertEqual(len(self.seen), 1)

    async def test_ampersand_no_position_requires_fresh_serial_observation(self):
        self.source.set_public_log_callback(self.observe)
        proto = await self.boot()
        raw = signed(b"\x81R&D")
        proto.data_received(framed(b"\x0b" + raw[3:]) + framed(raw))
        self.assertEqual([record for _, record in self.seen], [raw])
        self.assertTrue(self.seen[0][0].active())
        await asyncio.sleep(0)

    async def test_stop_restart_loss_and_late_input(self):
        old = await self.boot()
        self.source.set_public_log_callback(self.observe)
        old.data_received(framed(FLOOD) + framed(FLOOD)[:10])
        prior = self.seen[0][0]
        await self.source.stop()
        self.assertFalse(prior.active())
        current = await self.boot()
        old.data_received(framed(FLOOD)[10:] + framed(FLOOD))
        current.data_received(framed(FLOOD))
        self.assertEqual(len(self.seen), 2)
        session = self.seen[-1][0]
        self.assertIsNot(session, prior)
        self.assertTrue(session.active())
        current.connection_lost(None)
        self.assertFalse(session.active())
        current.data_received(framed(FLOOD))
        self.assertEqual(len(self.seen), 2)

    async def test_disable_and_partial_frames(self):
        self.source.set_public_log_callback(self.observe)
        proto = await self.boot(partial=True)
        proto.data_received(framed(FLOOD)[10:])
        self.assertFalse(self.seen)
        await self.source.stop()
        proto = await self.boot()
        proto.data_received(framed(FLOOD) + framed(FLOOD)[:12])
        self.source.set_public_log_callback(None)
        self.source.set_public_log_callback(self.observe)
        proto.data_received(framed(FLOOD)[12:] + framed(FLOOD))
        self.assertEqual(len(self.seen), 1)
        self.assertFalse(self.seen[0][0].active())

    async def test_no_cross_transport_or_bad_sdk_fallback(self):
        proto = await self.boot()
        self.source.connection_type = "tcp"
        self.source.set_public_log_callback(self.observe)
        proto.data_received(framed(FLOOD))
        self.source.connection_type = "serial"
        proto.cx.set_reader = None
        self.source.set_public_log_callback(self.observe)
        proto.data_received(framed(FLOOD))
        self.assertFalse(self.seen)
        await asyncio.sleep(0)
        self.assertEqual(self.source._queue.qsize(), 2)
        self.assertEqual((await self.source._queue.get()).type, EventType.RX_LOG_DATA)

    async def test_pre_activation_and_callback_failure(self):
        proto = await self.boot()
        with patch("src.capture.meshcore_usb_source.time.time", return_value=SENT):
            self.source.set_public_log_callback(self.observe)
        proto.data_received(framed(FLOOD))
        self.assertFalse(self.seen)
        await asyncio.sleep(0)  # Let local SDK dispatch finish before stopping.
        self.assertEqual(self.source._queue.qsize(), 1)
        await self.source.stop()

        def broken(session, record):
            raise ValueError

        self.source.set_public_log_callback(broken)
        proto = await self.boot()
        proto.data_received(framed(FLOOD))
        await asyncio.sleep(0)
        self.assertIsNone(self.source._public_session)
        self.assertEqual(self.source._queue.qsize(), 2)
