"""MeshCore serial transport with per-connection boot-line handling."""

import os
import re


def serial_identity(event) -> str | None:
    """Read a full companion key from this handshake, never from a USB path."""
    from meshcore import EventType

    payload = getattr(event, "payload", None)
    if getattr(event, "type", None) != EventType.SELF_INFO or not isinstance(payload, dict):
        return None
    key = payload.get("public_key")
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", key) or key == "0" * 64:
        return None
    return key.lower()


def create_serial_connection(port: str, baud_rate: int, *, compatibility: str = "automatic"):
    """Use the library unchanged only when explicitly requested."""
    from meshcore.serial_cx import SerialConnection

    if compatibility == "library_default":
        return SerialConnection(port, baud_rate)
    if compatibility != "automatic":
        raise ValueError("Invalid MeshCore serial compatibility mode")

    from serial.tools import list_ports

    # Apply the verified workaround to CP210x USB bridges. Native USB CDC
    # devices can require asserted DTR; preserve their library behavior.
    selected = os.path.normcase(os.path.realpath(port))
    cp210x = any(
        item.vid == 0x10C4 and item.pid in (0xEA60, 0xEA70, 0xEA71)
        and os.path.normcase(os.path.realpath(item.device)) == selected
        for item in list_ports.comports()
    )
    if not cp210x:
        return SerialConnection(port, baud_rate, cx_dly=0.1)

    class ReleasedControlConnection(SerialConnection):
        class MCSerialClientProtocol(SerialConnection.MCSerialClientProtocol):
            def connection_made(self, transport):
                super().connection_made(transport)
                # On some ESP32 USB bridges asserted DTR can hold
                # BOOT and activate the firmware's startup rescue console.
                serial_port = getattr(transport, "serial", None)
                if serial_port is not None:
                    serial_port.dtr = False

    return ReleasedControlConnection(port, baud_rate, cx_dly=0.1)
