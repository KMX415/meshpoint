from __future__ import annotations

import dataclasses
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from src.provisioned_identity import provisioned_device_id
from src.version import __version__
from src.radio.additional_regions import ADDITIONAL_REGIONS, validate_frequency

logger = logging.getLogger(__name__)


# Band-start frequencies (MHz) for the Meshtastic slot formula
# freq = freqStart + BW/2000 + (slot-1) * BW/1000
# Values match _REGION_BAND_LIMITS_HZ in hal/concentrator_config.py.
_REGION_FREQ_START: dict[str, float] = {
    "US":     902.0,
    "EU_868": 863.0,
    "ANZ":    915.0,
    "IN":     865.0,
    "KR":     920.0,
    "SG_923": 917.0,
}

# Regional default frequencies used when neither frequency_mhz nor slot
# is set. Values match REGION_DEFAULTS in radio/presets.py.
_REGION_DEFAULT_FREQ: dict[str, float] = {
    "US":     906.875,
    "EU_868": 869.525,
    "ANZ":    916.0,
    "IN":     865.4625,
    "KR":     921.9,
    "SG_923": 923.0,
}


_REGION_FREQ_START.update({r: v[0] for r, v in ADDITIONAL_REGIONS.items()})
_REGION_DEFAULT_FREQ.update({r: v[2] for r, v in ADDITIONAL_REGIONS.items()})

@dataclass
class RadioConfig:
    region: str = "US"
    frequency_mhz: Optional[float] = None  # resolved at load time; wins over slot
    slot: Optional[int] = None             # Meshtastic 1-indexed slot; used when frequency_mhz absent
    spreading_factor: int = 11
    bandwidth_khz: float = 250.0
    coding_rate: str = "4/5"
    sync_word: int = 0x2B
    preamble_length: int = 16
    tx_power_dbm: int = 22
    # Periodic SX1302 spectral scan to measure ambient noise floor
    # directly. Each scan briefly pauses RX on the primary channel
    # (~50 ms). Default 60 s gives ~0.08% downtime; raise for less.
    # Set to 0 to disable (falls back to packet-derived noise floor).
    spectral_scan_interval_seconds: float = 60.0
    # SPI device for the SX1261 companion radio used by spectral
    # scan. Empty string disables the SX1261 init step entirely
    # (default; spectral scan stays unavailable, packet-derived
    # noise floor remains in use).
    #
    # On RAK2287 / RAK5146 / SenseCap M1 the SX1261 sits behind the
    # SX1302 SPI router, not on a Pi-visible bus. Setting
    # ``/dev/spidev0.1`` there usually fails ``lgw_sx1261_setconf``
    # and can block ``lgw_start``. Leave empty on fleet hardware;
    # only set on carriers that expose SX1261 on a dedicated CE line
    # (Semtech reference kit, custom boards). See CONFIGURATION.md.
    sx1261_spi_path: str = ""


@dataclass
class MeshtasticConfig:
    default_key_b64: str = "AQ=="
    primary_channel_name: str = "LongFast"
    channel_keys: dict[str, str] = field(default_factory=dict)


@dataclass
class MeshcoreConfig:
    tx_enabled: bool = True
    default_key_b64: str = ""
    channel_keys: dict[str, str] = field(default_factory=dict)
    # Desired companion advert name. When set, the dashboard rename
    # path writes here, and the USB capture source re-applies it on
    # every connect via MeshCoreTxClient.set_companion_name. Leaving
    # this empty means "trust whatever name is on the companion's
    # flash" -- the v0.7.4 behavior.
    companion_name: Optional[str] = None


@dataclass
class MeshcoreUsbConfig:
    """MeshCore USB monitoring with optional startup and late device discovery."""

    serial_port: Optional[str] = None
    baud_rate: int = 115200
    auto_detect: bool = True
    connection_type: str = "serial"
    tcp_host: str = "127.0.0.1"
    tcp_port: int = 5000
    companion_boot_time: float = 2.0
    serial_compatibility: str = "automatic"


