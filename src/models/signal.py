from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional


@dataclass
class SignalMetrics:
    """RF signal quality measurements from a received packet."""

    frequency_mhz: float
    spreading_factor: int
    bandwidth_khz: float
    rssi: Optional[float] = None
    snr: Optional[float] = None
    coding_rate: str = "4/8"
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # Per-packet frequency offset in Hz as the concentrator reports it (None when the source cannot
    # measure it). Receiver-relative: channel centre minus transmitter, so a positive value means the
    # transmitter is BELOW the centre (measured with a transmitter at known shifts: slope -1.0). Read by
    # plugins only: it is deliberately left out of ``to_dict`` so API, MQTT and upstream payloads are unchanged.
    frequency_offset_hz: Optional[float] = None

    @property
    def signal_quality_percent(self) -> Optional[float]:
        """Rough 0-100 quality estimate from RSSI (-120 worst, -30 best)."""
        if self.rssi is None:
            return None
        clamped = max(-120.0, min(-30.0, self.rssi))
        return round(((clamped + 120.0) / 90.0) * 100.0, 1)

    def to_dict(self) -> dict:
        return {
            "rssi": self.rssi,
            "snr": self.snr,
            "frequency_mhz": self.frequency_mhz,
            "spreading_factor": self.spreading_factor,
            "bandwidth_khz": self.bandwidth_khz,
            "coding_rate": self.coding_rate,
            "signal_quality_percent": self.signal_quality_percent,
            "timestamp": self.timestamp.isoformat(),
        }
