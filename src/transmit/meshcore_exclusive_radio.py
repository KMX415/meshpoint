"""Apply MeshCore radio settings on an exclusive, identity-checked USB port.

A separate connection avoids command timeouts during cross-band changes.
The USB path can be reassigned between any two opens, including after reboot.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from src.capture.meshcore_serial import serial_identity
from src.transmit.meshcore_radio_apply import MeshcoreRadioTimeoutRecovery
from src.transmit.meshcore_tx_client import RadioStatus, SendResult

if TYPE_CHECKING:
    from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

logger = logging.getLogger(__name__)

_HANDSHAKE_TIMEOUT_SECONDS = 15.0
_REBOOT_SETTLE_SECONDS = 8.0
_SET_RADIO_TIMEOUT_SECONDS = 20.0


@asynccontextmanager
async def _lease(source: MeshcoreUsbCaptureSource, identity: str):
    """Keep the recovery guard armed even if the apply is cancelled."""
    source._radio_recovery_key = identity
    source._reconnect_in_progress = True
    source._connected = False
    try:
        for attr in ("_health_task", "_reconnect_task"):
            task = getattr(source, attr)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                setattr(source, attr, None)
        await source._disconnect()
        yield
    finally:
        source._reconnect_in_progress = False
        if source.is_running and not source.connected:
            source._reconnect_task = asyncio.create_task(
                source._reconnect_until_connected(),
                name="meshcore-post-config-reconnect",
            )


class _LeaseEnded(Exception):
    """Capture stopped or reclaimed its connection during Set Radio."""


def _check_lease(source: MeshcoreUsbCaptureSource, port: str, identity: str) -> None:
    if (
        not source.is_running
        or source._resolved_port != port
        or source._radio_recovery_key != identity
        or source._meshcore is not None
    ):
        raise _LeaseEnded


class _IdentityError(Exception):
    """The companion on the leased port could not be verified."""


@asynccontextmanager
async def _open_companion(source: MeshcoreUsbCaptureSource, port: str, identity: str):
    from meshcore import MeshCore
    from src.capture.meshcore_serial import create_serial_connection

    # A blind DTR pulse could reset the replacement before we know its identity.
    # Own the transport from the start, including when the SDK handshake fails.
    _check_lease(source, port, identity)
    if not source.port_available(port):
        raise _LeaseEnded
    connection = create_serial_connection(
        port, source._baud_rate, compatibility=source._serial_compatibility,
    )
    mc = None
    try:
        mc = MeshCore(connection, default_timeout=_HANDSHAKE_TIMEOUT_SECONDS)
        response = await asyncio.wait_for(mc.connect(), _HANDSHAKE_TIMEOUT_SECONDS)
        if serial_identity(response) != identity:
            raise _IdentityError
        _check_lease(source, port, identity)
        yield mc, response.payload
    finally:
        try:
            if mc is not None:
                try:
                    await asyncio.wait_for(mc.disconnect(), timeout=5.0)
                except Exception:
                    # A partial open may not have a functioning SDK manager.
                    logger.debug("MeshCore SDK disconnect failed during Set Radio")
                finally:
                    mc.stop()
        finally:
            # The SDK can skip the transport on a partial connection.
            await asyncio.wait_for(connection.disconnect(), timeout=5.0)


class MeshcoreExclusiveRadioApply:
    """Apply radio params with exclusive ownership of the companion serial port."""

    async def apply_via_source(
        self,
        source: MeshcoreUsbCaptureSource,
        freq: float,
        bw: float,
        sf: int,
        cr: int,
    ) -> SendResult:
        if source.connection_type != "serial":
            return SendResult(success=False, error="Set Radio requires a USB companion")
        port = source._resolved_port
        handle = source._meshcore
        identity = source._serial_identity
        if not source.connected or not port or handle is None or not identity:
            return SendResult(success=False, error="Cannot verify the connected companion's identity")

        # Never transfer a queued request to a connection established while
        # waiting for another command or the health check to finish.
        async with source._command_lock:
            if (
                not source.is_running
                or not source.connected
                or source._reconnect_in_progress
                or source._meshcore is not handle
                or source._resolved_port != port
                or source._serial_identity != identity
            ):
                return SendResult(success=False, error="Companion changed before Set Radio")

            async with _lease(source, identity):
                return await self._cold_apply(
                    source, port, identity, round(freq, 3), round(bw, 1), sf, cr,
                )

    async def _cold_apply(
        self,
        source: MeshcoreUsbCaptureSource,
        port: str,
        identity: str,
        freq: float,
        bw: float,
        sf: int,
        cr: int,
    ) -> SendResult:
        from meshcore import EventType

        phase = "before writing settings"
        try:
            async with _open_companion(source, port, identity) as (mc, _):
                phase = "while applying settings"
                result = await asyncio.wait_for(
                    mc.commands.set_radio(freq, bw, sf, cr),
                    timeout=_SET_RADIO_TIMEOUT_SECONDS,
                )
                if getattr(result, "type", None) != EventType.OK:
                    payload = getattr(result, "payload", None)
                    if isinstance(payload, dict) and payload.get("reason") in (
                        "no_event_received", "timeout",
                    ):
                        return SendResult(success=False, error="Set Radio timed out", timed_out=True)
                    return SendResult(success=False, error="Companion did not confirm radio settings")

                _check_lease(source, port, identity)
                try:
                    await asyncio.wait_for(mc.commands.reboot(), timeout=10.0)
                except Exception:
                    # The USB connection can vanish before a reboot is acknowledged.
                    logger.debug("Reboot not acknowledged, verifying after reconnect")

            _check_lease(source, port, identity)
            phase = "while verifying settings after reboot"
            await asyncio.sleep(_REBOOT_SETTLE_SECONDS + source._companion_boot_time)
            async with _open_companion(source, port, identity) as (_, info):
                status = RadioStatus(
                    frequency_mhz=float(info["radio_freq"]),
                    bandwidth_khz=float(info["radio_bw"]),
                    spreading_factor=int(info["radio_sf"]),
                    coding_rate=int(info["radio_cr"]),
                )
            _check_lease(source, port, identity)
        except _LeaseEnded:
            return SendResult(success=False, error="Set Radio interrupted by a capture change")
        except _IdentityError:
            return SendResult(
                success=False,
                error=f"Could not verify MeshCore companion identity {phase}. Check the USB device.",
            )
        except asyncio.TimeoutError:
            return SendResult(success=False, error=f"Set Radio timed out {phase}", timed_out=True)
        except Exception:
            logger.warning("Set Radio failed %s", phase)
            return SendResult(success=False, error=f"Set Radio failed {phase}")

        if MeshcoreRadioTimeoutRecovery.params_match(status, freq, bw, sf, cr):
            return SendResult(success=True, event_type="set_radio")

        return SendResult(
            success=False,
            error=(
                "Exclusive set_radio verify mismatch: "
                f"got {status.frequency_mhz:.3f} / BW{status.bandwidth_khz:.1f} "
                f"/ SF{status.spreading_factor} / CR{status.coding_rate} "
                f"(wanted {freq:.3f} / BW{bw:.1f} / SF{sf} / CR{cr})"
            ),
        )
