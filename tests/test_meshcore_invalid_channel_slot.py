"""An invalid saved MeshCore key must not leave its companion slot usable."""

from __future__ import annotations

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

    async def _sync(self, channel_keys):
        with patch.dict("sys.modules", {"meshcore": self._meshcore_mod}), patch(
            "asyncio.wait_for", side_effect=self._immediate
        ):
            await self.client.sync_channels(channel_keys)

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


if __name__ == "__main__":
    unittest.main()
