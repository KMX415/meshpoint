"""An invalid saved MeshCore key must not leave its companion slot usable."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.transmit.meshcore_tx_client import MeshCoreTxClient

FIRST = bytes([0x11]) * 16
LAST = bytes([0x33]) * 16
OLD = bytes([0x99]) * 16
EMPTY = ("", b"\x00" * 16)
BAD_KEYS = ["zzzz-not-hex", 1234, None, "aa" * 8]


class TestMeshcoreInvalidChannelSlot(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = MeshCoreTxClient()
        self.mc = MagicMock()
        self.client.set_connection(self.mc)
        self.client._run_post_command = AsyncMock()
        self.slots = {i: EMPTY for i in range(8)}
        self.writes: list[int] = []
        self.fail_slots: set[int] = set()

        async def get_channel(slot):
            result = MagicMock()
            result.type = "OK"
            name, secret = self.slots[slot]
            result.payload = {"channel_name": name, "channel_secret": secret}
            return result

        async def set_channel(slot, name, secret):
            if slot in self.fail_slots:
                raise RuntimeError("radio busy")
            self.writes.append(slot)
            self.slots[slot] = (name, secret)
            return MagicMock()

        self.mc.commands.get_channel = get_channel
        self.mc.commands.set_channel = set_channel
        self.mc.commands.send_chan_msg = AsyncMock(return_value=MagicMock(type="OK", payload={}))
        event_type = MagicMock()
        event_type.ERROR = "ERROR"
        self._meshcore_mod = MagicMock(EventType=event_type)

    async def _immediate(self, coro, timeout):
        return await coro

    async def _sync(self, channel_keys, **options):
        with patch.dict("sys.modules", {"meshcore": self._meshcore_mod}), patch(
            "asyncio.wait_for", side_effect=self._immediate
        ):
            await self.client.sync_channels(channel_keys, **options)

    async def _send(self, channel):
        with patch.dict("sys.modules", {"meshcore": self._meshcore_mod}), patch(
            "asyncio.wait_for", side_effect=self._immediate
        ):
            return await self.client.send_channel_message(channel, "hello")

    def _program_old_slots(self):
        for slot in (1, 2, 3):
            self.slots[slot] = (f"Old{slot}", OLD)

    async def test_invalid_key_clears_stale_slot_without_shifting_valid_slots(self):
        for bad in BAD_KEYS:
            with self.subTest(bad=bad):
                self._program_old_slots()
                with self.assertLogs("src.transmit.meshcore_channel_sync", level="WARNING") as logs:
                    await self._sync({"First": FIRST.hex(), "Broken": bad, "Last": LAST.hex()})
                self.assertEqual(self.slots[1], ("First", FIRST))
                self.assertEqual(self.slots[2], EMPTY)
                self.assertEqual(self.slots[3], ("Last", LAST))
                output = " ".join(logs.output)
                self.assertIn("Broken", output)
                if bad:
                    self.assertNotIn(str(bad), output)

    async def test_already_clear_invalid_slot_is_not_rewritten(self):
        with self.assertLogs("src.transmit.meshcore_channel_sync", level="WARNING"):
            await self._sync({"First": FIRST.hex(), "Broken": "zzzz-not-hex"})
        self.assertNotIn(2, self.writes)

    async def test_send_refused_only_on_invalid_slot(self):
        self._program_old_slots()
        with self.assertLogs("src.transmit.meshcore_channel_sync", level="WARNING"):
            await self._sync({"First": FIRST.hex(), "Broken": 1234, "Last": LAST.hex()})
        refused = await self._send(2)
        self.assertFalse(refused.success)
        self.assertIn("unavailable", refused.error)
        self.assertTrue((await self._send(1)).success)
        self.assertTrue((await self._send(3)).success)
        sent_on = [call.args[0] for call in self.mc.commands.send_chan_msg.await_args_list]
        self.assertEqual(sent_on, [1, 3])

    async def test_send_refused_even_if_clearing_the_slot_fails(self):
        self._program_old_slots()
        self.fail_slots = {2}
        with self.assertLogs("src.transmit.meshcore_channel_sync", level="WARNING"):
            await self._sync({"First": FIRST.hex(), "Broken": "zzzz-not-hex"})
        self.assertEqual(self.slots[2], ("Old2", OLD))
        self.assertFalse((await self._send(2)).success)
        self.mc.commands.send_chan_msg.assert_not_awaited()

    async def test_repaired_key_programs_slot_and_allows_send(self):
        with self.assertLogs("src.transmit.meshcore_channel_sync", level="WARNING"):
            await self._sync({"First": FIRST.hex(), "Broken": "zzzz-not-hex"})
        await self._sync({"First": FIRST.hex(), "Broken": LAST.hex()})
        self.assertEqual(self.slots[2], ("Broken", LAST))
        self.assertTrue((await self._send(2)).success)


    async def test_zero_compatibility_programs_and_verifies_the_same_secret(self):
        for key in ("", "0" * 32, "0" * 64):
            with self.subTest(length=len(key)):
                self.slots[1] = ("Old", OLD)
                await self._sync({"Local": key}, verify=True)
                self.assertEqual(self.slots[1], ("Local", bytes(16)))
                self.assertTrue((await self._send(1)).success)

    async def test_installed_library_hashtag_encoding_matches_readback(self):
        # Exercise the real library encoder with a fake transport; no serial or RF.
        from hashlib import sha256
        from meshcore.commands.device import DeviceCommands

        async def write(slot, name, key):
            wire = AsyncMock()
            await DeviceCommands.set_channel(wire, slot, name, key)
            self.slots[slot] = (name, wire.send.await_args.args[0][-16:])
            return MagicMock(type="OK")

        self.mc.commands.set_channel = write
        await self._sync({"#example": ""}, verify=True)
        self.assertEqual(self.slots[1][1], sha256(b"#example").digest()[:16])
        self.assertTrue((await self._send(1)).success)
        await self._sync({"#example": FIRST.hex()})
        self.assertFalse((await self._send(1)).success)

    async def test_queued_send_rechecks_under_lock_before_radio_command(self):
        await self._sync({"One": FIRST.hex()})
        async with self.client._cmd_lock:
            queued = asyncio.create_task(self.client.send_channel_message(1, "test"))
            await asyncio.sleep(0)
            self.assertFalse(queued.done())
            sync = asyncio.create_task(self.client.sync_channels({"One": "bad"}))
            await asyncio.sleep(0)
        self.assertFalse((await queued).success)
        await sync
        self.mc.commands.send_chan_msg.assert_not_awaited()

    async def test_invalidation_during_repeat_tracking_cannot_send(self):
        await self._sync({"One": FIRST.hex()})
        self.client.repeat_tracker = MagicMock()
        original = self.mc.commands.get_channel
        started, release = asyncio.Event(), asyncio.Event()

        async def read(slot):
            started.set()
            await release.wait()
            return await original(slot)

        self.mc.commands.get_channel = read
        send = asyncio.create_task(self.client.send_channel_message(1, "test"))
        await asyncio.wait_for(started.wait(), 1)
        sync = asyncio.create_task(self.client.sync_channels({"One": "invalid"}))
        await asyncio.sleep(0)
        release.set()
        self.assertFalse((await send).success)
        await sync
        self.mc.commands.send_chan_msg.assert_not_awaited()
        self.client.repeat_tracker.discard.assert_called_once()

    async def test_failed_repair_stays_blocked_until_verified(self):
        self._program_old_slots()
        self.fail_slots = {2}
        await self._sync({"Good": FIRST.hex(), "Repair": None})
        desired = {"Good": FIRST.hex(), "Repair": LAST.hex()}
        await self._sync(desired)
        self.assertEqual(self.slots[2], ("Old2", OLD))
        self.assertFalse((await self._send(2)).success)
        self.assertTrue((await self._send(1)).success)
        with self.assertRaisesRegex(RuntimeError, "readback"):
            await self._sync(desired, verify=True)
        self.assertFalse((await self._send(2)).success)
        self.fail_slots.clear()
        await self._sync(desired, verify=True)
        self.assertTrue((await self._send(2)).success)

    async def test_successful_write_with_stale_or_missing_readback_is_blocked(self):
        self.slots[1] = ("Same", OLD)
        self.mc.commands.set_channel = AsyncMock(return_value=MagicMock(type="OK"))
        await self._sync({"Same": FIRST.hex()})
        self.assertFalse((await self._send(1)).success)
        self.mc.commands.get_channel = AsyncMock(return_value=None)
        await self._sync({"Same": FIRST.hex()})
        self.assertFalse((await self._send(1)).success)
        self.mc.commands.send_chan_msg.assert_not_awaited()

    async def test_rejected_command_cannot_be_overruled_by_apparent_readback(self):
        async def rejected(slot, name, secret):
            self.slots[slot] = (name, secret)
            return MagicMock(type="ERROR")

        self.mc.commands.set_channel = rejected
        await self._sync({"One": FIRST.hex()})
        self.assertFalse((await self._send(1)).success)
        with self.assertRaisesRegex(RuntimeError, "write failed"):
            await self._sync({"One": LAST.hex()}, verify=True)
        self.mc.commands.send_chan_msg.assert_not_awaited()

    async def test_wrong_slot_readback_cannot_confirm_a_repair(self):
        original = self.mc.commands.get_channel

        async def read(slot):
            result = await original(slot)
            result.payload["channel_idx"] = 2 if slot == 1 else slot
            return result

        self.mc.commands.get_channel = read
        await self._sync({"One": FIRST.hex()})
        self.assertFalse((await self._send(1)).success)
        self.mc.commands.send_chan_msg.assert_not_awaited()

    async def test_reconnect_and_offline_repair_require_fresh_verification(self):
        await self._sync({"One": FIRST.hex()})
        self.client.set_connection(None)
        await self._sync({"One": LAST.hex()})
        self.client.set_connection(self.mc)
        self.assertFalse((await self._send(1)).success)
        await self._sync({"One": LAST.hex()})
        self.client.set_connection(MagicMock())
        self.assertFalse((await self._send(1)).success)

    async def test_initial_sync_preserves_other_slots_and_public_and_direct_sends(self):
        self._program_old_slots()
        await self._sync({"One": FIRST.hex()}, clear_extras=False)
        self.assertEqual(self.slots[2], ("Old2", OLD))
        self.assertFalse((await self._send(2)).success)
        self.assertTrue((await self._send(0)).success)
        self.mc.commands.send_msg = AsyncMock(return_value=MagicMock(type="OK", payload={}))
        self.assertTrue((await self.client.send_direct_message("peer", "test")).success)


if __name__ == "__main__":
    unittest.main()
