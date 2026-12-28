"""Storage, capture, relay, and radio advanced settings."""

from __future__ import annotations

import logging
import os
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.audit import AuditLogWriter
from src.api.audit.dependencies import get_audit_writer
from src.api.auth.dependencies import require_admin
from src.api.auth.jwt_session import SessionClaims
from src.config import AppConfig, save_section_to_yaml
from src.platform_guards import is_gateway_platform

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/config", tags=["config"])

_config: AppConfig | None = None
_meshcore_sources = ()


def init_routes(config: AppConfig, meshcore_sources=()) -> None:
    global _config, _meshcore_sources
    _config = config
    _meshcore_sources = tuple(meshcore_sources)


def reset_routes() -> None:
    global _config, _meshcore_sources
    _config = None
    _meshcore_sources = ()


class StorageUpdate(BaseModel):
    max_packets_retained: Optional[int] = Field(None, ge=1000, le=10_000_000)
    max_telemetry_retained: Optional[int] = Field(None, ge=1000, le=10_000_000)
    cleanup_interval_seconds: Optional[int] = Field(None, ge=60, le=86400)


class MeshcoreUsbUpdate(BaseModel):
    serial_port: Optional[str] = None
    baud_rate: Optional[int] = Field(None, ge=9600, le=921600)
    auto_detect: Optional[bool] = None
    serial_compatibility: Literal["automatic", "library_default"] | None = None
    companion_boot_time: Optional[float] = Field(None, ge=2, le=60, allow_inf_nan=False)
    enable_source: Optional[bool] = None


class SerialDeviceEntry(BaseModel):
    label: str = ""
    serial_port: Optional[str] = None
    serial_baud: int = Field(115200, ge=9600, le=921600)


class SerialDevicesUpdate(BaseModel):
    devices: list[SerialDeviceEntry] = Field(..., min_length=0, max_length=4)
    enable_source: Optional[bool] = None


class RelayUpdate(BaseModel):
    enabled: Optional[bool] = None
    serial_port: Optional[str] = None
    serial_baud: Optional[int] = Field(None, ge=9600, le=921600)
    max_relay_per_minute: Optional[int] = Field(None, ge=0, le=600)
    burst_size: Optional[int] = Field(None, ge=1, le=50)
    min_relay_rssi: Optional[float] = Field(None, ge=-150, le=0)
    max_relay_rssi: Optional[float] = Field(None, ge=-150, le=0)


class RadioAdvancedUpdate(BaseModel):
    spectral_scan_interval_seconds: Optional[float] = Field(None, ge=0, le=3600)
    sx1261_spi_path: Optional[str] = None


@router.put("/storage")
async def update_storage(
    req: StorageUpdate,
    _claims: SessionClaims = Depends(require_admin),
    audit: AuditLogWriter = Depends(get_audit_writer),
):
    if _config is None:
        raise HTTPException(503, "Config not loaded")

    updates: dict = {}
    storage = _config.storage
    restart_needed = False

    if req.max_packets_retained is not None:
        storage.max_packets_retained = req.max_packets_retained
        updates["max_packets_retained"] = req.max_packets_retained
    if req.max_telemetry_retained is not None:
        storage.max_telemetry_retained = req.max_telemetry_retained
        updates["max_telemetry_retained"] = req.max_telemetry_retained
    if req.cleanup_interval_seconds is not None:
        storage.cleanup_interval_seconds = req.cleanup_interval_seconds
        updates["cleanup_interval_seconds"] = req.cleanup_interval_seconds

    if not updates:
        return {"saved": False, "restart_required": False}

    with audit.timed_action(
        user=_claims.subject, action="config.storage_update", params=updates
    ):
        try:
            save_section_to_yaml("storage", updates)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

    return {"saved": True, "restart_required": restart_needed, "updates": updates}


def _serial_ports():
    from src.hal.usb_classifier import list_serial_ports_with_stable_paths

    try:
        return list_serial_ports_with_stable_paths()
    except OSError as exc:
        raise HTTPException(503, "Could not check USB devices. Rescan and try again.") from exc


