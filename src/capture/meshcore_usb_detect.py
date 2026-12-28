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
import os
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Optional

from src.hal.usb_classifier import UsbPortClassifier

if TYPE_CHECKING:
    from src.config import AppConfig

logger = logging.getLogger(__name__)

_USB_SERIAL_PATTERNS = ["/dev/ttyUSB*", "/dev/ttyACM*"]
_PROBE_TIMEOUT_SECONDS = 5.0


def reserved_serial_ports(config: AppConfig) -> frozenset[str]:
    """Keep configured aliases intact so changes to their targets are followed."""
    capture = config.capture
    ports = []
    if "serial" in (capture.sources or []):
        ports = [device.serial_port for device in capture.serial] or [capture.serial_port]
    if config.relay.enabled and not config.transmit.enabled:
        ports.append(config.relay.serial_port)
    return frozenset(path.strip() for path in ports if path and path.strip())


def _target(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _blocked_targets(exclude_ports: frozenset[str]) -> set[str]:
    gps = UsbPortClassifier().known_gps_devices()
    return {_target(path) for path in (*exclude_ports, *gps)}


def serial_port_available(
    port: str | None, exclude_ports: frozenset[str] = frozenset(),
) -> bool:
    """Recheck ownership before opening or resetting even a previously safe port."""
    if not port:
        return False
    try:
        blocked = _blocked_targets(exclude_ports)
        return _target(port) not in blocked
    except Exception:
        logger.warning("Cannot verify USB port ownership, skipping access", exc_info=True)
        return False


def find_serial_candidates(
    exclude_ports: frozenset[str] = frozenset(),
) -> list[str]:
    """List USB serial ports that could be MeshCore devices.

    Excludes ports the classifier identifies as known GPS receivers.
    """
    try:
        candidates = [p for pattern in _USB_SERIAL_PATTERNS for p in glob.glob(pattern)]
        if not candidates:
            return []
        blocked = _blocked_targets(exclude_ports)
        return sorted(p for p in candidates if _target(p) not in blocked)
    except Exception:
        logger.warning("Cannot verify USB port ownership, skipping scan", exc_info=True)
        return []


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
    *,
    candidates: Iterable[str] | None = None,
    probe: Callable[[str], Awaitable[bool]] | None = None,
) -> Optional[str]:
    """Select a safe companion, optionally retaining the caller's probe connection."""
    if candidates is None:
        candidates = find_serial_candidates(exclude_ports)

    for port in candidates:
        # Earlier probes can take seconds. USB aliases and owners may have changed.
        if not serial_port_available(port, exclude_ports):
            continue
        logger.debug("Probing %s for MeshCore device...", port)
        detected = await probe(port) if probe is not None else await probe_meshcore_device(port, baud)
        if detected:
            logger.info("MeshCore device detected on %s", port)
            return port

    return None
