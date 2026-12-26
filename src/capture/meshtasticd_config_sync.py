"""Push Meshpoint radio settings into a local meshtasticd instance."""

from __future__ import annotations

import logging
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.platform_guards import is_node_platform

logger = logging.getLogger(__name__)

# Outside the restorable data tree. Only the fresh WisMesh installer creates it.
_WISMESH_PENDING = Path("config/.wismesh-meshtastic-pending")

# Meshpoint region keys -> meshtastic protobuf RegionCode names
_MESHPOINT_TO_MT_REGION: dict[str, str] = {
    "US": "US",
    "EU_868": "EU_868",
    "ANZ": "ANZ",
    "IN": "IN",
    "KR": "KR",
    "SG_923": "SG_923",
}


@dataclass(frozen=True)
class MeshtasticdSyncSettings:
    """Radio identity Meshpoint expects meshtasticd to use."""

    region: str
    primary_channel_name: str
    modem_preset: str = "LONG_FAST"
    initialize_once: bool = False
    long_name: str = ""
    short_name: str = ""
    latitude: float | None = None
    longitude: float | None = None
    wismesh_bootstrap: bool = False


def _wismesh_setup_pending() -> bool:
    try:
        return (
            not _WISMESH_PENDING.parent.is_symlink()
            and stat.S_ISREG(_WISMESH_PENDING.lstat().st_mode)
        )
    except OSError:
        return False


def _claim_wismesh_bootstrap(node: Any) -> bool:
    """Only a fresh installer can authorize seeding a blank local daemon."""
    from meshtastic.protobuf import config_pb2

    # A partial protobuf can report UNSET until the radio config has arrived.
    if not _wismesh_setup_pending() or not node.localConfig.HasField("lora") or not node.channels:
        return False
    # The worker reuses its original settings on reconnect. Claim the marker
    # before writing, even if the radio has already been configured manually.
    try:
        _WISMESH_PENDING.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        logger.warning("Could not consume WisMesh setup marker, leaving radio unchanged")
        return False
    return node.localConfig.lora.region == config_pb2.Config.LoRaConfig.UNSET


def sync_meshtasticd_config(iface: Any, settings: MeshtasticdSyncSettings) -> None:
    """Align meshtasticd LoRa region + primary channel name with Meshpoint config."""
    marker = Path('data/pimesh-meshtastic-initialized')
    if settings.initialize_once and marker.exists():
        return
    node = getattr(iface, "localNode", None)
    if node is None:
        logger.warning("meshtasticd config sync skipped: no localNode on interface")
        return
    if settings.wismesh_bootstrap and not _claim_wismesh_bootstrap(node):
        return

    _sync_lora_region(node, settings.region)
    _sync_modem_preset(node, settings.modem_preset)
    _sync_primary_channel_name(node, settings.primary_channel_name)
    if settings.initialize_once:
        if settings.long_name:
            node.setOwner(long_name=settings.long_name, short_name=settings.short_name)
        node.localConfig.lora.tx_power = 22
        node.localConfig.lora.tx_enabled = True
        node.writeConfig('lora')
        if settings.latitude is not None and settings.longitude is not None:
            iface.sendPosition(latitude=settings.latitude, longitude=settings.longitude)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('1\n', encoding='utf-8')


def _sync_lora_region(node: Any, meshpoint_region: str) -> None:
    mt_region_name = _MESHPOINT_TO_MT_REGION.get(meshpoint_region.upper())
    if mt_region_name is None:
        logger.warning(
            "meshtasticd config sync: unknown Meshpoint region %r, skipping",
            meshpoint_region,
        )
        return

    try:
        from meshtastic.protobuf import config_pb2

        target = config_pb2.Config.LoRaConfig.RegionCode.Value(mt_region_name)
    except (ImportError, ValueError) as exc:
        logger.warning("meshtasticd config sync: region map failed: %s", exc)
        return

    current = node.localConfig.lora.region
    if current == target:
        logger.debug("meshtasticd lora.region already %s", mt_region_name)
        return

    previous_name = config_pb2.Config.LoRaConfig.RegionCode.Name(current)
    node.localConfig.lora.region = target
    node.writeConfig("lora")
    logger.info(
        "meshtasticd lora.region updated %s -> %s",
        previous_name,
        mt_region_name,
    )


def _sync_modem_preset(node: Any, preset_name: str) -> None:
    try:
        from meshtastic.protobuf import config_pb2

        target = config_pb2.Config.LoRaConfig.ModemPreset.Value(
            preset_name.upper()
        )
    except (ImportError, ValueError) as exc:
        logger.debug("meshtasticd modem preset sync skipped: %s", exc)
        return

    current = node.localConfig.lora.modem_preset
    if current == target:
        return

    node.localConfig.lora.modem_preset = target
    node.writeConfig("lora")
    logger.info(
        "meshtasticd modem preset updated to %s",
        preset_name.upper(),
    )


def _sync_primary_channel_name(node: Any, channel_name: str) -> None:
    name = (channel_name or "").strip()
    if not name:
        return

    channels = getattr(node, "channels", None)
    if not channels:
        logger.debug("meshtasticd channel sync: channels not loaded yet")
        return

    primary = node.getChannelByChannelIndex(0)
    if primary is None or not getattr(primary, "settings", None):
        logger.debug("meshtasticd channel sync: primary channel missing")
        return

    if primary.settings.name == name:
        return

    primary.settings.name = name
    node.writeChannel(0)
    logger.info("meshtasticd primary channel name set to %r", name)


def read_local_node_id_hex(iface: Any) -> str | None:
    """Return the 8-char lowercase hex node id from a meshtastic-python interface."""
    local_node = getattr(iface, "localNode", None)
    if local_node is None:
        return None
    node_num = getattr(local_node, "nodeNum", None)
    if node_num is None:
        user = getattr(local_node, "user", None)
        node_num = getattr(user, "id", None) if user is not None else None
    if node_num is None:
        return None
    try:
        return f"{int(node_num):08x}"
    except (TypeError, ValueError):
        return None


def build_sync_settings_from_config(config: Any) -> MeshtasticdSyncSettings | None:
    """Existing WisMesh nodes retain their daemon's own radio settings."""
    pimesh = getattr(config.device, "radio_hat", "").startswith("pimesh-")
    wismesh = is_node_platform(config) and not pimesh
    if wismesh:
        daemon = config.capture.meshtasticd
        if (
            daemon.host not in ("127.0.0.1", "::1", "localhost")
            or daemon.port != 4403
            or not _wismesh_setup_pending()
        ):
            return None
    meshtastic = getattr(config, "meshtastic", None)
    radio = getattr(config, "radio", None)
    channel_name = "LongFast"
    region = "US"
    if meshtastic is not None:
        channel_name = getattr(meshtastic, "primary_channel_name", channel_name)
    if radio is not None:
        region = getattr(radio, "region", region)
    return MeshtasticdSyncSettings(
        region=region,
        primary_channel_name=channel_name,
        initialize_once=pimesh,
        wismesh_bootstrap=wismesh,
        long_name=config.transmit.long_name,
        short_name=config.transmit.short_name,
        latitude=config.device.latitude,
        longitude=config.device.longitude,
    )