@dataclass
class SerialDeviceConfig:
    """One Meshtastic USB serial radio.

    Optional list under ``capture.serial``. Single-stick setups can keep
    using the legacy ``capture.serial_port`` / ``serial_baud`` scalars.
    """

    serial_port: Optional[str] = None
    serial_baud: int = 115200
    label: str = ""


_SERIAL_DEVICE_FIELDS: frozenset[str] = frozenset(
    {"serial_port", "serial_baud", "label"}
)


def _coerce_serial_devices(value) -> list[SerialDeviceConfig]:
    """Parse opt-in multi-device ``capture.serial`` list (list of dicts only)."""

    def _from_dict(d: dict) -> SerialDeviceConfig:
        return SerialDeviceConfig(
            **{k: v for k, v in d.items() if k in _SERIAL_DEVICE_FIELDS}
        )

    if isinstance(value, list):
        return [_from_dict(d) for d in value if isinstance(d, dict)]
    return []


@dataclass
class MeshtasticdConfig:
    """Local meshtasticd TCP bridge (WisMesh Node / PORTDUINO platforms)."""

    host: str = "127.0.0.1"
    port: int = 4403
    mac_address_source: str = "eth0"
    preset: str = "lora-RAK6421-13302-slot1.yaml"


@dataclass
class CaptureConfig:
    sources: list[str] = field(default_factory=lambda: ["mock"])
    serial_port: Optional[str] = None
    serial_baud: int = 115200
    serial: list[SerialDeviceConfig] = field(default_factory=list)
    concentrator_spi_device: str = "/dev/spidev0.0"
    meshcore_usb: MeshcoreUsbConfig = field(default_factory=MeshcoreUsbConfig)
    meshtasticd: MeshtasticdConfig = field(default_factory=MeshtasticdConfig)


@dataclass
class StorageConfig:
    database_path: str = "data/concentrator.db"
    max_packets_retained: int = 100_000
    max_telemetry_retained: int = 100_000
    cleanup_interval_seconds: int = 3600


@dataclass
class MetricsConfig:
    """Prometheus-compatible /metrics scrape endpoint (PR 09)."""

    enabled: bool = False
    require_auth: bool = True


@dataclass
class DashboardConfig:
    # Device-side opt-in; deliberately not writable through dashboard APIs.
    web_terminal_enabled: bool = False
    host: str = "0.0.0.0"  # nosec B104 -- intentional for local device dashboard
    port: int = 8080
    static_dir: str = "frontend"
    theme: str = "dark"
    # Unset until an admin explicitly chooses shared units on this device.
    display_units: dict[str, str] | None = None
    map_tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"


@dataclass
class UpstreamConfig:
    enabled: bool = False
    url: str = "wss://api.meshradar.io"
    reconnect_interval_seconds: int = 10
    buffer_max_size: int = 5000
    auth_token: Optional[str] = None


@dataclass
class DeviceConfig:
    radio_hat: str = ""
    radio_protocol: str = ""
    device_id: Optional[str] = None
    device_name: str = "Meshpoint"
    # gateway = SX1302/SX1303 concentrator; node = WisMesh HAT + meshtasticd
    platform: str = "gateway"
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    altitude: Optional[float] = None
    hardware_description: str = "RAK2287 + Raspberry Pi 4"
    firmware_version: str = __version__


@dataclass
class RelayConfig:
    enabled: bool = False
    serial_port: Optional[str] = None
    serial_baud: int = 115200
    max_relay_per_minute: int = 20
    burst_size: int = 5
    min_relay_rssi: float = -110.0
    max_relay_rssi: float = -50.0


@dataclass
class TelemetryConfig:
    """Periodic device_metrics telemetry broadcast settings."""

    interval_minutes: int = 30
    startup_delay_seconds: int = 120


