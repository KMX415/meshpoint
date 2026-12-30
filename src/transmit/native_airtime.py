"""Native LoRa duty charges, independent of the HAL's TX completion timeout."""

from src.hal.sx1302_preamble import MESHTASTIC_PREAMBLE
from src.hal.sx1302_types import LgwPktTxS
from src.hal.sx1302_wrapper import BW_250KHZ, BW_500KHZ, BW_MAP, MOD_LORA


# Semtech sx1302_hal 2.1 lora_packet_time_on_air assumes LDRO for all SF11/12.
# The transmitter's SET_PPM_ON disables it for these three combinations.
_LDRO_MISMATCH = {(11, BW_250KHZ), (11, BW_500KHZ), (12, BW_500KHZ)}


def duty_airtime_ms(packet: LgwPktTxS, hal_ms: int) -> int:
    """Correct only the known HAL overestimate for native Meshtastic frames."""
    if type(hal_ms) is not int or hal_ms <= 0:
        return 0
    if (
        not isinstance(packet, LgwPktTxS)
        or packet.modulation != MOD_LORA
        or (packet.datarate, packet.bandwidth) not in _LDRO_MISMATCH
        or packet.preamble != MESHTASTIC_PREAMBLE
        or packet.no_header or packet.no_crc
        or not 1 <= packet.coderate <= 4
        or not 1 <= packet.size <= 255
    ):
        return hal_ms

    sf = packet.datarate
    symbol_us = (1 << sf) * 1000 // int(BW_MAP[packet.bandwidth])
    # Explicit header, payload CRC and the actual encoded radio frame length.
    bits = 8 * packet.size - 4 * sf + 28 + 16

    def duration_us(ldro: bool) -> int:
        block_bits = 4 * (sf - 2 * int(ldro))
        blocks = (bits + block_bits - 1) // block_bits
        symbols = packet.preamble + 8 + blocks * (4 + packet.coderate)
        return symbols * symbol_us + 17 * symbol_us // 4  # 4.25 sync symbols

    # Retained, vendor-specific and already fixed libraries can disagree.
    # Never apply a second reduction or override a different HAL calculation.
    if hal_ms != (duration_us(True) + 500) // 1000:
        return hal_ms

    # Allow 1 ms beyond the rounded-up symbol time for measured RF edges.
    return min(hal_ms, (duration_us(False) + 999) // 1000 + 1)
