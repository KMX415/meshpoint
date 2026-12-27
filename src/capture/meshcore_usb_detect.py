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
from typing import AbstractSet, Optional

from src.hal.usb_classifier import PortClass, UsbPortClassifier

logger = logging.getLogger(__name__)

_USB_SERIAL_PATTERNS = ["/dev/ttyUSB*", "/dev/ttyACM*"]
_PROBE_TIMEOUT_SECONDS = 5.0


def ports_used_by_other_services(config) -> frozenset[str]:
    """Serial ports the config assigns to something other than MeshCore."""
    ports = []
    if "serial" in config.capture.sources:
        ports += [dev.serial_port for dev in config.capture.serial] or [
            config.capture.serial_port
        ]
    # The relay only opens its own port when native transmit is off.
    if config.relay.enabled and not config.transmit.enabled:
        ports.append(config.relay.serial_port)
    return frozenset(port.strip() for port in ports if port and port.strip())


def is_same_port(port: str, others: AbstractSet[str]) -> bool:
    """Whether *port* is one of *others*, following /dev/serial/by-id links."""
    return os.path.realpath(port) in {os.path.realpath(p) for p in others}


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
        if not is_same_port(p, exclude_ports) and p not in gps_ports
    )


async def probe_meshcore_device(
    port: str,
    baud: int = 115200,
    timeout: float = _PROBE_TIMEOUT_SECONDS,
    compatibility: str = "automatic",
    expected_key: Optional[str] = None,
    others: Optional[set[str]] = None,
) -> bool:
    """Connect to *port*, verify it responds, and release the probe connection.

    With *expected_key*, only the companion with that public key counts. A
    port where another companion answered is added to *others*.
    """
    mc = None
    detected = False
    try:
        from meshcore import MeshCore, EventType
        from src.capture.meshcore_serial import create_serial_connection, serial_identity

        # Retain ownership before connecting: a failed connect can leave the
        # SDK dispatcher and the port open.
        connection = create_serial_connection(port, baud, compatibility=compatibility)
        mc = MeshCore(connection)
        info = await asyncio.wait_for(mc.connect(), timeout=timeout)
        if info is None:
            return False
        if expected_key and serial_identity(info) != expected_key:
            if others is not None:
                others.add(port)
            logger.info("Port %s is a different MeshCore companion, skipping", port)
            return False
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
            finally:
                # disconnect() skips the transport if connect() never finished,
                # and can be cut short before it ends the dispatcher task.
                mc.stop()
                await connection.disconnect()
    return detected


async def detect_meshcore_port(
    exclude_ports: frozenset[str] = frozenset(),
    baud: int = 115200,
    compatibility: str = "automatic",
    expected_key: Optional[str] = None,
    others: Optional[set[str]] = None,
) -> Optional[str]:
    """Return the first USB serial port with a responding MeshCore device.

    With *expected_key*, only the companion with that public key counts. Ports
    where another companion answered are added to *others*.
    """
    candidates = find_serial_candidates(exclude_ports)
    if not candidates:
        return None

    for port in candidates:
        # Links can move while the ports before this one are probed.
        if is_same_port(port, exclude_ports):
            continue
        logger.debug("Probing %s for MeshCore device...", port)
        if await probe_meshcore_device(
            port, baud, compatibility=compatibility, expected_key=expected_key,
            others=others,
        ):
            logger.info("MeshCore device detected on %s", port)
            return port

    return None
