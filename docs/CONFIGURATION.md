# Configuration Guide

## PiMesh protocol selection (experimental)

On a provisioned PiMesh-1W installation, **Configuration > Radio** selects
Meshtastic or MeshCore. Switching reconnects the dashboard and keeps each
protocol's identity, channels and radio settings. The HAT runs one protocol at
a time; other installations do not expose this selector.

**Settings > Updates** selects the software branch, not the radio protocol.
First-time HAT provisioning requires the CLI installer. See the
[PiMesh guide](PIMESH.md) for installation, activation and recovery.

PiMesh daemon identities and configuration live outside Meshpoint's usual data
directory. Back up those directories separately as described in the PiMesh guide;
the dashboard backup alone does not capture the complete radio installation.

## v0.8.0 device-side permissions

In the development build, source installation and Web Terminal default to disabled,
including on upgrades with no explicit settings. Administrators can change source
installation immediately in **Settings > Plugins > Manage sources > Allow plugin
downloads**. This saves `plugin_sources_enabled` automatically; no YAML edit is needed.

Web Terminal still requires a device-side setting. Merge this into
`config/local.yaml`, using an unquoted YAML boolean, then restart Meshpoint:

```yaml
dashboard:
  web_terminal_enabled: true
```

Web Terminal has no dashboard toggle. Existing installed modules remain
usable when source installation is locked. Terminal grants an administrator a
full shell as the service account. See [plugins](PLUGINS.md#install-and-enable)
and [dashboard access](DASHBOARD-ACCESS.md#device-side-permissions) for scope and
backup-restore considerations. Merge with any existing `dashboard` mapping.

All settings live in `config/default.yaml` with user overrides in `config/local.yaml`. The service merges both files at startup: anything in `local.yaml` overrides the default. You only need to add the settings you want to change.

Edit your local config:

```bash
sudo nano /opt/meshpoint/config/local.yaml
```

Restart after any config change: `sudo systemctl restart meshpoint`

### Backup and restore

**v0.8.0 development:** Restore validation rejects symbolic links, hard links,
device entries and FIFOs before extraction. Use a backup produced by Meshpoint;
do not remove validation to accept a hand-edited archive. Regular file and
directory members remain supported.

The backup includes regular files under the configured database's parent data
directory, including installed plugin/theme files and Reticulum data when stored
there. Native tools installed elsewhere on the OS are not included. Only the
main database receives a live SQLite snapshot; other plugin databases are
copied as files. For a consistent optional-app backup, disable the app and
restart Meshpoint before downloading the archive, then re-enable it afterward.
The saved backup reflects that disabled state. Verify optional app recovery on
a test device before relying on it. Treat backups containing plugin code and
Reticulum identity material as trusted, private archives.

**Download backup (healthy Pi):** **Settings → System → Download backup** writes a timestamped `.tar.gz` to your browser. Save it on your PC or NAS, not only on the Pi. The archive is not encrypted and contains API keys, channel PSKs, PKI private material, and your full local database.

**Restore** replaces `config/local.yaml` and resets the live `data/` tree to match the archive. Anything that happened on the Pi after that backup (including **Clear database**) is discarded. Upload staging folders (`data/restore-incoming/`) and prior `data/pre-restore-stash-*` folders are left untouched.

**Private plugin state** stays on the device. Meshpoint excludes it from
downloads and the local recovery copy. Data file symlinks are skipped, and
hard-linked private files block backup and restore. A restore that reaches
the apply step changes the device's restore marker, even if it is interrupted
or a plugin is disabled. Affected plugins may require a new identity and
re-pairing. A backup cannot transfer these identities to a new SD card.
See [private plugin state](PLUGINS.md#private-plugin-state-and-restore-detection).

**Fresh SD or wiped install (typical user flow):**

1. Install Meshpoint (`git clone` + `scripts/install.sh` on the new card).
2. Run **`sudo meshpoint setup`** once and paste a valid Meshradar API key so the service can start (the dashboard does not load on a blank install without this step).
3. Open the dashboard, complete **`/setup`** for the admin password.
4. **Settings → System → Restore backup** and upload your saved `.tar.gz`.
5. After restart, sign in with your **pre-disaster** dashboard password. Confirm nodes and packets, then check upstream logs for `connected to wss://api.meshradar.io`.

**Important:** Restore puts back the API key from the backup. If you deleted that key on [meshradar.io](https://meshradar.io) after taking the backup, local data will still restore but upstream will log `HTTP 403` until you generate a new key for the same `device_id` and update it via `sudo meshpoint setup` or `upstream.auth_token` in `config/local.yaml` (there is no dashboard field for the API key yet).

Full walkthrough: [TROUBLESHOOTING.md](TROUBLESHOOTING.md#disaster-recovery-with-a-saved-backup-recommended). SSH-only restore: `sudo bash /opt/meshpoint/scripts/restore_finish.sh /path/to/backup.tar.gz`.

---

## Dashboard map tiles

In **Configuration > Advanced > Map tiles**, administrators can save an
OpenStreetMap-compatible tile URL template. Include `{z}`, `{x}`, and `{y}`;
HTTP(S) URLs and local paths such as `/api/offline-map/tiles/region/{z}/{x}/{y}.png`
are accepted. The local tile service or plugin must already be installed and running.
The default is `https://tile.openstreetmap.org/{z}/{x}/{y}.png`.

Reload the dashboard after saving; a service restart is unnecessary. The setting
is persisted as `dashboard.map_tile_url` and is also available to plugins through
admin-only `PUT /api/config/dashboard`. The map retains OpenStreetMap attribution.
This configures tile requests only; it does not make the entire dashboard available
offline. The default layer initializes immediately while configuration loads.

## Radio

For dashboard roles and opt-in public summaries, see
[Dashboard access](DASHBOARD-ACCESS.md). Public-view changes apply immediately;
the general restart guidance above does not apply to those access controls.
For optional app configuration, dependency setup, enable/restart requirements,
and themes, see [Plugins and themes](PLUGINS.md). Reticulum uses separate radio
settings; see [regional profiles](RETICULUM-REGIONS.md).

```yaml
radio:
  region: "US"                 # US, EU_868, ANZ, IN, KR, SG_923
  frequency_mhz: 906.875       # override within region's band limits
  spreading_factor: 11         # 7-12. 11=LongFast, 9=MediumFast, 7=ShortFast/Turbo
  bandwidth_khz: 250.0         # 125, 250, or 500
  coding_rate: "4/5"           # 4/5, 4/6, 4/7, 4/8
  sync_word: 0x2B              # 0x2B = Meshtastic. Don't change unless you know why.
  preamble_length: 16          # 16 = Meshtastic standard
  tx_power_dbm: 22             # SX1302 concentrator output power
  spectral_scan_interval_seconds: 60   # noise floor sampler cadence (0 disables)
  sx1261_spi_path: ""          # SX1261 SPI device for spectral scan (empty = disabled)
```

The region sets the base frequency, spreading factor, and bandwidth automatically. You only need `region` in most cases. Override `frequency_mhz`, `spreading_factor`, or `bandwidth_khz` individually to tune for non-default presets (MediumFast, ShortFast, etc.) or custom frequency slots.

### Region Defaults and Band Limits

| Region | Default frequency | Allowed band |
|---|---|---|
| `US` | 906.875 MHz | 902.0 - 928.0 MHz |
| `EU_868` | 869.525 MHz | 863.0 - 870.0 MHz |
| `ANZ` | 919.875 MHz | 915.0 - 928.0 MHz |
| `IN` | 865.875 MHz | 865.0 - 867.0 MHz |
| `KR` | 922.875 MHz | 920.0 - 923.0 MHz |
| `SG_923` | 917.875 MHz | 917.0 - 925.0 MHz |

If `frequency_mhz` falls outside the region's band limits, the service will reject it at startup. Omit `frequency_mhz` entirely to tune to the region default.

### Spectral Scan (Noise Floor)

The dashboard's sidebar shows a live noise-floor reading. There are two ways the service can produce that number; which one applies depends on your concentrator hardware.

**Hardware capability matrix:**

| Carrier board | SX1261 reachable from Pi? | Spectral scan supported? |
|---|---|---|
| Semtech SX1302CXXXGW1 reference kit | yes (own SPI line) | yes |
| RAK2287 / RAK5146 / SenseCap M1 / most off-the-shelf concentrators | no (SX1261 is wired behind the SX1302's SPI router, not directly to the Pi) | no — packet-derived fallback only |
| Custom carriers with SX1261 on a dedicated CE line | yes | yes, after configuring `sx1261_spi_path` |

**Default behaviour (works everywhere):** `sx1261_spi_path` is empty, so the service skips the SX1261 init entirely and derives the noise floor from packet metadata — specifically a rolling minimum of `RSSI − SNR` across recently-decoded frames. This is a *loose upper bound* on the true noise floor (it tracks the quietest signal we managed to demodulate), but on a normally-operating link it converges to within a few dB of the real ambient floor and is good enough to spot RF interference, broken antennas, or unusually noisy bands.

**Opting in to true spectral scan:** if you have a board that exposes the SX1261 directly to the Pi (the Semtech reference kit is the common case), add this to `config/local.yaml`:

```yaml
radio:
  sx1261_spi_path: "/dev/spidev0.1"
  spectral_scan_interval_seconds: 60
```

When enabled, every `spectral_scan_interval_seconds` (default 60, minimum 5) the SX1261 samples ambient channel power on the radio's frequency for roughly 50 ms and the service reports the 10th-percentile reading as the noise floor. At 60 s cadence that is ~0.08% of receive time. If you set `spectral_scan_interval_seconds: 0`, scanning is disabled entirely and the packet-derived fallback is used.

**Detecting an unsupported board.** If you set `sx1261_spi_path` on a carrier where the SX1261 isn't directly reachable, `libloragw` will log lines like:

```
ERROR: sx1261_check_status: SX1261 status is not as expected: got:0x00 expected:0x22
ERROR: failed to patch sx1261 radio for LBT/Spectral Scan
```

…and `lgw_start()` may then refuse to bring up the concentrator. If you see that, revert `sx1261_spi_path` to `""`, restart the service, and stay on the packet-derived fallback.

If your `libloragw` build does not expose the spectral scan symbols at all (older HAL revisions), the service logs a single info line at startup and falls back automatically.

### Standard Meshtastic Presets

To match a Meshtastic preset, set `spreading_factor` and `bandwidth_khz` together:

| Preset | SF | BW (kHz) |
|---|---|---|
| ShortTurbo | 7 | 500 |
| ShortFast | 7 | 250 |
| ShortSlow | 8 | 250 |
| MediumFast | 9 | 250 |
| MediumSlow | 10 | 250 |
| LongFast (default) | 11 | 250 |
| LongModerate | 11 | 125 |
| LongSlow | 12 | 125 |

**One preset per Meshpoint.** The dashboard preset (LongFast, MediumFast, etc.)
sets a single frequency, bandwidth, and default spreading factor for TX. The
concentrator still demodulates **SF7-SF12 in parallel on that frequency**, so
you can hear nodes using different spreading factors on the same channel plan.
You cannot listen to multiple modem presets or multiple frequencies at once on
one concentrator (multi-preset IF chains are backlog). A Meshtastic USB node
can sit on a second preset while the concentrator stays put: [USB nodes](USB-NODES.md).

### Custom presets (Configuration → Radio)

The dashboard's **Configuration → Radio** card includes a **Custom**
chip alongside the named preset buttons. Selecting Custom reveals
inputs for spreading factor (5-12), bandwidth (125 / 250 / 500 kHz),
and coding rate (4/5, 4/6, 4/7, 4/8). Use it for combinations that
don't appear in the named-preset table above (for example
SF11 / BW125 / CR4/8 for an extra-resilient long-range link, or
SF7 / BW500 / CR4/5 to mirror the deprecated ShortTurbo).

When `current_preset` in the radio configuration is empty (because
the saved SF / BW / CR doesn't match any named preset), the card
opens on Custom automatically and pre-fills the three inputs from
the values in `local.yaml` so you can see exactly what you're on.

Modem changes always require a service restart; the dashboard
prompts you when one is needed. Off-spec combinations (anything
not in the named table) may be silently dropped by neighboring
nodes, so set the same Custom values on the receiving side too.

### Changing Region

```yaml
radio:
  region: "EU_868"
```

To also update your MeshCore companion radio:

```bash
meshpoint meshcore-radio EU
```

Or enter a custom frequency: `meshpoint meshcore-radio custom`

See the [Onboarding Guide](ONBOARDING.md#changing-meshcore-radio-frequency) for full details.

---

## Firmware flash (Configuration → Firmware)

Flash official **Meshtastic** or **MeshCore** companion firmware to a USB-serial
board from the dashboard (GitHub release → board → port → flash stream).
Admin session required.

- **ESP32 family:** `esptool` `write_flash` of merged/factory binaries. Needs
  `esptool` in the Meshpoint venv via `requirements.txt` / `scripts/install.sh`
  (do not use the Debian system package). **Erase everything** defaults off so
  same-stack upgrades keep identity/settings; enable it for blank boards or
  stack swaps.
- **nRF52840 family:** Adafruit serial DFU of the release `.zip` / `-ota.zip`
  via `adafruit-nrfutil` with 1200-baud touch (enters DFU over USB without
  unplug). Selecting an nRF board shows a DFU panel and optional drag-drop for
  a custom `.zip` or `.uf2`. UF2 volume copy is recovery when a bootloader
  drive is already mounted. Needs `adafruit-nrfutil` in the venv.
- **RP2040 / RP2350 / STM32:** listed but not flashable from Meshpoint yet.

See `docs/COMMON-ERRORS.md` if flash fails with esptool / nrfutil missing or
asks for a BOOT button (touch failed; on-site recovery).

## Capture Sources

```yaml
capture:
  sources:
    - concentrator             # SX1302/SX1303 LoRa concentrator (RAK2287, etc.)
    - meshcore_usb             # optional MeshCore USB companion
    # - serial                 # optional Meshtastic USB node(s), alongside concentrator or instead of it
    # - mock                   # optional synthetic packets for development
  serial:                      # dashboard: Configuration → Serial (up to 4 USB nodes)
    - serial_port: "/dev/serial/by-path/..."
      serial_baud: 115200
      label: "mf"
  concentrator_spi_device: "/dev/spidev0.0"  # Bobcat 300: "/dev/spidev5.0"
  meshcore_usb:
    auto_detect: true          # scans /dev/ttyUSB* and /dev/ttyACM*
    serial_port: null          # pin this when more than one USB radio is attached
    baud_rate: 115200
    serial_compatibility: automatic  # automatic or library_default
    companion_boot_time: 2.0   # seconds (2-60) to wait after a reset during reconnect recovery
```

In **Configuration → MeshCore → USB capture source**, keep **Serial compatibility**
on **Automatic** unless the companion has trouble connecting. Automatic releases
DTR on supported CP210x bridges to avoid entering the boot console. **Library
default** opens the port with the MeshCore library's own settings. Save the USB
source and restart the service to apply either choice. If the companion enters
its boot console or fails to connect, return to Automatic and restart.

If **Serial compatibility** and **Companion boot time** both disappear after
an update, open the dashboard at its root URL and hard-refresh the page.
Both fields should remain visible when a USB companion connects. If they
are still missing, check the installed revision before changing any settings.

Serial compatibility applies during discovery, initial connection and
reconnect. TCP connections and the DTR reset procedure are unchanged.
If the companion starts late, automatic discovery keeps watching for USB
devices. A pinned source waits for that port only. Meshpoint skips known
GPS receivers and ports reserved by Meshtastic serial capture or USB relay.

The companion boot time applies only after a serial reset on the second or later
reconnect attempt. It does not delay initial connections or TCP recovery.
Restart the service after changing it. Invalid YAML values log a warning and
leave the previous layer's value in effect (2 seconds by default).

The setup wizard configures sources automatically. To add or remove USB
radios later, use the dashboard (preferred) or edit `sources` and restart.

**Available source types:**

| Source | Purpose |
|---|---|
| `concentrator` | SX1302/SX1303 LoRa concentrator (RAK2287, RAK7248, SenseCap M1) |
| `meshcore_usb` | MeshCore USB companion (Heltec V4, T-Beam, RAK4631 with MeshCore firmware) |
| `serial` | Meshtastic USB node(s). Works with a concentrator (second preset / band) or as the only Meshtastic source. Dashboard: **Configuration → Serial**. |
| `mock` | Synthetic packet generator for development. Not for production. |

When more than one USB radio is attached, pin each port (Serial list and
`meshcore_usb.serial_port`). Auto-detect can grab the wrong Espressif
board. How-to: [USB nodes](USB-NODES.md).

---

## Location (GPS) source

```yaml
location:
  source: "static"           # static | gpsd | uart
  gpsd_host: "127.0.0.1"     # gpsd TCP host (only when source=gpsd)
  gpsd_port: 2947            # gpsd TCP port
  update_interval_seconds: 5 # how often the coordinator polls the source
  min_fix_quality: 1         # minimum NMEA fix quality (1=2D, 3=3D)
```

`location.source` selects where the Meshpoint reads **live GPS fixes**
(for the Configuration → GPS skyplot and optional mesh POSITION
broadcasts). The setup wizard always writes static lat/lon/alt under
`device.*` as the **registered Meshradar fleet pin** (see
[Device Identity](#device-identity)); live gpsd does **not** overwrite
those values. Source changes require a service restart; registered
coordinates and mesh position settings hot-reload from the dashboard.

| Source | Behavior |
|---|---|
| `static` (default) | No live GPS hardware. Registered coordinates live in `device.*` only. Skyplot shows the static pin. |
| `gpsd` | Reads live fixes from the system `gpsd` daemon over TCP (`127.0.0.1:2947`). Recommended for any USB GPS receiver (u-blox 7, u-blox 8, VFAN puck, generic CDC ACM sticks). Skyplot and stats update from the live fix. |
| `uart` | Reserved for direct-serial reads from a Pi HAT GPS (e.g. RAK 7248). Currently a placeholder; falls back to static and surfaces an explanatory error in the dashboard. |

### Mesh position broadcasts (LoRa / Meshtastic app map)

When native TX is enabled (`transmit.enabled: true`), the Meshpoint can
send periodic Meshtastic POSITION packets. That is **separate** from
the Meshradar fleet pin in `device.*`.

Configure on **Configuration → GPS → Mesh position broadcasts**, or in
yaml. Set **Position broadcast interval** on the same GPS page (or
`transmit.position.interval_minutes` in yaml). Default is **15 minutes**.
Use **0** to pause POSITION packets without disabling TX.

```yaml
transmit:
  position:
    interval_minutes: 15
    startup_delay_seconds: 180
    coordinate_source: "static"       # static | live
    location_precision: "approximate"  # exact | approximate | none (both sources)
```

| Setting | Values | Meaning |
|---|---|---|
| `coordinate_source` | `static` (default) | Broadcast the registered pin from `device.latitude/longitude`. |
| | `live` | Broadcast the live gpsd/UART fix. Requires `location.source` other than `static`. |
| `location_precision` | `approximate` (default for both sources) | Round to ~2 decimal places before POSITION TX (about **0.7 mi** / **1.1 km**; the dashboard label follows Settings → Meshpoint distance units). |
| | `exact` | Full precision from the selected coordinate source. |
| | `none` | Skip POSITION broadcasts for either source (privacy: no position on mesh). |

Privacy applies equally to Registered pin and Live GPS. Approximate rounds
latitude and longitude to two decimal places, not a random offset or a guaranteed
minimum distance from the actual position. Saved registered coordinates remain
unchanged. Existing `approximate` and `none` settings now also protect registered
pin broadcasts; select `exact` explicitly if full precision is intended.

### Mesh telemetry broadcasts (LoRa / device health)

When native TX is enabled, the Meshpoint can send periodic Meshtastic
`device_metrics` telemetry (`TELEMETRY_APP`). That is **separate** from
NodeInfo and POSITION.

Configure on **Configuration → Radio → Telemetry broadcast interval**, or in
yaml:

```yaml
transmit:
  telemetry:
    interval_minutes: 30
    startup_delay_seconds: 120
```

Default is **30 minutes**. Use **0** to pause telemetry broadcasts.

### Using gpsd (USB GPS receivers)

`scripts/install.sh` installs `gpsd` and `gpsd-clients`, configures
`/etc/default/gpsd` for **USB hotplug** (`USBAUTO="true"`,
`DEVICES=""`, `GPSD_OPTIONS="-n"`), and enables `gpsd.socket`. As
of v0.7.5 this happens on every fresh install **and** every
upgrade re-run.

To enable live GPS:

1. Plug in a USB GPS receiver. udev rules shipped with `gpsd`
   recognize u-blox VIDs (`0x1546`) and auto-attach the device.
   The MeshCore USB auto-detect path (`UsbPortClassifier`) skips
   any port classified as `gps_known`, so a u-blox stick will
   never be probed as a MeshCore companion.
2. Open the dashboard at **Configuration → GPS**. Set **Registered
   coordinates** (Meshradar fleet pin). Switch **Source** to **gpsd**
   for live skyplot data. Optionally set **Mesh position broadcasts**
   to **Live GPS** with **Approximate** or **Precise** privacy, then
   click **Save**. Changing the GPS source type requires a service
   restart; coordinate and mesh-position edits hot-reload.
3. Watch the **GPS** card. The skyplot animates, satellite dots
   render at their azimuth/elevation, and the fix-mode lamp flips
   from grey (no fix) → amber (2D) → green (3D) as the receiver
   acquires.

For headless / yaml-only setup add the section above to
`local.yaml` and restart the service. Verify with `cgps` (shipped
in `gpsd-clients`) or `gpsmon`.

### Receiver compatibility

| Receiver | Protocol | Tested |
|---|---|---|
| u-blox 7 USB stick | USB CDC ACM, NMEA + UBX | yes (RAK V2 .141) |
| u-blox 8 USB stick | USB CDC ACM, NMEA + UBX | yes |
| VFAN ublox 7 USB puck | USB CDC ACM, NMEA + UBX | yes |
| RAK 7248 onboard u-blox via UART (`/dev/ttyAMA0`) | NMEA over UART | placeholder (`source: uart`, not yet wired) |

Other USB receivers should work as long as `gpsd` recognizes the
device's VID. If `cgps` shows data but the dashboard does not,
check `journalctl -u meshpoint | grep -i gpsd` for connection
errors and confirm `source: gpsd` in `local.yaml`.

### Privacy

Three independent surfaces:

| Surface | Config | Notes |
|---|---|---|
| **Meshradar cloud** | `device.latitude/longitude` | Always the registered pin. Live GPS never moves the fleet marker. |
| **LoRa mesh (POSITION)** | `transmit.position.coordinate_source` + `location_precision` | Choose registered pin or live GPS; approximate / precise / hidden on either source. |
| **MQTT** | `mqtt.location_precision` | Applies to position fields in MQTT publishes only (`exact` / `approximate` / `none`). |

To run a mobile Meshpoint without leaking live coordinates on the mesh,
use **Live GPS** with **Hidden** mesh privacy, or keep mesh source on
**Registered pin**. To keep Meshradar on your home pin while testing
gpsd outdoors, leave registered coordinates at home and use live mesh
POSITION only if you intend to advertise on the LoRa map.

---

## Primary Channel Name

The primary (channel 0) name is used to compute the Meshtastic channel hash on transmitted packets. It must match the primary channel name on your mesh for outgoing messages to be heard.

```yaml
meshtastic:
  primary_channel_name: "LongFast"
```

The default is `LongFast` (Meshtastic's standard public channel). Change it only if your mesh uses a custom primary channel name. You can also edit this from the dashboard: open the **Radio** tab, edit **Channel 0**, and save. The Radio and Messages tabs reflect the same value.

### Quick Deploy (QR export)

**Configuration → Channels → Quick Deploy** exports public channel parameters for field radios:

- QR code and `https://meshtastic.org/e/#…` URL (Meshtastic app compatible)
- Downloadable JSON via `GET /api/config/export`

The QR code, link and JSON use the saved Meshtastic region, modem settings,
frequency and hop limit. A standard frequency uses its one-based Meshtastic
slot. Other in-band frequencies use an explicit MHz override. Custom modem
settings include spreading factor, bandwidth and coding rate. If Meshpoint
cannot represent the tuning, it withholds the export.

For **EU_868**, check the frequency in MHz. The legacy gateway slot numbers
start at a different frequency from Meshtastic's EU_868 slots. For example,
standard EU_868 LongFast uses 869.525 MHz. Quick Deploy checks the actual
frequency against the receiving radio's band before sharing it.

**Export TX** shows what the QR code requests. It is enabled only when
native Meshtastic transmission is enabled and the preset supports it.
MeshCore settings have no effect.

**If a radio must stay receive-only, do not use Quick Deploy to set its
first region.** Some Meshtastic firmware enables TX when the region changes
from unset, even if the QR code requests TX off. After import, check the
region, slot or frequency, modem settings and TX on the receiving radio.

Changing regions can also update the radio's default MQTT topic root,
even when MQTT is disabled. If you use MQTT, check the topic before
publishing. Quick Deploy does not include broker settings in the QR code.

**Private channel keys are never exported.** The QR uses the standard Meshtastic default PSK only (`AQ==`), matching a public primary channel deployment. Scan with the Meshtastic mobile app (Android in-app scanner; iOS camera).

---

## Private Channel Monitoring

By default, the Meshpoint decrypts traffic on the standard Meshtastic default key (`AQ==`). To also decode packets on your private channels, add the channel keys to `local.yaml`:

```yaml
meshtastic:
  channel_keys:
    MyChannel: "base64encodedPSK=="
    AnotherChannel: "anotherBase64PSK=="
```

**Finding your channel's PSK:** Open the Meshtastic app, go to the channel settings, and copy the pre-shared key (base64 format).

**Channel name must match exactly** what's configured on your Meshtastic node (case-sensitive).

The Meshpoint tries each configured key when decoding a packet. Packets matching any configured key will be fully decoded. Packets on channels with unknown keys will continue to show as ENCRYPTED.

To change the default Meshtastic key (if your primary channel uses a non-default PSK):

```yaml
meshtastic:
  default_key_b64: "yourPrimaryKeyBase64=="
```

### MeshCore Keys

MeshCore uses its own default channel key, configurable separately:

```yaml
meshcore:
  default_key_b64: null              # leave null to use the MeshCore built-in default
  channel_keys: 
    SomeChannelName: "32-BytePSK"      # Meshcore Channel Name with 32-Byte Hex PSK. One channel per line            
```
Slot 0 is public. Meshpoint can manage up to seven additional channels.
On startup and when the same companion reconnects, Meshpoint verifies matching
slots and can fill empty ones. It preserves occupied and unreadable slots.
A first USB connection after startup only verifies existing channels.
Private sends stay unavailable until the slot matches the configured key.

Review the full channel list before saving it in the dashboard. An explicit
save replaces the companion's user channels and removes slots omitted from
the list. Meshpoint reads the slots back to check the change.

### MeshCore Companion Identity (v0.7.5+)

The USB companion's advert name is what neighbors see in their
contact list and on the mesh. As of v0.7.5 the dashboard owns the
rename path:

- **Configuration → MeshCore → Companion name** edits the input,
  ticks "Send advert after save" (default on), and clicks
  **Save Name**. The Meshpoint sends `CMD_SET_ADVERT_NAME` to the
  companion (via `meshcore.commands.set_name`), persists the
  cleaned name to `local.yaml` under `meshcore.companion_name`, and
  optionally fires an advert so neighbors pick up the new name
  immediately.
- The configured name is reapplied when the same USB companion
  reconnects. A late first connection or a different companion keeps
  its own name. To rename a replacement, confirm the radio and use
  **Save Name**.

```yaml
meshcore:
  companion_name: "Mesh Lab East"    # optional. Reapplied when the same companion reconnects.
```

Leave `companion_name` unset (the default) to keep the name stored on
the companion.

Validation (shared between the dashboard and the on-connect
re-apply path): the name is stripped of leading/trailing
whitespace, must not be empty, and must fit in **32 UTF-8 bytes**
(conservative cap matching the companion firmware's accepted
range). 4-byte unicode codepoints (some emoji) count toward that
limit.

---

## Smart Relay

> **Status: experimental — native onboard relay added in v0.7.4.** When `transmit.enabled: true` the Meshpoint now relays through its own SX1302 concentrator using identity-preserving re-broadcast (original `source_id` and `packet_id` survive, only `hop_limit` is decremented). No second radio required. **Hardware validation is still in progress** — please report results in Discord or via a Github issue.

### Native onboard relay (preferred)

Set both `transmit` and `relay` to enabled. The same SX1302 that handles outgoing messages re-broadcasts captured packets, sharing duty-cycle accounting so relay traffic can never crowd out user TX:

```yaml
transmit:
  enabled: true
  # ... see Transmit (Native Messaging) below for the full block

relay:
  enabled: true
  max_relay_per_minute: 20
  burst_size: 5
  min_relay_rssi: -110.0
  max_relay_rssi: -50.0
  # serial_port intentionally omitted — native path is used
```

Encrypted packets (no key match locally) and MeshCore packets are intentionally skipped on the native path to avoid emitting garbage on the air.

### Legacy USB-companion relay

The original v0.7.0–v0.7.3 path is preserved for setups that already have a second Meshtastic radio attached. Only used when `transmit.enabled: false` and `relay.serial_port` is set:

```yaml
relay:
  enabled: true
  serial_port: "/dev/ttyACM1"  # relay radio serial port
  serial_baud: 115200
  max_relay_per_minute: 20     # token-bucket rate limit
  burst_size: 5                # max burst before throttle
  min_relay_rssi: -110.0       # ignore weak packets
  max_relay_rssi: -50.0        # ignore local packets (too strong)
```

The relay path is independent from RX: transmission never blocks packet reception. Packets are deduplicated by ID, rate-limited, and filtered by signal strength before relay.

---

## Transmit (Native Messaging)

Enable the Meshpoint to send messages directly through the onboard SX1302 concentrator (Meshtastic) and the MeshCore USB companion (MeshCore). This powers the Messages tab on the local dashboard.

```yaml
transmit:
  enabled: false               # opt-in
  node_id: null                # auto-generated 4-byte Meshtastic node ID
  tx_power_dbm: 14             # conservative default (dBm)
  # max_duty_cycle_percent omitted: auto-derives from radio.region
  long_name: "Meshpoint"
  short_name: "MPNT"
  hop_limit: 3
```

**`enabled`**: must be `true` to send from the Messages tab. Disabled by default.

**`node_id`**: leave as `null` to auto-generate. Once set, do not change it: your node identity is what other nodes see and cache in their contact lists.

**`tx_power_dbm`**: 14 dBm is conservative and compliant in most regions. Raise carefully; check your regional ISM band limits before increasing.

**`max_duty_cycle_percent`**: airtime limit as a percent of wall clock. Omit (or set to `null`) to auto-derive from `radio.region`: 10% in US/ANZ/KR/SG_923, 1% in EU_868/IN. Set explicitly in `local.yaml` to override (e.g. `25.0`). See `RADIO-CONFIG-EXPLAINED.md` for the full table and rationale.

**`long_name` / `short_name`**: shown to other nodes (long name in node lists, short name on compact displays). Match your naming convention.

**`hop_limit`**: initial hop count on outgoing Meshtastic messages. 3 is typical; higher values mean more relays and more airtime.

MeshCore transmission uses the USB companion node: configure its serial port under `capture.meshcore_usb` (see Capture Sources above). The companion handles encryption and RF timing; the Meshpoint sends serial commands.

### MeshCore message feedback

Hover over or tap **Heard N repeats** to see saved repeater paths in a small popover.
RSSI and SNR are measured at your radio for each returning copy, not at every
repeater. Names are best-effort matches against the local roster; unknown or
ambiguous identifiers remain labeled. Up to the first 32 copies per message
retain path details. Older messages may have a count without saved paths.
Use Escape, the close button, or tap outside to dismiss the popover.


The Messages view uses the same feedback path for serial/USB companions and
PiMesh TCP companions. No additional installation or setting is required.

- Sent channel messages show **Heard N repeats** when their authenticated
  radio echoes can be matched. This counts repeated copies heard by your own
  radio, not unique repeaters, total network reach, or recipient delivery.
- Sent DMs show **Sent · Delivery unconfirmed** until the companion reports
  the matching recipient acknowledgement, then **Delivered**. This confirms
  receipt, not that the recipient has read the message.
- DM repeat counts are not available through the standard companion send
  response: it exposes an acknowledgement token, not the outgoing encrypted
  packet needed to match echoes reliably. Meshpoint does not infer counts
  from unrelated traffic or treat an ACK as a repeat.

Recorded feedback persists in message history. New observations are matched
for up to 15 minutes while Meshpoint remains running (at most 128 recent sends).
A service restart ends tracking for earlier sends but preserves their recorded
feedback. Older messages and sends without tracking information omit the count;
**Heard 0 repeats** means tracking was available but no repeated copy was heard.
Lack of an echo or ACK does not prove that the message failed to arrive.

Protocol references: [MeshCore companion interface](https://github.com/meshcore-dev/MeshCore/blob/main/examples/companion_radio/MyMesh.cpp)
and [MeshCore Python SDK](https://github.com/meshcore-dev/meshcore_py).

---

## Upstream (Cloud)

```yaml
upstream:
  enabled: true
  url: "wss://api.meshradar.io"
  reconnect_interval_seconds: 10
  buffer_max_size: 5000        # local buffer during disconnects
  auth_token: null             # set by setup wizard
```

When enabled, the Meshpoint connects to [Meshradar](https://meshradar.io) via WebSocket and relays captured packets for aggregated mesh intelligence. The connection auto-reconnects with backoff and buffers packets locally during outages.

### Running Offline

To run the Meshpoint without sending anything to the cloud, set:

```yaml
upstream:
  enabled: false
```

When `enabled: false` the Meshpoint never opens an upstream connection and never transmits any packet, heartbeat, or telemetry to meshradar.io. All capture, decoding, dashboard, MQTT, and storage features still work.

> **Note:** the service still requires a valid `auth_token` to be present in your config at startup. Run the setup wizard once and paste the API key you received from Meshradar, then flip `upstream.enabled: false` and operate fully offline. A standalone "no API key required" mode is on the backlog.

---

## Storage

```yaml
storage:
  database_path: "data/concentrator.db"
  max_packets_retained: 100000
  cleanup_interval_seconds: 3600
```

Packets are stored in a local SQLite database. Old packets are pruned automatically based on `max_packets_retained`.

### Prometheus metrics (`/metrics`)

Optional Prometheus text scrape endpoint for LAN monitoring. **Off by default** — enabling does not change packet capture, relay, or dashboard behaviour.

```yaml
metrics:
  enabled: false
  require_auth: true    # when false, /metrics is open on the LAN (use firewall rules)
```

When `metrics.enabled: true`, Prometheus (or any scraper) can poll:

```text
http://<pi-ip>:8080/metrics
```

Exposed series include packet counts, node totals, RSSI/SNR averages, noise floor, relay stats, per-channel duty estimates (ToA), SX1302 CRC counters, and process uptime. Labels use protocol/channel/reason only — never PSKs, tokens, or node secrets.

**Example `prometheus.yml` scrape job (auth disabled):**

```yaml
scrape_configs:
  - job_name: meshpoint
    scrape_interval: 30s
    static_configs:
      - targets: ["192.168.1.50:8080"]
    metrics_path: /metrics
```

When `require_auth: true`, configure your scraper to send the dashboard session cookie or Bearer JWT (same as other protected API routes).

---

## Dashboard

```yaml
dashboard:
  host: "0.0.0.0"             # listen on all interfaces
  port: 8080
  static_dir: "frontend"
```

Access at `http://<pi-ip>:8080`. Bind to `127.0.0.1` to restrict to local access only.

### RF Environment tab

Open **RF Environment** in the sidebar for a full-page noise-floor sparkline, calibration state, and the latest SX1302 spectral-scan histogram. Data comes from `GET /api/rf/status` (same sources as the sidebar telemetry rail).

- **Live scan** — hardware spectral scan on the tuned channel (`radio.spectral_scan_interval_seconds` > 0 and SX1261/HAL support present)
- **Packet fallback** — rolling minimum of `RSSI − SNR` when scan is disabled or unavailable
- Set `radio.spectral_scan_interval_seconds: 0` in **Configuration → Advanced** to disable hardware scan; the tab shows a clear message and uses packet fallback only

---

## Device Identity

```yaml
device:
  device_name: "My Meshpoint"
  latitude: 40.7128
  longitude: -74.0060
  altitude: 25
```

Set during the setup wizard. The coordinates are used for map placement on the local dashboard and the Meshradar cloud dashboard, and as the reference point for "farthest direct node" distance.

### Updating Location

Three options:

1. **Configuration → GPS** in the dashboard (recommended). Edit lat/lon/alt for `source: static`, or switch to `source: gpsd` to consume live fixes from a USB GPS receiver. See [Location (GPS) source](#location-gps-source) above.

2. Edit `local.yaml` directly (fastest for headless tweaks):

   ```bash
   sudo nano /opt/meshpoint/config/local.yaml
   # change device.latitude / device.longitude / device.altitude
   sudo systemctl restart meshpoint
   ```

3. Re-run the setup wizard and press Enter through steps you want to keep:

   ```bash
   sudo /opt/meshpoint/venv/bin/python -m src.cli setup
   sudo systemctl restart meshpoint
   ```

**Tip**: in Google Maps, right-click any location and click the coordinates at the top of the menu to copy them in decimal format (e.g. `40.7128, -74.0060`).

---

## MQTT Feed

**Configuration → MQTT** supports two independent outgoing connections.
Keep existing settings under `mqtt`. Use `mqtt_secondary` for another broker,
for example a [local Home Assistant feed](MQTT-AND-MESHRADAR.md#two-independent-connections).
The secondary defaults to disabled, with blank credentials, no channels,
no selected outputs and `location_precision: "none"`. It can run by itself.
Native MapReports are available only on the primary connection.

### Privacy per broker

Each broker requires its own `enabled: true` and selected outputs. Both
packet publishing and Home Assistant check the connection's `publish_channels`.
The primary defaults to `LongFast` and `MeshCore`. Other Meshtastic senders
must opt in to MQTT even for a private broker. Unverified channels, packets
from additional receive-only networks and undecrypted traffic are excluded.

Direct messages are always excluded, including decrypted Meshtastic PKI messages,
legacy channel-encrypted direct messages, and MeshCore contact messages. Adding
a channel to the allowlist does not grant permission to publish direct messages.
Missing or unrecognized destinations are also excluded. Local message history
and dashboard access are unchanged by these MQTT restrictions.
Blocks appear in a rate-limited INFO log without message text or node IDs;
runtime MQTT status includes `blocked_destination_count` since service startup.

Each broker applies its own `location_precision` before publishing Meshtastic
protobuf, JSON, MeshCore JSON, and retained Home Assistant state. `approximate`
rounds coordinates to two decimal places and removes altitude and other location
detail; `none` removes location fields and suppresses position-only protobuf
messages. The original packet retains its coordinates for local use.

With Home Assistant discovery enabled, when an eligible position packet has hidden or invalid coordinates, its retained
Home Assistant position topic is cleared, even if `publish_json` is off. Existing
retained positions for nodes that have not sent another eligible position packet
need separate broker cleanup; changing precision cannot recall prior subscriber
copies. Retained state also requires separate cleanup if Home Assistant discovery
has been disabled. The explicitly enabled native MapReport uses its separate
`map_report_position_precision` setting.

This two-gate approach is informed by active community discussion around MQTT privacy, including the need for explicit opt-in controls ([meshtastic/firmware#5507](https://github.com/meshtastic/firmware/issues/5507)), concerns about private channel data leaking via MQTT gateways ([meshtastic/firmware#5404](https://github.com/meshtastic/firmware/issues/5404)), and the broader push for user-controlled MQTT publishing ([meshtastic/firmware#3549](https://github.com/meshtastic/firmware/issues/3549)).

### Basic Setup

```yaml
mqtt:
  enabled: true
  broker: "mqtt.meshtastic.org"
  port: 1883
  username: "meshdev"
  password: "large4cats"
  region: "US"
  publish_channels:
    - "LongFast"
```

This publishes eligible LongFast broadcasts to the community broker. Add
`MeshCore` to this connection's allowlist to include MeshCore broadcasts.

### Configuration Options

```yaml
mqtt:
  enabled: false                 # Gate 1: must be true to publish
  broker: "mqtt.meshtastic.org"  # broker hostname
  port: 1883                     # broker port
  username: "meshdev"            # broker credentials
  password: "large4cats"
  topic_root: "msh"             # MQTT topic prefix
  region: "US"                   # used in topic path
  publish_channels:              # Gate 2: only these channels are published
    - "LongFast"
  publish_packets: true          # false for Home Assistant alone
  publish_json: false            # also mirror Meshtastic packets as JSON
  location_precision: "exact"    # exact | approximate | none
  homeassistant_discovery: false # publish HA auto-discovery configs
  map_reporting_enabled: false   # opt in to the official Meshtastic map
  map_report_interval_seconds: 3600
  map_report_position_precision: 14  # 12..15; 12 is least precise
```

### Transport TLS

Enable **Use TLS (mqtts)** or set `tls_enabled: true` for each TLS broker.
Set the matching port explicitly. The port alone does not select TLS.
If the broker uses a private CA, specify its certificate file with
`tls_ca_cert` in that connection's YAML block. A dashboard save preserves
the file path. A change of broker host, port or TLS setting requires you to
enter the password again or explicitly clear it.

### Location Precision

Control how much location detail leaves the device via MQTT:

| Value | Behavior |
|---|---|
| `exact` | Full GPS coordinates (default) |
| `approximate` | Rounded to ~2 decimal places (about 0.7 mi / 1.1 km; Configuration → MQTT and GPS labels follow Settings → Meshpoint distance units) |
| `none` | Location stripped entirely from MQTT messages |

Full-precision location data is always available on the [Meshradar](https://meshradar.io) dashboard regardless of this setting.

### Official Meshtastic MapReport

Meshpoint can publish its own transmit identity to the official Meshtastic
map. This is independent of forwarding captured packets as an MQTT gateway:
the MapReport uses `transmit.node_id`, `transmit.long_name`, and
`transmit.short_name`, not the separately derived MQTT gateway ID.

```yaml
mqtt:
  enabled: true
  map_reporting_enabled: true
  map_report_interval_seconds: 3600
  map_report_position_precision: 14
```

MapReports are public, unencrypted, MQTT-only packets sent to
`<topic_root>/<region>/2/map/`. They do not consume LoRa airtime. A report is
only sent when `device.latitude`, `device.longitude`, and `transmit.node_id`
are available. The interval cannot be shorter than 3600 seconds; position
precision is limited to 12 through 15 bits, matching Meshtastic firmware.

### Home Assistant Integration

Enable **Home Assistant discovery and state** on your local broker to create
battery, temperature and GPS entities. For sensor updates without a packet
feed, use the following example with your own broker address and credentials.

```yaml
mqtt_secondary:
  enabled: true
  broker: "broker.home.arpa"
  publish_channels: ["LongFast", "MeshCore"]
  publish_packets: false
  homeassistant_discovery: true
  location_precision: "approximate"
```

HA sensors appear as `sensor.meshpoint_<node_id>_battery`, `sensor.meshpoint_<node_id>_temperature`, and `device_tracker.meshpoint_<node_id>`.

### Publishing Private Channels

If you want to publish traffic from a private channel (for example, to feed it into your own HA instance on a local broker), add the channel name to `publish_channels` and point the broker to your local MQTT server:

```yaml
mqtt:
  enabled: true
  broker: "192.168.1.100"        # your local broker
  username: ""
  password: ""
  publish_channels:
    - "LongFast"
    - "MyPrivateChannel"         # explicitly opted in
```

Never add private channel names when publishing to a public broker.

---

## Full Default Config

See [config/default.yaml](../config/default.yaml) for all available settings and their defaults.

---

## Quick Reference: All Sections

A flat overview of every top-level section in `local.yaml`. Use this as a checklist when assembling a custom config.

```yaml
device:                # name, location, firmware version (mostly wizard-managed)
  device_id: null
  device_name: "My Meshpoint"
  firmware_version: "0.6.5"
  latitude: null
  longitude: null
  altitude: null

radio:                 # LoRa physical layer
  region: "US"
  frequency_mhz: 906.875
  spreading_factor: 11
  bandwidth_khz: 250.0
  coding_rate: "4/5"
  sync_word: 0x2B
  preamble_length: 16
  tx_power_dbm: 22
  spectral_scan_interval_seconds: 60   # noise floor sampler; 0 disables

meshtastic:            # Meshtastic protocol settings
  primary_channel_name: "LongFast"
  default_key_b64: "1PG7OiApB1nwvP+rz05pAQ=="
  channel_keys: {}
  decode_timeout_ms: 100

meshcore:              # MeshCore protocol settings
  default_key_b64: null
  channel_keys: {}
  companion_name: null  # Optional. Reapplied when the same companion reconnects.

capture:               # what packet sources to read from
  sources:
    - concentrator
    - meshcore_usb
    # - serial                 # Meshtastic USB node(s); see docs/USB-NODES.md
  # serial:
  #   - serial_port: "/dev/serial/by-path/..."
  #     serial_baud: 115200
  #     label: "mf"
  meshcore_usb:
    auto_detect: true
    serial_port: null          # pin when a second USB radio is attached
    baud_rate: 115200

location:              # GPS / location source
  source: "static"            # static | gpsd | uart
  gpsd_host: "127.0.0.1"
  gpsd_port: 2947
  update_interval_seconds: 5
  min_fix_quality: 1

transmit:              # native messaging TX (Meshtastic via SX1302, MeshCore via USB)
  enabled: false
  node_id: null
  tx_power_dbm: 14
  # max_duty_cycle_percent omitted: auto-derives from radio.region
  long_name: "Meshpoint"
  short_name: "MPNT"
  hop_limit: 3
  position:
    interval_minutes: 15
    coordinate_source: "static"      # static | live
    location_precision: "approximate"  # exact | approximate | none (both sources)
  telemetry:
    interval_minutes: 30
    startup_delay_seconds: 120

relay:                 # experimental: re-broadcast captured packets via USB radio
  enabled: false
  serial_port: "/dev/ttyACM1"
  serial_baud: 115200
  max_relay_per_minute: 20
  burst_size: 5
  min_relay_rssi: -110.0
  max_relay_rssi: -50.0

upstream:              # cloud (Meshradar) connection
  enabled: true
  url: "wss://api.meshradar.io"
  reconnect_interval_seconds: 10
  buffer_max_size: 5000
  auth_token: null     # required at startup, set by setup wizard

mqtt:                  # MQTT publishing (off by default)
  enabled: false
  broker: "mqtt.meshtastic.org"
  port: 1883
  username: "meshdev"
  password: "large4cats"
  topic_root: "msh"
  region: "US"
  publish_packets: true
  publish_channels:
    - "LongFast"
    - "MeshCore"
  publish_json: false
  location_precision: "exact"
  homeassistant_discovery: false
  map_reporting_enabled: false
  map_report_interval_seconds: 3600
  map_report_position_precision: 14

mqtt_secondary:        # independent second broker
  enabled: false
  broker: ""
  username: ""
  password: ""
  publish_channels: []
  publish_packets: false
  homeassistant_discovery: false
  location_precision: "none"

storage:               # local SQLite packet store
  database_path: "data/concentrator.db"
  max_packets_retained: 100000
  cleanup_interval_seconds: 3600

metrics:               # Prometheus /metrics scrape (off by default)
  enabled: false
  require_auth: true

dashboard:             # local web UI
  host: "0.0.0.0"
  port: 8080
  static_dir: "frontend"
```

You only need to put the keys you want to override into `local.yaml`. Every key omitted from `local.yaml` falls back to the value in `config/default.yaml`.