def _validate_meshcore_pin(config: AppConfig, pin: str) -> None:
    """Compare aliases without opening a port or requiring the radio to be online."""
    from src.hal.usb_classifier import PortClass

    if "\x00" in pin:
        raise HTTPException(400, "Invalid serial path")

    # Resolve for comparison only. Persist the selected alias exactly as supplied.
    target = os.path.normcase(os.path.realpath(pin))
    aliases = {pin}
    for port in _serial_ports():
        paths = {port.device, port.by_id, port.by_path, port.stable_path}
        if pin not in paths and target != os.path.normcase(os.path.realpath(port.device)):
            continue
        if port.port_class is PortClass.GPS_KNOWN:
            raise HTTPException(409, "This port belongs to a GPS receiver.")
        if pin == port.by_id and port.by_id_ambiguous:
            raise HTTPException(409, "Multiple devices share this USB ID. Select a USB socket instead.")
        aliases.update(p for p in paths if p)

    def matches(path: str | None) -> bool:
        return bool(path) and (path in aliases or os.path.normcase(os.path.realpath(path)) == target)

    capture = config.capture
    if "serial" in (capture.sources or []):
        serial = [d.serial_port for d in capture.serial] or [capture.serial_port]
        if any(matches(p) for p in serial):
            raise HTTPException(409, "This port is assigned to Meshtastic serial capture.")
    if config.relay.enabled and not config.transmit.enabled and matches(config.relay.serial_port):
        raise HTTPException(409, "This port is assigned to the Meshtastic USB relay.")


@router.put("/capture/meshcore-usb")
async def update_meshcore_usb(
    req: MeshcoreUsbUpdate,
    _claims: SessionClaims = Depends(require_admin),
    audit: AuditLogWriter = Depends(get_audit_writer),
):
    if _config is None:
        raise HTTPException(503, "Config not loaded")

    mc_usb = _config.capture.meshcore_usb
    usb_updates: dict = {}
    capture_updates: dict = {}
    if req.serial_port is not None:
        usb_updates["serial_port"] = req.serial_port.strip() or None
    for key in ("baud_rate", "auto_detect", "companion_boot_time", "serial_compatibility"):
        value = getattr(req, key)
        if value is not None:
            usb_updates[key] = value

    sources = list(_config.capture.sources or [])
    has_usb = "meshcore_usb" in sources
    if req.enable_source is not None:
        if req.enable_source and not has_usb:
            sources.append("meshcore_usb")
            capture_updates["sources"] = sources
        elif not req.enable_source and has_usb:
            sources = [s for s in sources if s != "meshcore_usb"]
            capture_updates["sources"] = sources

    if not usb_updates and not capture_updates:
        return {"saved": False, "restart_required": False}

    pin = usb_updates.get("serial_port", mc_usb.serial_port)
    if pin and mc_usb.connection_type == "serial":
        # Gateway auto-detect also activates an unlisted source at startup.
        gateway = is_gateway_platform(_config)
        active = has_usb or (gateway and mc_usb.auto_detect)
        auto = usb_updates.get("auto_detect", mc_usb.auto_detect)
        will_be_active = "meshcore_usb" in sources or (gateway and auto)
        if pin != mc_usb.serial_port or (will_be_active and not active):
            _validate_meshcore_pin(_config, pin)

    with audit.timed_action(
        user=_claims.subject,
        action="config.meshcore_usb_update",
        params={"usb": usb_updates, "capture": capture_updates},
    ):
        try:
            updates = dict(capture_updates)
            if usb_updates:
                updates["meshcore_usb"] = usb_updates
            save_section_to_yaml("capture", updates, merge_subsection="meshcore_usb")
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

    # Settings take effect on restart. End public observation of the old
    # session immediately, even if the operator later changes their mind.
    if capture_updates or any(getattr(mc_usb, k) != v for k, v in usb_updates.items()):
        for source in _meshcore_sources:
            source.set_public_log_callback(None)
    for key, value in usb_updates.items():
        setattr(mc_usb, key, value)
    if capture_updates:
        _config.capture.sources = sources
    return {"saved": True, "restart_required": True}


@router.put("/relay")
async def update_relay(
    req: RelayUpdate,
    _claims: SessionClaims = Depends(require_admin),
    audit: AuditLogWriter = Depends(get_audit_writer),
):
    if _config is None:
        raise HTTPException(503, "Config not loaded")

    updates: dict = {}
    relay = _config.relay
    restart_needed = False

    if req.enabled is not None:
        relay.enabled = req.enabled
        updates["enabled"] = req.enabled
        restart_needed = True
    if req.serial_port is not None:
        relay.serial_port = req.serial_port.strip() or None
        updates["serial_port"] = relay.serial_port
        restart_needed = True
    if req.serial_baud is not None:
        relay.serial_baud = req.serial_baud
        updates["serial_baud"] = req.serial_baud
    if req.max_relay_per_minute is not None:
        relay.max_relay_per_minute = req.max_relay_per_minute
        updates["max_relay_per_minute"] = req.max_relay_per_minute
    if req.burst_size is not None:
        relay.burst_size = req.burst_size
        updates["burst_size"] = req.burst_size
    if req.min_relay_rssi is not None:
        relay.min_relay_rssi = req.min_relay_rssi
        updates["min_relay_rssi"] = req.min_relay_rssi
    if req.max_relay_rssi is not None:
        if req.max_relay_rssi <= relay.min_relay_rssi:
            raise HTTPException(400, "max_relay_rssi must be greater than min_relay_rssi")
        relay.max_relay_rssi = req.max_relay_rssi
        updates["max_relay_rssi"] = req.max_relay_rssi

    if not updates:
        return {"saved": False, "restart_required": False}

    with audit.timed_action(
        user=_claims.subject, action="config.relay_update", params=updates
    ):
        try:
            save_section_to_yaml("relay", updates)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

    return {"saved": True, "restart_required": restart_needed, "updates": updates}


