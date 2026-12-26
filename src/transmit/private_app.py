"""Channel and final native-submission checks for Meshtastic PRIVATE_APP."""

from __future__ import annotations

import threading
from typing import Callable

from src.transmit.duty_cycle import DutyCycleTracker


def private_app_slot(crypto, channel: int) -> tuple[str, bytes] | None:
    """Match one enabled Meshtastic slot, without aliases or PKI ambiguity."""
    if crypto is None or type(channel) is not int or not 0 <= channel <= 7:
        return None
    slots = crypto.meshtastic_rx_slots()
    if channel >= len(slots):
        return None
    name, key = slots[channel]
    if not isinstance(name, str) or not name.strip() or not key or len(key) not in (16, 32) or not any(key):
        return None
    hint = crypto.compute_channel_hash(name, key)
    if not hint:
        return None
    for i, (other_name, other_key) in enumerate(slots):
        if i == channel or other_key is None:
            continue
        if key == other_key or hint == crypto.compute_channel_hash(other_name, other_key):
            return None
    return name, key


class PrivateAppSubmission:
    """One-shot gate called on the HAL worker immediately before lgw_send."""

    def __init__(self, permitted: Callable[[], bool], duty: DutyCycleTracker):
        self.permitted = permitted
        self.duty = duty
        self.cancelled = threading.Event()
        self.airtime_ms = 0
        self.error = "Native transmitter unavailable"

    def __call__(self, airtime_ms: int) -> bool:
        if type(airtime_ms) is not int or airtime_ms <= 0:
            self.error = "Invalid HAL airtime"
            return False
        if self.airtime_ms or not self.permitted():
            self.error = "Transmission no longer permitted"
            return False
        if not self.duty.check_budget(airtime_ms):
            self.error = "Duty cycle limit reached"
            return False
        if self.cancelled.is_set():
            return False
        # Once handed to the HAL, even a timeout can have consumed airtime.
        self.airtime_ms = airtime_ms
        return True
