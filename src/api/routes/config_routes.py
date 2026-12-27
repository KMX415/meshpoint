"""REST API endpoints for Meshpoint configuration.

Provides read/write access to radio, transmit, channel, and identity
settings. Runtime-safe changes apply immediately; RX-affecting changes
flag restart_required in the response.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from copy import deepcopy
from typing import Literal, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from src.api.audit.dependencies import get_audit_writer
from src.api.auth.dependencies import require_admin, require_auth
from src.api.auth.jwt_session import ROLE_ADMIN, SessionClaims
from src.api.routes import (
    config_enrichment,
    mqtt_config_routes,
    nodeinfo_routes,
    position_broadcast_routes,
    telemetry_broadcast_routes,
)
from src.config import AppConfig, save_section_to_yaml, save_additional_receive
from src.radio.additional_receive import AdditionalReceive, preview_receive
from src.decode.crypto_service import CryptoService
from src.config_export import build_quick_deploy_export
from src.models.device_identity import DeviceIdentity
from src.radio.presets import (
    REGION_DEFAULTS,
    SUPPORTED_REGIONS,
    all_presets_list,
    get_preset,
    preset_from_params,
)
from src.transmit.duty_cycle import resolve_max_duty_percent
from src.meshcore_keys import companion_secret, meshcore_channel_secret

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/config", tags=["config"])

_config: AppConfig | None = None
_crypto = None
_tx_service = None
_identity: DeviceIdentity | None = None
_channel_hash_resolver = None
_serial_sources: list = []
_bridge_status_provider = None
_meshcore_sources: list = []
_receive_status_provider = None


def set_receive_status_provider(provider):
    global _receive_status_provider
    _receive_status_provider = provider


def _receive_preview(settings, radio=None):
    if _config is None:
        raise HTTPException(503, "Configuration unavailable")
    if _is_node_platform():
        raise HTTPException(409, "Additional receive networks require an SX1302 concentrator")
    try:
        return preview_receive(radio or _config.radio, settings)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/additional-receive")
async def get_additional_receive(_claims=Depends(require_admin)):
    preview = _receive_preview(_config.additional_receive if _config else {})
    active = _receive_status_provider() if _receive_status_provider else None
    return {**preview, "active": active,
            "restart_required": bool(active and (active["revision"] != preview["revision"] or active.get("error")))}


@router.post("/additional-receive/preview")
async def preview_additional_receive(req: AdditionalReceive, _claims=Depends(require_admin)):
    return _receive_preview(req.model_dump())


@router.put("/additional-receive")
async def update_additional_receive(req: AdditionalReceive, _claims=Depends(require_admin)):
    preview = _receive_preview(req.model_dump())
    # Save only. The live HAL and main TX configuration are untouched until restart.
    try:
        save_additional_receive(req.model_dump())
    except OSError as exc:
        raise HTTPException(500, "Could not save receive networks; previous file preserved") from exc
    _config.additional_receive = req.model_dump()
    return {**preview, "saved": True, "restart_required": True}



class DisplayUnits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    temperature: Literal["fahrenheit", "celsius"]
    distance: Literal["imperial", "metric"]


@router.get("/dashboard/display-units", response_model=DisplayUnits | None)
async def get_display_units(claims: SessionClaims = Depends(require_auth)):
    if _config is None:
        raise HTTPException(503, "Config not loaded")
    return _config.dashboard.display_units


@router.put("/dashboard/display-units")
async def update_display_units(
    req: DisplayUnits,
    claims: SessionClaims = Depends(require_admin),
    audit=Depends(get_audit_writer),
):
    if _config is None:
        raise HTTPException(503, "Config not loaded")
    units = req.model_dump()
    with audit.timed_action(user=claims.subject, action="config.display_units", params=units):
        try:
            save_section_to_yaml("dashboard", {"display_units": units})
        except OSError as exc:
            raise HTTPException(500, "Could not save display units") from exc
        _config.dashboard.display_units = units
    return {"saved": True, "restart_required": False}


class DashboardUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    map_tile_url: StrictStr = Field(min_length=1, max_length=2048)

    @field_validator("map_tile_url")
    @classmethod
    def validate_map_tile_url(cls, value: str) -> str:
        if any(char.isspace() or ord(char) < 32 for char in value) or "\\" in value:
            raise ValueError("Tile URL must not contain whitespace or backslashes")
        if not all(token in value for token in ("{z}", "{x}", "{y}")):
            raise ValueError("Tile URL must include {z}, {x}, and {y}")
        parsed = urlsplit(value)
        local = value.startswith("/") and not value.startswith("//")
        remote = parsed.scheme in ("http", "https") and bool(parsed.hostname)
        if not (local or remote) or parsed.username or parsed.password or parsed.fragment:
            raise ValueError("Use a local path or HTTP(S) tile URL without credentials or fragments")
        return value


@router.put("/dashboard")
async def update_dashboard(
    req: DashboardUpdate,
    claims: SessionClaims = Depends(require_admin),
    audit=Depends(get_audit_writer),
):
    if _config is None:
        raise HTTPException(503, "Config not loaded")
    updates = {"map_tile_url": req.map_tile_url}
    # Tile URLs may contain provider tokens; do not include the URL in the audit log.
    with audit.timed_action(user=claims.subject, action="config.dashboard",
                            params={"fields": list(updates)}):
        try:
            save_section_to_yaml("dashboard", updates)
        except OSError as exc:
            raise HTTPException(500, "Could not save map tile source") from exc
        _config.dashboard.map_tile_url = req.map_tile_url
    return {"saved": True, "restart_required": False, "updates": updates}


def init_routes(
    config: AppConfig,
    crypto=None,
    tx_service=None,
    identity: DeviceIdentity | None = None,
    channel_hash_resolver=None,
    serial_sources: list | None = None,
    bridge_status_provider=None,
    meshcore_sources: list | None = None,
) -> None:
    global _config, _crypto, _tx_service, _identity, _channel_hash_resolver
    global _serial_sources, _meshcore_sources, _bridge_status_provider
    _config = config
    _crypto = crypto
    _tx_service = tx_service
    _identity = identity
    _bridge_status_provider = bridge_status_provider
    _channel_hash_resolver = channel_hash_resolver
    _serial_sources = serial_sources or []
    _meshcore_sources = meshcore_sources or []


def _serial_status_entry(src) -> dict:
    """Topbar / config status for one Meshtastic USB serial source."""
    from src.radio.channel_frequency import resolve_frequency_mhz

    info = src.get_radio_info() if hasattr(src, "get_radio_info") else {}
    own_node_num = info.get("own_node_num")
    link = src.link_status() if hasattr(src, "link_status") else {}
    if not isinstance(link, dict):
        link = {}
    return {
        "name": src.name,
        "connected": bool(getattr(src, "connected", False)),
        "frequency_mhz": resolve_frequency_mhz(
            region=info.get("region"),
            channel_num=info.get("channel_num"),
            bandwidth_khz=info.get("bandwidth_khz") or 250.0,
            channel_name=info.get("channel_name"),
            modem_preset=info.get("modem_preset"),
            use_preset=info.get("use_preset", True),
            frequency_offset=info.get("frequency_offset") or 0.0,
            override_frequency=info.get("override_frequency") or 0.0,
        ),
        **info,
        "own_node_id_hex": (
            f"{own_node_num:08x}" if own_node_num is not None else None
        ),
        "reconnecting": bool(link.get("reconnecting")),
        "link_phase": link.get("link_phase"),
        "retry_in_s": int(link.get("retry_in_s") or 0),
    }


def _refresh_channel_hash_map() -> None:
    """Rebuild inbound broadcast routing after live channel key changes."""
    if _channel_hash_resolver is None or _crypto is None or _config is None:
        return
    _channel_hash_resolver.rebuild(
        _crypto,
        _config.meshtastic.primary_channel_name,
        _config.meshtastic.channel_keys,
    )


def _is_node_platform() -> bool:
    return _config is not None and _config.device.platform == "node"


def _pimesh_meshtastic_bridge():
    from src.radio.pimesh_runtime import provisioned

    if _config is None or not provisioned(_config) or _config.device.radio_protocol != "meshtastic":
        return None
    source = _bridge_status_provider() if _bridge_status_provider else None
    if source is None or not source.is_running:
        raise HTTPException(503, "PiMesh Meshtastic radio is not connected")
    return source


def _node_gateway_only_detail() -> str:
    return (
        "On WisMesh Node, use Configuration → WisMesh radio or "
        "PUT /api/meshtasticd/radio instead."
    )


@router.get("")
async def get_config(claims: SessionClaims = Depends(require_auth)):
    """Full configuration summary for the Radio / Configuration tabs.

    Channel secrets (Meshtastic PSKs, MeshCore keys) are only included
    for admins; viewer sessions get the same shape with blanked keys.
    """
    if _config is None:
        raise HTTPException(503, "Config not loaded")

    radio = _config.radio
    tx = _config.transmit
    relay = _config.relay
    mt = _config.meshtastic

    current_preset = preset_from_params(
        radio.spreading_factor, radio.bandwidth_khz, radio.coding_rate
    )

    channels = _build_channel_list(mt)

    mc_status = {
        "connected": False,
        "capture_connected": any(bool(src.connected) for src in _meshcore_sources),
        "companion_name": "",
        "radio": {},
        "companion_expected": "meshcore_usb" in (_config.capture.sources or []),
        "status_note": "",
    }
    if _tx_service and hasattr(_tx_service, "_meshcore_tx"):
        mc_tx = _tx_service._meshcore_tx
        if mc_tx and mc_tx.connected:
            mc_status["connected"] = True
            try:
                radio_info = await mc_tx.get_radio_info()
                if radio_info:
                    mc_status["companion_name"] = radio_info.name
                    mc_status["radio"] = {
                        "frequency_mhz": radio_info.frequency_mhz,
                        "bandwidth_khz": radio_info.bandwidth_khz,
                        "spreading_factor": radio_info.spreading_factor,
                        "tx_power": radio_info.tx_power,
                    }
            except Exception:
                pass
    if not mc_status["connected"] and not tx.enabled:
        mc_status["status_note"] = "transmit_disabled"
    mc_tx = getattr(_tx_service, "_meshcore_tx", None)
    mc_status["channel_keys"] = [
        {
            "name": name,
            "key_hex": _meshcore_key_hex_for_response(key),
            "key_unavailable": companion_secret(name, key) is None,
            "slot_unverified": bool(mc_status["connected"] and not mc_tx.channel_available(slot)),
        }
        for slot, (name, key) in enumerate(_config.meshcore.channel_keys.items(), 1)
    ]
    mc_status['tx_enabled'] = _config.meshcore.tx_enabled

    duty_info = {"used_percent": 0.0, "remaining_ms": 0}
    if _tx_service and hasattr(_tx_service, "_duty"):
        duty = _tx_service._duty
        if duty:
            duty_info["used_percent"] = round(duty.current_usage_percent(), 2)
            duty_info["remaining_ms"] = duty.remaining_budget_ms()

    if tx.node_id:
        resolved_node_id = tx.node_id
        node_id_source = "config"
    elif _tx_service is not None and getattr(_tx_service, "source_node_id", 0):
        resolved_node_id = _tx_service.source_node_id
        node_id_source = getattr(_tx_service, "node_id_source", "derived")
    else:
        resolved_node_id = 0
        node_id_source = "unset"

    node_id_hex = f"!{resolved_node_id:08x}" if resolved_node_id else ""

    payload = {
        "radio": {
            "region": radio.region,
            "frequency_mhz": radio.frequency_mhz,
            "spreading_factor": radio.spreading_factor,
            "bandwidth_khz": radio.bandwidth_khz,
            "coding_rate": radio.coding_rate,
            "sync_word": f"0x{radio.sync_word:02X}",
            "preamble_length": radio.preamble_length,
            "current_preset": current_preset,
        },
        "transmit": {
            "enabled": tx.enabled,
            "node_id": resolved_node_id,
            "node_id_hex": node_id_hex,
            "node_id_source": node_id_source,
            "tx_power_dbm": tx.tx_power_dbm,
            "max_duty_cycle_percent": resolve_max_duty_percent(
                radio.region, tx.max_duty_cycle_percent
            ),
            "max_duty_cycle_source": (
                "config" if tx.max_duty_cycle_percent is not None else "auto"
            ),
            "long_name": tx.long_name,
            "short_name": tx.short_name,
            "hop_limit": tx.hop_limit,
            "relay": {
                "enabled": relay.enabled,
                "max_relay_per_minute": relay.max_relay_per_minute,
            },
        },
        "relay": {
            "enabled": relay.enabled,
            "max_relay_per_minute": relay.max_relay_per_minute,
        },
        "nodeinfo": nodeinfo_routes.build_nodeinfo_status(tx.nodeinfo),
        "position": position_broadcast_routes.build_position_status(
            tx.position
        ),
        "telemetry": telemetry_broadcast_routes.build_telemetry_status(
            tx.telemetry
        ),
        "mqtt": mqtt_config_routes.build_mqtt_status(
            _config.mqtt, _config.device.device_name or "meshpoint"
        ),
        "mqtt_secondary": mqtt_config_routes.build_mqtt_status(
            _config.mqtt_secondary, _config.device.device_name or "meshpoint"
        ),
        "channels": channels,
        "meshcore": mc_status,
        "serial": [_serial_status_entry(src) for src in _serial_sources],
        "duty_cycle": duty_info,
        "presets": all_presets_list(),
        "regions": [
            {"id": r, "name": d["name"], "frequency_mhz": d["frequency_mhz"]}
            for r, d in REGION_DEFAULTS.items()
        ],
    }
    enriched = await asyncio.to_thread(config_enrichment.enrich_config_payload, _config, payload, bridge_status_provider=_bridge_status_provider)
    if enriched.get('platform_ui', {}).get('variant') == 'pimesh':
        if _config.device.radio_protocol == 'meshtastic':
            live = enriched.get('meshtasticd_runtime', {})
            if live.get('bridge_connected'):
                for field in ('frequency_mhz', 'spreading_factor', 'bandwidth_khz'):
                    enriched['radio'][field] = live.get(field, 0)
                enriched['radio']['current_preset'] = live.get('modem_preset', '')
                enriched['transmit']['long_name'] = live.get('long_name', '')
                enriched['transmit']['short_name'] = live.get('short_name', '')
        elif mc_status.get('connected'):
            enriched['radio'].update(mc_status.get('radio', {}))
            enriched['radio']['current_preset'] = 'MESHCORE'
    try:
        source = _pimesh_meshtastic_bridge()
        if source is not None:
            ok, result = await asyncio.to_thread(source.request_read_channels)
            if ok:
                enriched["channels"] = result
            else:
                enriched["channels"] = []
                enriched["channels_error"] = "Radio channel read failed"
    except HTTPException:
        enriched["channels"] = []
        enriched["channels_error"] = "Radio is disconnected"
    if claims.role != ROLE_ADMIN:
        _redact_channel_secrets(enriched)
    return enriched


def _redact_channel_secrets(payload: dict) -> None:
    """Blank channel keys in-place for non-admin callers."""
    for ch in payload.get("channels") or []:
        ch["psk_b64"] = ""
    for ck in (payload.get("meshcore") or {}).get("channel_keys") or []:
        ck["key_hex"] = ""


@router.get("/export")
async def export_quick_deploy():
    """Public channel parameters + Meshtastic QR URL (no private PSKs)."""
    if _config is None:
        raise HTTPException(503, "Config not loaded")
    try:
        return build_quick_deploy_export(_config)
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(
            422, "Quick Deploy cannot export these radio settings. Check the region, frequency and modem."
        ) from exc


class RelaySettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    max_relay_per_minute: Optional[int] = None


class TransmitUpdate(BaseModel):
    enabled: Optional[bool] = None
    tx_power_dbm: Optional[int] = None
    max_duty_cycle_percent: Optional[float] = None
    hop_limit: Optional[int] = None
    relay: Optional[RelaySettingsUpdate] = None


@router.put("/transmit")
async def update_transmit(
    req: TransmitUpdate,
    _claims: SessionClaims = Depends(require_admin),
):
    """Update TX settings. Some changes require a restart."""
    if _config is None:
        raise HTTPException(503, "Config not loaded")
    if _is_node_platform():
        raise HTTPException(409, _node_gateway_only_detail())

    updates: dict = {}
    relay_updates: dict = {}
    tx = _config.transmit
    from src.radio.additional_regions import validate_tx_power
    target_enabled = req.enabled if req.enabled is not None else tx.enabled
    if target_enabled:
        try:
            validate_tx_power(_config.radio.region, req.tx_power_dbm if req.tx_power_dbm is not None else tx.tx_power_dbm)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    relay = _config.relay
    restart_needed = False

    # The dashboard submits the full card even when only the duty limit changed.
    if req.enabled is not None:
        updates["enabled"] = req.enabled
        restart_needed = req.enabled != tx.enabled
    if req.tx_power_dbm is not None:
        if not 0 <= req.tx_power_dbm <= 30:
            raise HTTPException(400, "TX power must be 0-30 dBm")
        updates["tx_power_dbm"] = req.tx_power_dbm
    if req.max_duty_cycle_percent is not None:
        if not 0.1 <= req.max_duty_cycle_percent <= 100:
            raise HTTPException(400, "Duty cycle must be 0.1-100%")
        updates["max_duty_cycle_percent"] = req.max_duty_cycle_percent
    if req.hop_limit is not None:
        if not 0 <= req.hop_limit <= 7:
            raise HTTPException(400, "Hop limit must be 0-7")
        updates["hop_limit"] = req.hop_limit

    if req.relay is not None:
        if req.relay.enabled is not None:
            relay_updates["enabled"] = req.relay.enabled
        if req.relay.max_relay_per_minute is not None:
            if not 0 <= req.relay.max_relay_per_minute <= 600:
                raise HTTPException(400, "Relay rate must be 0-600 per minute")
            relay_updates["max_relay_per_minute"] = req.relay.max_relay_per_minute
        restart_needed = restart_needed or any(
            getattr(relay, field) != value for field, value in relay_updates.items()
        )

    try:
        if updates and relay_updates:
            save_section_to_yaml("transmit", updates, also_merge={"relay": relay_updates})
        elif updates:
            save_section_to_yaml("transmit", updates)
        elif relay_updates:
            save_section_to_yaml("relay", relay_updates)
    except PermissionError as exc:
        raise HTTPException(403, str(exc))

    # Publish the validated settings only after the whole form has been saved.
    for field, value in updates.items():
        setattr(tx, field, value)
    for field, value in relay_updates.items():
        setattr(relay, field, value)
    duty = getattr(_tx_service, "_duty", None)
    if duty is not None and req.max_duty_cycle_percent is not None:
        duty.max_duty_percent = req.max_duty_cycle_percent

    response_updates = dict(updates)
    if relay_updates:
        response_updates["relay"] = relay_updates

    if not response_updates:
        return {"saved": False, "restart_required": False, "updates": {}}

    return {
        "saved": True,
        "restart_required": restart_needed,
        "updates": response_updates,
    }


class IdentityUpdate(BaseModel):
    long_name: Optional[str] = None
    short_name: Optional[str] = None
    node_id: Optional[int] = None


@router.put("/identity")
async def update_identity(
    req: IdentityUpdate,
    _claims: SessionClaims = Depends(require_admin),
):
    """Update node identity. node_id changes need restart."""
    if _config is None:
        raise HTTPException(503, "Config not loaded")
    if _is_node_platform() and (req.long_name is not None or req.short_name is not None):
        raise HTTPException(
            409,
            "On WisMesh Node, save Meshtastic long/short names via "
            "PUT /api/meshtasticd/identity.",
        )

    updates = {}
    tx = _config.transmit
    restart_needed = False

    if req.long_name is not None:
        if len(req.long_name) > 36:
            raise HTTPException(400, "Long name max 36 characters")
        tx.long_name = req.long_name
        updates["long_name"] = req.long_name
        if _identity is not None:
            _identity.long_name = req.long_name
    if req.short_name is not None:
        if len(req.short_name) > 4:
            raise HTTPException(400, "Short name max 4 characters")
        tx.short_name = req.short_name
        updates["short_name"] = req.short_name
        if _identity is not None:
            _identity.short_name = req.short_name
    if req.node_id is not None:
        tx.node_id = req.node_id
        updates["node_id"] = req.node_id
        restart_needed = True

    if updates:
        try:
            save_section_to_yaml("transmit", updates)
        except PermissionError as exc:
            raise HTTPException(403, str(exc))

    return {"saved": True, "restart_required": restart_needed, "updates": updates}


class RadioUpdate(BaseModel):
    region: Optional[str] = None
    preset: Optional[str] = None
    frequency_mhz: Optional[float] = None
    spreading_factor: Optional[int] = None
    bandwidth_khz: Optional[float] = None
    coding_rate: Optional[str] = None


@router.put("/radio")
async def update_radio(
    req: RadioUpdate,
    _claims: SessionClaims = Depends(require_admin),
):
    """Update radio settings. Flags restart_required for RX changes."""
    if _config is None:
        raise HTTPException(503, "Config not loaded")
    if _is_node_platform():
        raise HTTPException(409, _node_gateway_only_detail())

    updates = {}
    radio = _config.radio
    restart_needed = False

    if req.region is not None:
        if req.region not in SUPPORTED_REGIONS:
            raise HTTPException(400, f"Unknown region: {req.region}")
        if req.region != radio.region:
            restart_needed = True
        updates["region"] = req.region

    if req.preset is not None:
        preset = get_preset(req.preset)
        if not preset:
            raise HTTPException(400, f"Unknown preset: {req.preset}")
        updates["spreading_factor"] = preset.spreading_factor
        updates["bandwidth_khz"] = preset.bandwidth_khz
        updates["coding_rate"] = preset.coding_rate
        if (
            preset.spreading_factor != radio.spreading_factor
            or preset.bandwidth_khz != radio.bandwidth_khz
            or preset.coding_rate != radio.coding_rate
        ):
            restart_needed = True
    else:
        if req.spreading_factor is not None:
            if req.spreading_factor != radio.spreading_factor:
                restart_needed = True
            updates["spreading_factor"] = req.spreading_factor
        if req.bandwidth_khz is not None:
            if req.bandwidth_khz != radio.bandwidth_khz:
                restart_needed = True
            updates["bandwidth_khz"] = req.bandwidth_khz
        if req.coding_rate is not None:
            valid_rates = {"4/5", "4/6", "4/7", "4/8"}
            if req.coding_rate not in valid_rates:
                raise HTTPException(400, f"Invalid coding rate: {req.coding_rate}")
            if req.coding_rate != radio.coding_rate:
                restart_needed = True
            updates["coding_rate"] = req.coding_rate

    if req.frequency_mhz is not None:
        if req.frequency_mhz != radio.frequency_mhz:
            restart_needed = True
        updates["frequency_mhz"] = req.frequency_mhz
    elif req.region and req.region in REGION_DEFAULTS and "frequency_mhz" not in updates:
        updates["frequency_mhz"] = REGION_DEFAULTS[req.region]["frequency_mhz"]

    from src.radio.additional_regions import ADDITIONAL_REGIONS
    target_region = updates.get("region", radio.region)
    if target_region in ADDITIONAL_REGIONS:
        from src.radio.additional_regions import validate_tx_power
        if _config.transmit.enabled:
            try:
                validate_tx_power(target_region, _config.transmit.tx_power_dbm)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        from src.hal.concentrator_config import ConcentratorChannelPlan
        try:
            ConcentratorChannelPlan.from_radio_config(
                target_region, updates.get("frequency_mhz", radio.frequency_mhz),
                updates.get("spreading_factor", radio.spreading_factor),
                updates.get("bandwidth_khz", radio.bandwidth_khz),
            )
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc)) from exc
    if updates and _config.additional_receive.get("mode") == "explicit":
        proposed = deepcopy(radio)
        for key, value in updates.items():
            setattr(proposed, key, value)
        _receive_preview(_config.additional_receive, proposed)

    if updates:
        for key, val in updates.items():
            setattr(radio, key, val)
        try:
            save_section_to_yaml("radio", updates)
        except PermissionError as exc:
            raise HTTPException(403, str(exc))

    return {
        "saved": True,
        "restart_required": restart_needed,
        "updates": updates,
    }


class ChannelEntry(BaseModel):
    index: int = -1
    name: str = ""
    psk_b64: str = ""
    enabled: bool = True


class ChannelsUpdate(BaseModel):
    channels: list[ChannelEntry]


@router.put("/channels")
async def update_channels(
    req: ChannelsUpdate,
    _claims: SessionClaims = Depends(require_admin),
):
    """Update channel keys. Applies to crypto at runtime (no restart)."""
    if _config is None:
        raise HTTPException(503, "Config not loaded")

    source = _pimesh_meshtastic_bridge()
    if source is not None:
        ok, result = await asyncio.to_thread(
            source.request_write_channels, [ch.model_dump() for ch in req.channels])
        if not ok:
            raise HTTPException(502, str(result))
        return {"saved": True, "restart_required": False, "channel_count": len(result)}

    channel_keys = {}
    updates = {}
    for ch in req.channels:
        if ch.index == 0:
            updates["primary_channel_name"] = ch.name
        elif ch.enabled and ch.psk_b64:
            try:
                CryptoService.decode_channel_psk(ch.psk_b64)
            except ValueError:
                raise HTTPException(400, f"Invalid Base64 PSK for channel {ch.name!r}") from None
            channel_keys[ch.name] = ch.psk_b64

    updates["channel_keys"] = channel_keys
    try:
        save_section_to_yaml("meshtastic", updates)
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    if "primary_channel_name" in updates:
        _config.meshtastic.primary_channel_name = updates["primary_channel_name"]
    _config.meshtastic.channel_keys = channel_keys

    if _crypto and hasattr(_crypto, "add_channel_key"):
        _crypto.primary_channel_name = _config.meshtastic.primary_channel_name
        _crypto.clear_channel_keys()
        for name, key_b64 in channel_keys.items():
            _crypto.add_channel_key(name, key_b64)
        for name, key_hex in _config.meshcore.channel_keys.items():
            _crypto.add_meshcore_channel_key(name, key_hex)

    _refresh_channel_hash_map()

    return {
        "saved": True,
        "restart_required": False,
        "channel_count": len(channel_keys) + 1,
    }


class McChannelEntry(BaseModel):
    name: str
    key_hex: str = ""


class McChannelsUpdate(BaseModel):
    channels: list[McChannelEntry]


def _meshcore_key_hex_for_response(key_hex: object) -> str:
    """Show canonical keys or the original invalid input for explicit repair."""
    secret = meshcore_channel_secret(key_hex)
    if secret is not None:
        return secret.hex()
    # Never let a null/blank malformed YAML value turn into the valid empty key.
    text = str(key_hex).strip() if key_hex is not None else ""
    return text or "invalid"


def _normalize_meshcore_key_hex(key_hex: str, *, channel_name: str) -> str:
    secret = meshcore_channel_secret(key_hex)
    if secret is None or companion_secret(channel_name, key_hex) is None:
        raise HTTPException(400, f"Invalid MeshCore key for channel '{channel_name}'")
    return secret.hex()


def _normalize_meshcore_channel_entry(name: str, key_hex: str) -> tuple[str, str] | None:
    """Return (name, normalized_hex) or None if the row has no name."""
    name = (name or "").strip()
    if not name:
        return None
    return name, _normalize_meshcore_key_hex(key_hex, channel_name=name)


@router.put("/meshcore/channels")
async def update_meshcore_channels(
    req: McChannelsUpdate,
    _claims: SessionClaims = Depends(require_admin),
):
    """Update MeshCore channel keys (stored as hex). No restart required."""
    if _config is None:
        raise HTTPException(503, "Config not loaded")

    channel_keys: dict[str, str] = {}
    for ch in req.channels:
        normalized = _normalize_meshcore_channel_entry(ch.name, ch.key_hex)
        if normalized is None:
            continue
        name, key_hex = normalized
        channel_keys[name] = key_hex

    mc_tx = getattr(_tx_service, '_meshcore_tx', None)
    from src.radio.pimesh_runtime import provisioned

    if provisioned(_config) and (mc_tx is None or not mc_tx.connected):
        raise HTTPException(503, 'Select MeshCore and connect the radio before saving channels')
    if mc_tx and mc_tx.connected:
        try:
            await mc_tx.sync_channels(channel_keys, verify=True)
        except (RuntimeError, ValueError, TimeoutError) as exc:
            raise HTTPException(502, 'Channel save could not be verified; reload before retrying') from exc
    _config.meshcore.channel_keys = channel_keys
    try:
        save_section_to_yaml("meshcore", {"channel_keys": channel_keys})
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    logger.info(
        "MeshCore channels updated: %d channel(s) — %s",
        len(channel_keys),
        ", ".join(channel_keys) or "none",
    )

    if _crypto and hasattr(_crypto, "clear_channel_keys"):
        _crypto.clear_channel_keys()
        for name, key_b64 in _config.meshtastic.channel_keys.items():
            _crypto.add_channel_key(name, key_b64)
        for name, key_hex in channel_keys.items():
            _crypto.add_meshcore_channel_key(name, key_hex)

    _refresh_channel_hash_map()

    return {
        "saved": True,
        "restart_required": False,
        "channel_count": len(channel_keys),
    }


@router.post("/restart")
async def restart_service(
    _claims: SessionClaims = Depends(require_admin),
):
    """Trigger a service restart via systemctl."""
    try:
        subprocess.Popen(  # nosec B603 B607
            ["sudo", "systemctl", "restart", "meshpoint"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"status": "restarting"}
    except Exception as exc:
        raise HTTPException(500, f"Restart failed: {exc}")


def _build_channel_list(mt_config) -> list[dict]:
    """Build the channel list from config + crypto state."""
    ch0_name = mt_config.primary_channel_name
    if not ch0_name and _config and _config.radio:
        from src.transmit.tx_service import PRESET_DISPLAY_NAMES
        sf = _config.radio.spreading_factor
        bw = int(_config.radio.bandwidth_khz)
        ch0_name = PRESET_DISPLAY_NAMES.get((sf, bw), "LongFast")

    ch0_name = ch0_name or "LongFast"

    channels = [
        {
            "index": 0,
            "name": ch0_name,
            "hash_name": ch0_name,
            "psk_b64": mt_config.default_key_b64,
            "hash": _compute_hash_safe(ch0_name, mt_config.default_key_b64),
            "enabled": True,
        }
    ]

    for i, (name, key_b64) in enumerate(mt_config.channel_keys.items(), start=1):
        channels.append({
            "index": i,
            "name": name,
            "psk_b64": key_b64,
            "hash": _compute_hash_safe(name, key_b64),
            "key_unavailable": _crypto is not None and _crypto.get_channel_key(name) is None,
            "enabled": True,
        })

    return channels


def _compute_hash_safe(name: str, key_b64: str) -> str:
    """Compute channel hash, returning hex string or '--' on error."""
    if _crypto and hasattr(_crypto, "compute_channel_hash"):
        try:
            expanded = _crypto._expand_key(CryptoService.decode_channel_psk(key_b64))
            h = _crypto.compute_channel_hash(name, expanded)
            return f"0x{h:02X}"
        except Exception:
            pass
    return "--"