@router.put("/capture/serial-devices")
async def update_serial_devices(
    req: SerialDevicesUpdate,
    _claims: SessionClaims = Depends(require_admin),
    audit: AuditLogWriter = Depends(get_audit_writer),
):
    """Replace the Meshtastic USB serial device list (up to 4 entries)."""
    from src.config import SerialDeviceConfig

    if _config is None:
        raise HTTPException(503, "Config not loaded")

    # Drop empty UI rows. A missing port would auto-open the first USB
    # serial device and collide with a sibling stick (exclusive lock).
    new_devices = [
        SerialDeviceConfig(
            label=d.label.strip(),
            serial_port=port,
            serial_baud=d.serial_baud,
        )
        for d in req.devices
        for port in [(d.serial_port or "").strip() or None]
        if port
    ]
    _config.capture.serial = new_devices
    if new_devices:
        _config.capture.serial_port = new_devices[0].serial_port
        _config.capture.serial_baud = new_devices[0].serial_baud

    devices_list = [_serial_device_dict(d) for d in new_devices]
    yaml_updates: dict = {"serial": devices_list}
    if new_devices:
        yaml_updates["serial_port"] = new_devices[0].serial_port
        yaml_updates["serial_baud"] = new_devices[0].serial_baud
    capture_updates: dict = {}

    sources = list(_config.capture.sources or [])
    if req.enable_source is not None:
        has_serial = "serial" in sources
        if req.enable_source and not has_serial:
            sources.append("serial")
            capture_updates["sources"] = sources
            _config.capture.sources = sources
        elif not req.enable_source and has_serial:
            sources = [s for s in sources if s != "serial"]
            capture_updates["sources"] = sources
            _config.capture.sources = sources

    with audit.timed_action(
        user=_claims.subject,
        action="config.serial_devices_update",
        params={"devices": devices_list},
    ):
        try:
            save_section_to_yaml("capture", {**yaml_updates, **capture_updates})
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

    return {"saved": True, "restart_required": True}


@router.get("/serial-ports")
async def list_serial_ports(
    _claims: SessionClaims = Depends(require_admin),
):
    """Connected USB-serial devices for the Configuration port picker."""
    from src.hal.usb_classifier import serial_port_held_hint

    ports = _serial_ports()
    return {
        "ports": [
            {
                "device": p.device,
                "stable_path": p.stable_path,
                "by_id": p.by_id,
                "by_id_ambiguous": p.by_id_ambiguous,
                "by_path": p.by_path,
                "description": p.description,
                "vid": f"{p.vid:04x}" if p.vid is not None else None,
                "pid": f"{p.pid:04x}" if p.pid is not None else None,
                "port_class": p.port_class.value,
                "held_hint": serial_port_held_hint(p.port_class),
            }
            for p in ports
        ]
    }


@router.put("/radio/advanced")
async def update_radio_advanced(
    req: RadioAdvancedUpdate,
    _claims: SessionClaims = Depends(require_admin),
    audit: AuditLogWriter = Depends(get_audit_writer),
):
    if _config is None:
        raise HTTPException(503, "Config not loaded")

    updates: dict = {}
    radio = _config.radio
    restart_needed = False

    if req.spectral_scan_interval_seconds is not None:
        radio.spectral_scan_interval_seconds = req.spectral_scan_interval_seconds
        updates["spectral_scan_interval_seconds"] = req.spectral_scan_interval_seconds
        restart_needed = True
    if req.sx1261_spi_path is not None:
        path = req.sx1261_spi_path.strip()
        radio.sx1261_spi_path = path
        updates["sx1261_spi_path"] = path
        restart_needed = True

    if not updates:
        return {"saved": False, "restart_required": False}

    with audit.timed_action(
        user=_claims.subject, action="config.radio_advanced_update", params=updates
    ):
        try:
            save_section_to_yaml("radio", updates)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

    return {"saved": True, "restart_required": restart_needed, "updates": updates}


def _serial_device_dict(dev) -> dict:
    return {
        "serial_port": dev.serial_port,
        "serial_baud": dev.serial_baud,
        "label": dev.label,
    }