@dataclass
class PositionConfig:
    """Periodic POSITION broadcast settings."""

    interval_minutes: int = 15
    startup_delay_seconds: int = 180
    # Coordinates sent on the public LoRa mesh (Meshtastic POSITION packets).
    # ``static`` uses ``device.{latitude,longitude,altitude}`` (wizard pin).
    # ``live`` reads the active ``LocationSource`` (gpsd/uart) when a fix exists.
    coordinate_source: str = "static"
    # Privacy for both coordinate sources: exact, approximate
    # (two-decimal grid rounding), or none (skip position on mesh).
    location_precision: str = "approximate"


@dataclass
class MqttConfig:
    enabled: bool = False
    broker: str = "mqtt.meshtastic.org"
    port: int = 1883
    username: str = "meshdev"
    password: str = field(default="large4cats", repr=False)
    topic_root: str = "msh"
    region: str = "US"
    tls_enabled: bool = False
    tls_ca_cert: str = ""
    # Optional ``!xxxxxxxx`` override; blank uses MD5 hash of device name.
    gateway_id: Optional[str] = None
    publish_channels: list[str] = field(default_factory=lambda: ["LongFast", "MeshCore"])
    publish_json: bool = False
    location_precision: str = "exact"
    homeassistant_discovery: bool = False
    # Publish this Meshpoint's own identity to the official Meshtastic map.
    # Map reports are public, unencrypted, MQTT-only packets.
    map_reporting_enabled: bool = False
    map_report_interval_seconds: int = 3600
    map_report_position_precision: int = 14
    # The ordinary packet stream and its JSON mirror are independent of HA.
    publish_packets: bool = True


def secondary_mqtt_defaults() -> MqttConfig:
    """An unused second slot must not inherit credentials or publish policy."""
    return MqttConfig(
        broker="", username="", password="", publish_channels=[],
        location_precision="none", publish_packets=False,
    )


def valid_secondary_mqtt(mqtt: MqttConfig) -> bool:
    """Check the opt-in slot strictly, including hand-written YAML values."""
    if not all(type(flag) is bool for flag in (
        mqtt.enabled, mqtt.tls_enabled, mqtt.publish_packets, mqtt.publish_json,
        mqtt.homeassistant_discovery, mqtt.map_reporting_enabled,
    )):
        return False
    if mqtt.map_reporting_enabled or mqtt.location_precision not in ("none", "approximate", "exact"):
        return False
    if not all(isinstance(value, str) and "\0" not in value for value in (
        mqtt.broker, mqtt.username, mqtt.password, mqtt.topic_root, mqtt.region, mqtt.tls_ca_cert,
    )):
        return False
    if re.search(r"[\s/@?#]", mqtt.broker) or not mqtt.topic_root.strip().strip("/"):
        return False
    if mqtt.gateway_id is not None and (
        not isinstance(mqtt.gateway_id, str)
        or (mqtt.gateway_id and not re.fullmatch(r"!?[0-9a-fA-F]{8}", mqtt.gateway_id))
    ):
        return False
    if not isinstance(mqtt.publish_channels, list) or not all(
        isinstance(name, str) and name.strip() for name in mqtt.publish_channels
    ):
        return False
    if any(re.search(r"[+#\x00-\x1f]", value) for value in (
        mqtt.topic_root, mqtt.region, *mqtt.publish_channels,
    )):
        return False
    if not (
        type(mqtt.port) is int and 1 <= mqtt.port <= 65535
        and type(mqtt.map_report_interval_seconds) is int
        and 3600 <= mqtt.map_report_interval_seconds <= 604800
        and type(mqtt.map_report_position_precision) is int
        and 12 <= mqtt.map_report_position_precision <= 15
    ):
        return False
    return not mqtt.enabled or bool(
        mqtt.broker and mqtt.publish_channels and (mqtt.publish_packets or mqtt.homeassistant_discovery)
    )


