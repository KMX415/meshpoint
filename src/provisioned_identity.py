"""Read a provisioned reporting ID independently of RF identity.

The dashboard probes this path in rollback targets. Ship it only together with
the config loader and server registration using reporting_device_id.
"""

from __future__ import annotations

from pathlib import Path
import stat
from uuid import UUID


def provisioned_device_id(path: Path, device: object) -> str | None:
    """Read the UUID4 saved next to local.yaml by scripts/provision_config.py."""
    if path.name != "local.yaml" or not isinstance(device, dict) or not device:
        return None
    if "device_id" in device:
        return None
    return read_sidecar(path)


def read_sidecar(path: Path) -> str | None:
    sidecar = path.with_name(".device_id")
    try:
        info = sidecar.lstat()
        if not stat.S_ISREG(info.st_mode) or not 36 <= info.st_size <= 38:
            return None
        with sidecar.open("rb") as stream:
            value = stream.read(39).decode("ascii").removesuffix("\n").removesuffix("\r")
        identity = UUID(value)
    except (OSError, ValueError):
        return None
    return value if identity.version == 4 and str(identity) == value else None
