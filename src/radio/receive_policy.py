"""Trusted, process-local capture provenance; never inferred from radio payloads."""

from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps


@dataclass
class ReceiveEpoch:
    active: bool = True


@dataclass(frozen=True)
class ReceiveOrigin:
    network_id: str
    role: str
    revision: str
    epoch: ReceiveEpoch
    main_radio: tuple | None = None


def permits_packet_tx(packet, radio=None):
    origin = getattr(packet, "receive_origin", None)
    if origin is None:
        # Preserve existing serial/node paths; unidentified concentrator traffic fails closed.
        return getattr(packet, "capture_source", "unknown") != "concentrator"
    if origin.role != "main" or not origin.epoch.active:
        return False
    if radio is not None:
        expected = (
            round((radio.frequency_mhz or 0) * 1000000),
            radio.bandwidth_khz,
            radio.spreading_factor,
            radio.sync_word,
        )
        return origin.main_radio == expected
    return True


trigger_packet = ContextVar("receive_trigger_packet", default=None)


def guarded_reply(fn):
    @wraps(fn)
    async def wrapped(self, original, *args, **kwargs):
        from src.transmit.tx_service import SendResult

        if not permits_packet_tx(original, getattr(self, "_radio_config", None)):
            return SendResult(
                success=False, protocol="meshtastic", error="Receive-only network"
            )
        token = trigger_packet.set(original)
        try:
            return await fn(self, original, *args, **kwargs)
        finally:
            trigger_packet.reset(token)

    return wrapped