def mqtt_ha_conflict(first: MqttConfig, second: MqttConfig) -> bool:
    """HA uses shared retained topics even when packet topic roots differ."""
    for slot in (first, second):
        if slot.enabled is not True or slot.homeassistant_discovery is not True:
            return False
        if not isinstance(slot.broker, str):
            return False
    first_host = first.broker.strip().rstrip(".").casefold()
    second_host = second.broker.strip().rstrip(".").casefold()
    return first.port == second.port and first_host == second_host


@dataclass
class NodeInfoConfig:
    """Periodic NodeInfo broadcast settings.

    Identity (long_name, short_name, hw_model) is broadcast on the
    primary channel so receiving Meshtastic clients build a stable
    contact entry.

    Set ``interval_minutes`` to ``0`` to disable periodic broadcasts
    while keeping TX enabled (DMs and replies still work). Otherwise
    valid range is 5..1440 (5 min to 24 hr).
    """

    interval_minutes: int = 180
    startup_delay_seconds: int = 60
    # Leave field 9 absent on existing installs. Explicit False clears a prior
    # unmonitored indication in the next native Meshtastic NodeInfo.
    unmonitored: bool | None = None


@dataclass
class TransmitConfig:
    """Native LoRa transmission settings.

    When enabled, the Meshpoint can send Meshtastic messages through
    the onboard SX1261 radio and MeshCore messages through the USB
    companion. Disabled by default: opt-in via local.yaml.
    """

    enabled: bool = False
    node_id: Optional[int] = None
    tx_power_dbm: int = 14
    # None = auto-derive from radio.region (10% US/ANZ/KR/SG_923,
    # 1% EU_868/IN). Set explicitly in local.yaml to override.
    max_duty_cycle_percent: Optional[float] = None
    long_name: str = "Meshpoint"
    short_name: str = "MPNT"
    hop_limit: int = 3
    nodeinfo: NodeInfoConfig = field(default_factory=NodeInfoConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    position: PositionConfig = field(default_factory=PositionConfig)


@dataclass
class LocationConfig:
    """Where the Meshpoint's reported lat/lon/alt comes from.

    ``source`` values:
        - ``"static"``   : use ``device.latitude/longitude/altitude`` from
                           ``local.yaml``. Backward-compatible default.
        - ``"gpsd"``     : connect to a local or remote ``gpsd`` daemon for
                           live fixes (skyplot, optional mesh POSITION).
                           Does not change ``device.{lat,lon,alt}`` (Meshradar
                           pin). Auto-installed by ``scripts/install.sh``.
        - ``"uart"``     : reserved for direct on-board UART NMEA reading
                           (RAK Pi HAT GPS). Plumbing exists in
                           ``src.hal.gps_reader`` but is not wired into
                           the runtime yet; treated as ``static`` until
                           the source is implemented.

    ``gpsd_host`` / ``gpsd_port`` default to gpsd's well-known
    localhost socket. Override only when running gpsd on a peer
    device on the LAN.

    ``update_interval_seconds`` is the period the coordinator wakes up
    to poll the active source. Static is effectively idle. gpsd reads
    the latest TPV report each cycle (the daemon batches device data
    on its side, so this is cheap).

    ``min_fix_quality`` filters noisy fixes: ``0`` accepts anything
    gpsd publishes (including no-fix), ``1`` requires a 2D fix, ``2``
    requires a 3D fix. Default is ``1`` so the dashboard never moves
    based on a no-fix TPV.
    """

    source: str = "static"
    gpsd_host: str = "127.0.0.1"
    gpsd_port: int = 2947
    update_interval_seconds: int = 5
    min_fix_quality: int = 1


@dataclass
class WebAuthConfig:
    """Local dashboard authentication settings.

    First-run state is ``admin_password_hash == ""``: the dashboard
    forces the user through the ``/setup`` flow before any other page
    or API call resolves. Once a hash is written, the dashboard
    requires a valid session cookie (or ``Authorization: Bearer``)
    on every protected endpoint.

    ``jwt_secret`` is auto-generated on first run when empty and
    persisted to ``local.yaml``. Rotating it (via the
    ``meshpoint reset-password`` CLI) invalidates every existing
    session in one move. ``session_version`` is embedded in the JWT
    claim for finer-grained invalidation without rotating the secret.
    """

    admin_password_hash: str = ""
    viewer_password_hash: str = ""
    jwt_secret: str = ""
    # Session lifetime in minutes. v0.7.4 raised the default from 60 to
    # 480 (8 hours) after operators reported being kicked back to /login
    # mid-shift. Configurable from Settings -> Auth -> Session lifetime,
    # range-checked at the route layer (5 min .. 30 days).
    jwt_expiry_minutes: int = 480
    allow_read_only: bool = False
    public_view_enabled: bool = False
    public_view_pages: list[str] = field(default_factory=lambda: ["dashboard"])
    lockout_attempts: int = 5
    lockout_cooldown_minutes: int = 5
    session_version: int = 1


@dataclass
class AppConfig:
    plugin_sources_enabled: bool = False
    plugins: dict = field(default_factory=dict)
    radio: RadioConfig = field(default_factory=RadioConfig)
    additional_receive: dict = field(default_factory=dict)
    meshtastic: MeshtasticConfig = field(default_factory=MeshtasticConfig)
    meshcore: MeshcoreConfig = field(default_factory=MeshcoreConfig)
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    upstream: UpstreamConfig = field(default_factory=UpstreamConfig)
    device: DeviceConfig = field(default_factory=DeviceConfig)
    relay: RelayConfig = field(default_factory=RelayConfig)
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    transmit: TransmitConfig = field(default_factory=TransmitConfig)
    web_auth: WebAuthConfig = field(default_factory=WebAuthConfig)
    location: LocationConfig = field(default_factory=LocationConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    mqtt_secondary: MqttConfig = field(default_factory=secondary_mqtt_defaults)

    def __post_init__(self) -> None:
        # Runtime only. Do not serialize this or feed it into radio ID derivation.
        self._provisioned_id: str | None = None
        self._provisioned_path: Path | None = None

    @property
    def reporting_device_id(self) -> str | None:
        configured = self.device.device_id
        return self._provisioned_id if configured is None else configured


def _resolve_radio_frequency(radio: "RadioConfig", channel_name: str = "LongFast") -> None:
    """Resolve radio.frequency_mhz at startup.

    Priority (first match wins):
    1. frequency_mhz set in YAML  -> use as-is, slot ignored
    2. slot set in YAML           -> compute from slot + bandwidth + region
    3. neither set                -> regional default frequency
    """
    if radio.region in ADDITIONAL_REGIONS:
        from src.radio.channel_frequency import resolve_frequency_mhz
        if radio.frequency_mhz is None:
            radio.frequency_mhz = resolve_frequency_mhz(
                region=radio.region, channel_num=radio.slot or 0,
                bandwidth_khz=radio.bandwidth_khz, channel_name=channel_name,
                modem_preset="LONG_FAST",
            )
        validate_frequency(radio.region, radio.frequency_mhz, radio.bandwidth_khz)
        return
    if radio.frequency_mhz is not None:
        return
    if radio.slot is not None:
        freq_start = _REGION_FREQ_START.get(radio.region)
        if freq_start is not None:
            spacing = radio.bandwidth_khz / 1000
            radio.frequency_mhz = round(
                freq_start + spacing / 2 + (radio.slot - 1) * spacing, 4
            )
            return
    radio.frequency_mhz = _REGION_DEFAULT_FREQ.get(radio.region, 906.875)


def _merge_dataclass(instance, overrides: dict):
    """Apply dict overrides onto a dataclass instance, merging nested dataclasses."""
    if not overrides:
        return
    for key, value in overrides.items():
        if not hasattr(instance, key):
            continue
        if isinstance(instance, DashboardConfig) and key == "display_units":
            if (isinstance(value, dict) and set(value) == {"temperature", "distance"}
                    and value["temperature"] in ("fahrenheit", "celsius")
                    and value["distance"] in ("imperial", "metric")):
                instance.display_units = value.copy()
            elif value is not None:
                logger.warning("Ignoring invalid dashboard.display_units")
            continue
        if isinstance(instance, DashboardConfig) and key == "web_terminal_enabled":
            instance.web_terminal_enabled = value is True
            continue
        if isinstance(instance, MqttConfig) and key == "publish_packets":
            instance.publish_packets = value is True
            continue
        if isinstance(instance, NodeInfoConfig) and key == "unmonitored":
            if type(value) is bool:
                instance.unmonitored = value
            elif value is not None:
                logger.warning("Ignoring invalid transmit.nodeinfo.unmonitored")
            continue
        if isinstance(instance, MeshcoreUsbConfig) and key == "serial_compatibility":
            if value not in ("automatic", "library_default"):
                logger.warning(
                    "Ignoring invalid capture.meshcore_usb.serial_compatibility; keeping %s",
                    instance.serial_compatibility,
                )
                continue
        if isinstance(instance, MeshcoreUsbConfig) and key == "companion_boot_time":
            if not isinstance(value, (int, float)) or not 2 <= value <= 60:
                logger.warning(
                    "Ignoring invalid capture.meshcore_usb.companion_boot_time "
                    "(expected 2-60 seconds); keeping %s seconds", instance.companion_boot_time,
                )
                continue
            value = float(value)
        current = getattr(instance, key)
        if dataclasses.is_dataclass(current) and isinstance(value, dict):
            _merge_dataclass(current, value)
        else:
            setattr(instance, key, value)


def _collect_unknown_keys(instance, overrides: dict, prefix: str = "") -> list[str]:
    """Return dotted paths of override keys with no matching dataclass field.

    Mirrors the descent rules in :func:`_merge_dataclass`: it only recurses
    into a nested dataclass (e.g. ``transmit.nodeinfo``), so user-supplied
    mapping fields such as ``meshtastic.channel_keys`` are treated as opaque
    values rather than scanned for "unknown" keys.
    """
    unknown: list[str] = []
    for key, value in overrides.items():
        if not hasattr(instance, key):
            unknown.append(f"{prefix}{key}")
            continue
        current = getattr(instance, key)
        if dataclasses.is_dataclass(current) and isinstance(value, dict):
            unknown.extend(_collect_unknown_keys(current, value, f"{prefix}{key}."))
    return unknown


def _apply_yaml(cfg: AppConfig, path: Path) -> None:
    """Merge a single YAML file into an existing AppConfig."""
    if not path.exists():
        return

    with open(path, "r") as fh:
        raw = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        logger.warning("Ignoring %s: top-level YAML is not a mapping.", path)
        return

    # Opt-in multi-device list; pop before merge so nested dicts become
    # SerialDeviceConfig instances (legacy serial_port scalars untouched).
    cap_raw = raw.get("capture")
    serial_devices: list[SerialDeviceConfig] | None = None
    if isinstance(cap_raw, dict) and "serial" in cap_raw:
        serial_devices = _coerce_serial_devices(cap_raw.pop("serial"))

    section_map = {
        "radio": cfg.radio,
        "meshtastic": cfg.meshtastic,
        "meshcore": cfg.meshcore,
        "capture": cfg.capture,
        "storage": cfg.storage,
        "dashboard": cfg.dashboard,
        "upstream": cfg.upstream,
        "device": cfg.device,
        "relay": cfg.relay,
        "mqtt": cfg.mqtt,
        "transmit": cfg.transmit,
        "web_auth": cfg.web_auth,
        "location": cfg.location,
        "metrics": cfg.metrics,
    }

    unknown_keys: list[str] = []
    for section_name, section_value in raw.items():
        if section_name == "mqtt_secondary":
            if isinstance(section_value, dict) and section_value.keys() <= {
                f.name for f in dataclasses.fields(MqttConfig)
            }:
                candidate = dataclasses.replace(cfg.mqtt_secondary, **section_value)
                if valid_secondary_mqtt(candidate):
                    # Even a YAML alias must not share a mutable channel list.
                    candidate.publish_channels = list(candidate.publish_channels)
                    cfg.mqtt_secondary = candidate
                    continue
            logger.warning("Invalid mqtt_secondary in %s. Secondary MQTT disabled.", path)
            cfg.mqtt_secondary = secondary_mqtt_defaults()
            continue
        if section_name == "additional_receive":
            from src.radio.additional_receive import AdditionalReceive
            cfg.additional_receive = AdditionalReceive.model_validate(section_value).model_dump()
            continue
        if section_name == "plugin_sources_enabled":
            cfg.plugin_sources_enabled = section_value is True
            continue
        if section_name == "plugins":
            if not isinstance(section_value, dict):
                raise ValueError("plugins must be a mapping")
            for name, values in section_value.items():
                if not isinstance(values, dict):
                    raise ValueError("each plugin configuration must be a mapping")
                cfg.plugins[name] = {**cfg.plugins.get(name, {}), **values}
            continue
        section_instance = section_map.get(section_name)
        if section_instance is None:
            unknown_keys.append(section_name)
            continue
        _merge_dataclass(section_instance, section_value)
        if isinstance(section_value, dict):
            unknown_keys.extend(
                _collect_unknown_keys(section_instance, section_value, f"{section_name}.")
            )

    if serial_devices is not None:
        cfg.capture.serial = serial_devices

    if cfg.device.device_id is None:
        cfg._provisioned_id = provisioned_device_id(path, raw.get("device"))

    if mqtt_ha_conflict(cfg.mqtt, cfg.mqtt_secondary):
        logger.warning("Duplicate Home Assistant broker in %s. Secondary MQTT disabled.", path)
        cfg.mqtt_secondary.enabled = False

    if unknown_keys:
        logger.warning(
            "Ignoring %d unknown config key(s) in %s: %s. "
            "These were not applied -- check for typos against the documented schema.",
            len(unknown_keys),
            path,
            ", ".join(sorted(unknown_keys)),
        )


_VALID_CONFIG_EXTENSIONS = {".yaml", ".yml"}


def _validated_config_path(raw: str) -> Path:
    resolved = Path(raw).resolve()
    if resolved.suffix not in _VALID_CONFIG_EXTENSIONS:
        raise ValueError(f"Config path must be a .yaml/.yml file, got: {resolved.name}")
    return resolved


def load_config(config_path: Optional[str] = None) -> AppConfig:
    """Load config with two-layer merging: default.yaml then local overrides.

    Layer 1: config/default.yaml (always loaded, sane defaults in VCS)
    Layer 2: config/local.yaml or path from CONCENTRATOR_CONFIG env var
             (user-specific overrides, gitignored)
    """
    cfg = AppConfig()

    _apply_yaml(cfg, Path("config/default.yaml"))

    local = config_path or os.environ.get("CONCENTRATOR_CONFIG", "config/local.yaml")
    _apply_yaml(cfg, _validated_config_path(local))
    if cfg._provisioned_id:
        cfg._provisioned_path = Path(local).absolute()
    _resolve_radio_frequency(cfg.radio, cfg.meshtastic.primary_channel_name)
    from src.radio.pimesh_runtime import configure_runtime
    configure_runtime(cfg)

    return cfg


def _get_local_yaml_path() -> Path:
    """Resolve the local.yaml path used for user overrides."""
    raw = os.environ.get("CONCENTRATOR_CONFIG", "config/local.yaml")
    return _validated_config_path(raw)


def saved_plugin_section(plugin_id: str, fallback: object = None) -> dict:
    """Read current plugin settings; use startup values only if absent on disk.

    Plugins can save settings after startup. Reusing the startup copy when
    changing enablement or provenance would overwrite those newer settings.
    """
    path = _get_local_yaml_path()
    if path.exists():
        with open(path, "r") as fh:
            data = yaml.safe_load(fh)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("Saved configuration must be a mapping")
        plugins = data.get("plugins", {})
        if not isinstance(plugins, dict):
            raise ValueError("Saved plugins must be a mapping")
        if plugin_id in plugins:
            if not isinstance(plugins[plugin_id], dict):
                raise ValueError("Saved plugin settings must be a mapping")
            return dict(plugins[plugin_id])
    return dict(fallback) if isinstance(fallback, dict) else {}


def save_section_to_yaml(
    section: str, values: dict | bool, *, merge_subsection: str | None = None,
    replace_section: bool = False, also_merge: dict[str, dict] | None = None,
) -> None:
    """Merge values into a section of local.yaml without destroying other sections.

    Reads the existing file (if any), updates only the specified section,
    and writes back. Creates the file if it doesn't exist.
    A boolean replaces a top-level permission flag instead of merging a mapping.
    Use replace_section for a complete validated section to discard stale fields.
    also_merge applies related partial sections in the same file write.
    """
    path = _get_local_yaml_path()
    existing: dict = {}
    if path.exists():
        with open(path, "r") as fh:
            existing = yaml.safe_load(fh) or {}

    if section not in existing:
        existing[section] = {}
    if not replace_section and isinstance(existing[section], dict) and isinstance(values, dict):
        # Partial settings forms must preserve fields they do not manage.
        if merge_subsection and merge_subsection in values:
            saved = existing[section].get(merge_subsection)
            if isinstance(saved, dict):
                values = {**values, merge_subsection: {**saved, **values[merge_subsection]}}
        # Replace the mapping so a YAML alias cannot also update another slot.
        existing[section] = {**existing[section], **values}
    else:
        existing[section] = values

    for name, changes in (also_merge or {}).items():
        saved = existing.get(name)
        existing[name] = {**saved, **changes} if isinstance(saved, dict) else changes

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "w") as fh:
            yaml.dump(existing, fh, default_flow_style=False, sort_keys=False)
    except PermissionError:
        import getpass
        hint_user = getpass.getuser() or "meshpoint"
        raise PermissionError(
            f"Cannot write to {path}. "
            f"Fix with: sudo chown {hint_user}:{hint_user} {path}"
        )


def validate_activation(config: AppConfig) -> None:
    """Require a valid signed API key before the concentrator pipeline starts."""
    token = config.upstream.auth_token
    if not token:
        print("\n  Meshpoint is not activated.\n")
        print("  An API key is required to run the concentrator.")
        print("  Get a free key at https://meshradar.io\n")
        print("  Then run:  meshpoint setup\n")
        sys.exit(1)

    from src.activation import verify_license_key

    if not verify_license_key(token):
        print("\n  Invalid API key.\n")
        print("  The key in your config is not a valid Meshradar license.")
        print("  Generate a new key at https://meshradar.io\n")
        print("  Then run:  meshpoint setup\n")
        sys.exit(1)


def save_additional_receive(values: dict) -> None:
    """Atomically replace only the additional receive section; retain unrelated config."""
    import tempfile
    from src.radio.additional_receive import AdditionalReceive
    validated = AdditionalReceive.model_validate(values).model_dump()
    path = _get_local_yaml_path()
    existing = yaml.safe_load(path.read_text()) if path.exists() else {}
    if existing is None:
        existing = {}
    if not isinstance(existing, dict):
        raise OSError("Existing configuration is not a mapping")
    existing["additional_receive"] = validated
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".receive-", suffix=".yaml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            yaml.safe_dump(existing, out, sort_keys=False)
            out.flush()
            os.fsync(out.fileno())
        if path.exists():
            os.chmod(temp, path.stat().st_mode & 0o777)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
