"""Auto-detect MeshCore USB devices on serial ports.

Scans /dev/ttyUSB* and /dev/ttyACM* for devices that respond to
MeshCore serial commands.  Used at startup for plug-and-play support
and by the setup wizard for hardware discovery.

Ports that the USB classifier identifies as known GPS receivers
(u-blox VID 0x1546 etc.) are filtered out before probing so plugging
in a USB GPS stick does not waste 5 s per port on a doomed handshake
or briefly steal the device from gpsd.
"""

from __future__ import annotations

import asyncio
import glob
import logging
from typing import Optional

from src.hal.usb_classifier import PortClass, UsbPortClassifier

logger = logging.getLogger(__name__)

_USB_SERIAL_PATTERNS = ["/dev/ttyUSB*", "/dev/ttyACM*"]
_PROBE_TIMEOUT_SECONDS = 5.0


def find_serial_candidates(
    exclude_ports: frozenset[str] = frozenset(),
) -> list[str]:
    """List USB serial ports that could be MeshCore devices.

    Excludes ports the classifier identifies as known GPS receivers.
    """
    candidates: list[str] = []
    for pattern in _USB_SERIAL_PATTERNS:
        candidates.extend(glob.glob(pattern))

    classifier = UsbPortClassifier()
    gps_ports = {
        info.device
        for info in classifier.list_ports()
        if info.port_class is PortClass.GPS_KNOWN
    }
    if gps_ports:
        skipped = sorted(p for p in candidates if p in gps_ports)
        if skipped:
            logger.info(
                "Skipping known GPS device(s) during MeshCore probe: %s",
                ", ".join(skipped),
            )

    return sorted(
        p
        for p in candidates
        if p not in exclude_ports and p not in gps_ports
    )


async def probe_meshcore_device(
    port: str,
    baud: int = 115200,
    timeout: float = _PROBE_TIMEOUT_SECONDS,
) -> bool:
    """Connect to *port*, verify it responds, and release the probe connection."""
    mc = None
    detected = False
    try:
        from meshcore import MeshCore, EventType

        mc = await asyncio.wait_for(
            MeshCore.create_serial(port, baud),
            timeout=timeout,
        )
        result = await asyncio.wait_for(
            mc.commands.send_device_query(),
            timeout=timeout,
        )
        detected = result.type != EventType.ERROR
    except Exception:
        logger.debug("Port %s is not a MeshCore device", port, exc_info=True)
    finally:
        if mc is not None:
            try:
                # Bound cleanup so an unresponsive companion cannot stall discovery.
                await asyncio.wait_for(mc.disconnect(), timeout=timeout)
            except Exception:
                logger.debug("MeshCore probe cleanup failed on %s", port, exc_info=True)
                detected = False
    return detected


async def detect_meshcore_port(
    exclude_ports: frozenset[str] = frozenset(),
    baud: int = 115200,
) -> Optional[str]:
    """Return the first USB serial port with a responding MeshCore device."""
    candidates = find_serial_candidates(exclude_ports)
    if not candidates:
        return None

    for port in candidates:
        logger.debug("Probing %s for MeshCore device...", port)
        if await probe_meshcore_device(port, baud):
            logger.info("MeshCore device detected on %s", port)
            return port

    return None
