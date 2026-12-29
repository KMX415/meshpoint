"""Sync MeshCore companion channel slots from local config.

Slot 0 stays Public. User keys write to slots 1..N so device
``channel_idx`` matches the Messages tab.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Optional

from src.meshcore_keys import companion_secret

logger = logging.getLogger(__name__)

# Slot 0 = Public (firmware default). User keys use slots 1..N.
MESHCORE_PUBLIC_SLOT_INDEX = 0
MESHCORE_MAX_DEVICE_SLOTS = 8
MESHCORE_MAX_USER_CHANNELS = MESHCORE_MAX_DEVICE_SLOTS - 1


class MeshcoreChannelSync:
    """Writes configured channel keys onto a live MeshCore connection."""

    def __init__(
        self,
        meshcore: Any,
        post_command: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._mc = meshcore
        self._post_command = post_command

    async def sync(
        self, channel_keys: dict, *, verify: bool = False, clear_extras: bool = True,
        read_only: bool = False,
    ) -> frozenset[int]:
        """Automatic sync may verify or fill empty slots. Only a full sync can replace them."""
        try:
            from meshcore import EventType
        except ImportError:
            logger.warning("sync_channels: meshcore library unavailable")
            if verify:
                raise RuntimeError("MeshCore library unavailable")
            return frozenset()

        if verify and len(channel_keys) > MESHCORE_MAX_USER_CHANNELS:
            raise ValueError("Too many MeshCore channels")
        max_slots = MESHCORE_MAX_DEVICE_SLOTS
        desired = list(channel_keys.items())
        if len(desired) > MESHCORE_MAX_USER_CHANNELS:
            logger.warning(
                "sync_channels: more than %d user channels configured, "
                "ignoring extras",
                MESHCORE_MAX_USER_CHANNELS,
            )
            desired = desired[:MESHCORE_MAX_USER_CHANNELS]

        count = max_slots if clear_extras else 1 + len(desired)
        device_slots = await self._probe_slots(EventType, count)
        if read_only:
            return self._matching_slots(desired, device_slots)
        failed = await self._write_desired(
            desired, device_slots, EventType, empty_only=not clear_extras,
        )
        if clear_extras:
            await self._clear_extras(1 + len(desired), max_slots, device_slots)

        # A successful command alone cannot prove the companion changed keys.
        if verify:
            verified = await self.verify(channel_keys)
            if failed:
                raise RuntimeError("MeshCore channel write failed")
        else:
            readback = await self._probe_slots(EventType, 1 + len(desired)) if desired else {}
            verified = self._matching_slots(desired, readback) - failed

        if self._post_command:
            await self._post_command()
        logger.info("sync_channels: done (%d configured)", len(desired))
        return verified

    async def _probe_slots(
        self, event_type_cls: Any, max_slots: int
    ) -> dict[int, tuple[str, bytes]]:
        device_slots: dict[int, tuple[str, bytes]] = {}
        for i in range(max_slots):
            try:
                result = await asyncio.wait_for(
                    self._mc.commands.get_channel(i), timeout=5.0
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "sync_channels: timeout reading slot %d, stopping probe",
                    i,
                )
                break
            except Exception:
                logger.exception(
                    "sync_channels: error reading slot %d", i
                )
                break
            if result is None or result.type == event_type_cls.ERROR:
                break
            payload = getattr(result, "payload", None)
            if not isinstance(payload, dict) or payload.get("channel_idx", i) != i:
                break
            name, secret = payload.get("channel_name"), payload.get("channel_secret")
            if not isinstance(name, str) or not isinstance(secret, (bytes, bytearray)) or len(secret) != 16:
                break
            device_slots[i] = (name, bytes(secret))
        return device_slots

    @staticmethod
    def _matching_slots(desired, slots) -> frozenset[int]:
        verified = set()
        for index, (name, key) in enumerate(desired, start=1):
            secret = companion_secret(name, key)
            if secret is not None and slots.get(index) == (name, secret):
                verified.add(index)
        return frozenset(verified)

    async def verify(self, channel_keys: dict) -> frozenset[int]:
        """Require readback of every configured and cleared slot before a UI save succeeds."""
        from meshcore import EventType

        slots = await self._probe_slots(EventType, MESHCORE_MAX_DEVICE_SLOTS)
        if len(channel_keys) > MESHCORE_MAX_USER_CHANNELS:
            raise ValueError('Too many MeshCore channels')
        desired = list(channel_keys.items())
        verified = self._matching_slots(desired, slots)
        for index in range(1, MESHCORE_MAX_DEVICE_SLOTS):
            if index not in slots:
                raise RuntimeError('MeshCore channel readback incomplete')
            name, secret = slots[index]
            if index <= len(desired):
                if index not in verified:
                    raise RuntimeError('MeshCore channel readback did not match')
            elif name or any(secret):
                raise RuntimeError('MeshCore channel deletion did not persist')
        return verified

    async def _write_desired(
        self,
        desired: list[tuple[str, str]],
        device_slots: dict[int, tuple[str, bytes]],
        event_type_cls: Any,
        *,
        empty_only: bool,
    ) -> set[int]:
        failed = set()
        for user_idx, (name, key_hex) in enumerate(desired):
            slot = user_idx + 1
            secret = companion_secret(name, key_hex)
            if empty_only:
                # An unreadable slot is not evidence of a blank one. A matching
                # slot is verified by readback below without rewriting it.
                if secret is None or device_slots.get(slot) != ("", bytes(16)):
                    continue
            if secret is None:
                # Clear rather than skip so the slot cannot keep an older secret.
                logger.warning(
                    "sync_channels: '%s' needs a 32-character hex key, clearing slot %d",
                    name,
                    slot,
                )
                await self._clear_invalid_slot(slot, device_slots)
                continue
            dev_name, dev_secret = device_slots.get(slot, ("", b""))
            if dev_name == name and dev_secret == secret:
                logger.debug(
                    "sync_channels: slot %d already correct (%s)",
                    slot,
                    name,
                )
                continue
            try:
                reply = await asyncio.wait_for(
                    self._mc.commands.set_channel(slot, name, secret),
                    timeout=5.0,
                )
                if reply is None or reply.type == event_type_cls.ERROR:
                    failed.add(slot)
                    logger.warning("sync_channels: companion rejected slot %d", slot)
                    continue
                logger.info("sync_channels: set slot %d → %s", slot, name)
            except Exception:
                failed.add(slot)
                logger.warning("sync_channels: failed to set slot %d", slot)
        return failed

    async def _clear_invalid_slot(
        self, slot: int, device_slots: dict[int, tuple[str, bytes]]
    ) -> None:
        dev = device_slots.get(slot)
        if dev is not None and not dev[0] and not any(dev[1]):
            return
        try:
            await asyncio.wait_for(
                self._mc.commands.set_channel(slot, "", b"\x00" * 16),
                timeout=5.0,
            )
            logger.info("sync_channels: cleared slot %d", slot)
        except Exception:
            logger.exception("sync_channels: failed to clear slot %d", slot)

    async def _clear_extras(
        self,
        first_clear: int,
        max_slots: int,
        device_slots: dict[int, tuple[str, bytes]],
    ) -> None:
        for idx in range(first_clear, max_slots):
            dev = device_slots.get(idx)
            if dev is None:
                break
            dev_name, secret = dev
            if not dev_name and not any(secret):
                continue
            try:
                await asyncio.wait_for(
                    self._mc.commands.set_channel(idx, "", b"\x00" * 16),
                    timeout=5.0,
                )
                logger.info("sync_channels: cleared slot %d", idx)
            except Exception:
                logger.exception(
                    "sync_channels: failed to clear slot %d", idx
                )
