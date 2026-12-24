"""MQTT settings for the Configuration panel.

Maps dashboard field names to the ``mqtt:`` and ``mqtt_secondary:`` blocks and
:class:`~src.config.MqttConfig`. Covers the full surface documented in
``docs/MQTT-AND-MESHRADAR.md``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import asdict, replace
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from src.api.audit import AuditLogWriter
from src.api.audit.dependencies import get_audit_writer
from src.api.auth.dependencies import require_admin
from src.api.auth.jwt_session import SessionClaims
from src.config import (
    AppConfig,
    MqttConfig,
    mqtt_ha_conflict,
    save_section_to_yaml,
    valid_secondary_mqtt,
)
from src.relay.mqtt_formatter import _build_topic_prefix
from src.relay.mqtt_publisher import MqttPublisher, _resolve_gateway_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/config", tags=["config"])

_config: AppConfig | None = None
Slot = Literal["mqtt", "mqtt_secondary"]
_publishers: dict[Slot, MqttPublisher | None] = {}
_pending_restart: set[Slot] = set()

_GATEWAY_RE = re.compile(r"^!?[0-9a-fA-F]{8}$")


def init_routes(
    config: AppConfig,
    mqtt_publisher: MqttPublisher | None = None,
    mqtt_secondary_publisher: MqttPublisher | None = None,
) -> None:
    global _config
    _config = config
    _publishers.update(mqtt=mqtt_publisher, mqtt_secondary=mqtt_secondary_publisher)
    _pending_restart.clear()


def reset_routes() -> None:
    global _config
    _config = None
    _publishers.clear()
    _pending_restart.clear()


def build_mqtt_runtime_status(
    mqtt: MqttConfig,
    publisher: MqttPublisher | None,
) -> dict:
    """Live broker health for the Configuration MQTT card."""
    base = {
        "config_enabled": mqtt.enabled,
        "restart_required": False,
        "publisher_active": publisher is not None,
        "connected": False,
        "publish_count": 0,
        "disconnect_count": 0,
        "last_connect_rc": None,
        "last_disconnect_rc": None,
        "last_publish_at": None,
        "last_map_report_at": None,
        "connected_since": None,
        "topic_prefix": None,
        "gateway_id": _resolve_gateway_id(mqtt.gateway_id, "meshpoint"),
        "broker_host": mqtt.broker,
        "broker_port": mqtt.port,
    }
    if publisher is None:
        return base
    runtime = publisher.get_runtime_status()
    base.update(runtime)
    base["publisher_active"] = True
    return base


def build_mqtt_status(mqtt: MqttConfig, device_name: str) -> dict:
    """Shape consumed by ``frontend/js/configuration/mqtt_card.js``."""
    gateway = _resolve_gateway_id(mqtt.gateway_id, device_name or "meshpoint")
    meshtastic_channel = next(
        (name for name in mqtt.publish_channels if name.lower() != "meshcore"),
        None,
    )
    meshcore_allowed = any(
        name.lower() == "meshcore" for name in mqtt.publish_channels
    )
    return {
        "enabled": mqtt.enabled,
        "broker_host": mqtt.broker,
        "broker_port": mqtt.port,
        "username": mqtt.username,
        "password_set": bool(mqtt.password),
        "topic_root": mqtt.topic_root,
        "region_segment": mqtt.region,
        "gateway_id": gateway,
        "gateway_override": mqtt.gateway_id or "",
        "publish_channels": list(mqtt.publish_channels),
        "publish_packets": mqtt.publish_packets,
        "publish_json": mqtt.publish_json,
        "location_precision": mqtt.location_precision,
        "homeassistant_discovery": mqtt.homeassistant_discovery,
        "map_reporting_enabled": mqtt.map_reporting_enabled,
        "map_report_interval_seconds": mqtt.map_report_interval_seconds,
        "map_report_position_precision": mqtt.map_report_position_precision,
        "tls_enabled": mqtt.tls_enabled,
        "tls_ca_cert": mqtt.tls_ca_cert or "",
        "topic_preview_meshtastic": (
            _topic_example(mqtt.topic_root, mqtt.region, "e", meshtastic_channel, gateway)
            if mqtt.publish_packets and meshtastic_channel else ""
        ),
        "topic_preview_meshcore": (
            _topic_example(mqtt.topic_root, mqtt.region, "c", "MeshCore", gateway)
            if mqtt.publish_packets and meshcore_allowed else ""
        ),
        "topic_preview_json": (
            _topic_example(mqtt.topic_root, mqtt.region, "json", meshtastic_channel, gateway)
            if mqtt.publish_packets and meshtastic_channel else ""
        ),
    }


def _topic_example(
    topic_root: str, region: str, segment: str, channel: str, gateway: str
) -> str:
    prefix = _build_topic_prefix(topic_root, region)
    return f"{prefix}/2/{segment}/{channel}/{gateway}"


class MqttUpdate(BaseModel):
    enabled: bool = False
    broker_host: str = ""
    broker_port: int = Field(1883, ge=1, le=65535)
    username: str = ""
    password: str | None = None
    password_unchanged: bool = True
    topic_root: str = "msh"
    region_segment: str = "US"
    gateway_id: str = ""
    publish_channels: list[str] = Field(default_factory=list)
    publish_packets: bool = False
    publish_json: bool = False
    location_precision: Literal["exact", "approximate", "none"] = "exact"
    homeassistant_discovery: bool = False
    map_reporting_enabled: bool = False
    map_report_interval_seconds: int = Field(3600, ge=3600, le=604800)
    map_report_position_precision: int = Field(14, ge=12, le=15)
    tls_enabled: bool = False
    tls_ca_cert: str = ""

    @field_validator("publish_channels")
    @classmethod
    def _normalize_channels(cls, channels: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for raw in channels:
            name = raw.strip()
            if not name:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(name)
        return out


def _runtime(slot: Slot) -> dict:
    if _config is None:
        raise HTTPException(503, "Config not loaded")
    mqtt = getattr(_config, slot)
    publisher = _publishers.get(slot)
    payload = build_mqtt_runtime_status(mqtt, publisher)
    if publisher is None:
        payload["gateway_id"] = _resolve_gateway_id(
            mqtt.gateway_id, _config.device.device_name or "meshpoint"
        )
    if slot in _pending_restart:
        payload.update(restart_required=True, publisher_active=False, connected=False)
    return payload


@router.get("/mqtt/runtime")
async def get_mqtt_runtime():
    return _runtime("mqtt")


@router.get("/mqtt/secondary/runtime")
async def get_secondary_mqtt_runtime():
    return _runtime("mqtt_secondary")


@router.put("/mqtt")
async def update_mqtt(
    req: MqttUpdate,
    _claims: SessionClaims = Depends(require_admin),
    audit: AuditLogWriter = Depends(get_audit_writer),
):
    return await _save_mqtt("mqtt", req, _claims, audit)


@router.put("/mqtt/secondary")
async def update_secondary_mqtt(
    req: MqttUpdate,
    _claims: SessionClaims = Depends(require_admin),
    audit: AuditLogWriter = Depends(get_audit_writer),
):
    return await _save_mqtt("mqtt_secondary", req, _claims, audit)


def _proposed_settings(slot: Slot, current: MqttConfig, req: MqttUpdate) -> MqttConfig:
    # An omitted value retains this slot's setting. In particular, never apply
    # the primary broker defaults to an incomplete secondary request.
    fields = req.model_dump(exclude_unset=True, exclude={"password", "password_unchanged"})
    for name, key in (("broker_host", "broker"), ("broker_port", "port"), ("region_segment", "region")):
        if name in fields:
            fields[key] = fields.pop(name)
    for name in ("broker", "username", "region", "tls_ca_cert", "gateway_id"):
        if name in fields:
            fields[name] = fields[name].strip()
    if "topic_root" in fields:
        fields["topic_root"] = fields["topic_root"].strip().strip("/") or "msh"
    if fields.get("gateway_id") == "":
        fields["gateway_id"] = None
    mqtt = replace(current, **fields)
    if mqtt.gateway_id and not _GATEWAY_RE.fullmatch(mqtt.gateway_id):
        raise HTTPException(400, "Gateway ID must be 8 hex digits, optionally prefixed with !")
    if slot == "mqtt_secondary" and mqtt.map_reporting_enabled:
        raise HTTPException(422, "Map reporting is available only on the primary broker")
    if mqtt.map_reporting_enabled and not mqtt.enabled:
        raise HTTPException(422, "map_reporting_enabled requires mqtt.enabled=true")
    if (mqtt.enabled and not mqtt.broker) or re.search(r"[\s/@?#\x00]", mqtt.broker):
        raise HTTPException(422, "Enter a broker hostname or IP address")
    if mqtt.enabled:
        if not (mqtt.publish_packets or mqtt.homeassistant_discovery or mqtt.map_reporting_enabled):
            raise HTTPException(422, "Choose at least one publishing option")
        if (mqtt.publish_packets or mqtt.homeassistant_discovery) and not mqtt.publish_channels:
            raise HTTPException(422, "Choose at least one publish channel")

    changed_endpoint = (
        mqtt.broker != current.broker or mqtt.port != current.port
        or mqtt.tls_enabled != current.tls_enabled
    )
    if not req.password_unchanged and req.password is not None:
        mqtt.password = req.password
    elif changed_endpoint and current.password:
        raise HTTPException(422, "Enter or explicitly clear the password for the new broker")
    if slot == "mqtt_secondary" and not valid_secondary_mqtt(mqtt):
        raise HTTPException(422, "Invalid secondary broker or publishing settings")
    return mqtt


async def _save_mqtt(
    slot: Slot, req: MqttUpdate, claims: SessionClaims, audit: AuditLogWriter,
) -> dict:
    if _config is None:
        raise HTTPException(503, "Config not loaded")

    current = getattr(_config, slot)
    mqtt = _proposed_settings(slot, current, req)
    other = _config.mqtt_secondary if slot == "mqtt" else _config.mqtt
    if mqtt_ha_conflict(mqtt, other):
        raise HTTPException(422, "Use only one Home Assistant publisher per broker and port")

    with audit.timed_action(
        user=claims.subject,
        action="config.mqtt_update",
        params={
            "slot": slot,
            "enabled": mqtt.enabled,
            "broker": mqtt.broker,
            "port": mqtt.port,
            "topic_root": mqtt.topic_root,
            "region": mqtt.region,
            "channel_count": len(mqtt.publish_channels),
        },
    ):
        values = asdict(mqtt)
        try:
            if slot == "mqtt_secondary":
                # Fully replace a possibly malformed, previously rejected slot.
                save_section_to_yaml(slot, values, replace_section=True)
            else:
                if req.password_unchanged or req.password is None:
                    values.pop("password")
                save_section_to_yaml(slot, values)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

        # A running client owns its original destination AND authorization
        # policy. Never let a new policy be used with the old socket or topics.
        publisher = _publishers.get(slot)
        stop = publisher is not None and slot not in _pending_restart and mqtt != current
        if stop:
            publisher.pause_until_restart()
        if mqtt != current:
            _pending_restart.add(slot)
            setattr(_config, slot, mqtt)
        if stop:
            try:
                await asyncio.to_thread(publisher.disconnect)
            except Exception:
                logger.exception("Failed to disconnect paused %s publisher", slot)

    return {
        "saved": True,
        "restart_required": slot in _pending_restart,
        slot: build_mqtt_status(mqtt, _config.device.device_name or "meshpoint"),
    }
