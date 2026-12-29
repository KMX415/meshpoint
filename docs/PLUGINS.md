# Optional plugins and themes

This guide describes the unreleased `feat/v0.8.0` integration. The stable release remains the recommended installation until regression and hardware testing is complete.

## What the base installation includes

Meshtastic and MeshCore keep their existing capture, messaging, configuration, and firmware pages. Plugin and theme managers are available in Settings for administrators. An empty plugin installation performs no optional downloads, starts no extra receiver, and adds no optional Python packages to the core environment.

The official catalog is maintained in [KMX415/meshpoint-plugins](https://github.com/KMX415/meshpoint-plugins). This repository's `apps/` directory is a compatibility snapshot for existing source pins and core regression tests. New plugin changes belong in the dedicated repository. Meshpoint discovers installed apps only in `plugins/apps/` beside the configured database, normally `data/plugins/apps/`. Cloning either repository does not enable its catalog modules.

## Choose modules

| Module | Purpose | Required native commands | Status |
| --- | --- | --- | --- |
| RTL-SDR | Host page for optional receiver tabs | None for the page itself | Integrated, hardware signoff pending |
| Radio | FM, AM and SSB audio; optional RDS | `rtl_fm`, `ffmpeg`; `redsea` for RDS | Integrated, hardware signoff pending |
| DAB+ | Digital radio multiplex browsing and audio | `welle-cli`, `curl` | Integrated, hardware signoff pending |
| ACARS | Aircraft VHF data messages | `acarsdec` with its native libraries | Integrated, hardware signoff pending |
| ADS-B | Aircraft position messages | `dump1090` | Integrated, hardware signoff pending |
| RTL433 | Compatible sensors and telemetry | `rtl_433` | Integrated, hardware signoff pending |
| P2000 | FLEX pager reception | `rtl_fm`, `multimon-ng` | Integrated, hardware signoff pending |
| Pagers / POCSAG | POCSAG pager reception | `rtl_fm`, `multimon-ng` | Integrated, hardware signoff pending |
| Reticulum / LXMF | Messaging, contacts, NomadNet pages, propagation and telemetry | Install verified optional libraries from the manager | Integrated; physical two-RNode LXMF test passed; recovery/interoperability signoff pending |
| P25 | OP25-based voice/trunking adapter | `meshpoint-op25`, `ffmpeg`, separate OP25/GNU Radio setup | Experimental; native, UI and hardware validation pending |
| DAPNET | Dedicated serial capture and packet history | Optional receiver firmware and pipeline integration required | Not yet in the installable catalog |

An RTL-SDR receiver is separate hardware from the Meshtastic or MeshCore USB nodes. The receive plugins share one SDR reservation: stop the active receiver before starting another. Switching tabs does not stop a recording or retune the receiver. Multiple simultaneous SDR devices are not yet supported by this reservation model.

## Install and enable

Source downloads are locked by default, including on upgrades without an explicit
opt-in. As an administrator, open **Settings > Plugins > Manage sources** and
check **Allow plugin downloads**. The permission saves immediately and survives
restarts; no YAML editing or restart is needed to change it. With it off, catalog
browsing and installed-module management remain available, but source addition,
revision changes, installation and updates (including theme installs) are denied.
The separate reviewed Reticulum dependency recipe remains available.
Uncheck **Allow plugin downloads** to lock downloads again. Existing plugins keep
their settings. A download already in progress finishes before the change saves.

This controls the source API, not all administrator capabilities. Backup restore
can replace configuration and plugin files, and enabled plugins run trusted code.
Only restore trusted archives and review these opt-ins after a restore.

The store has searchable module cards, categories, hardware requirements and
installation states. A preview card is not proof that a published source or
native decoder is available. Use the source catalog and installed inventory to
confirm what is actually downloaded and enabled. Optional pages require an
administrator; [public summaries](DASHBOARD-ACCESS.md) do not expose them.

1. Open **Settings > Plugins** as an administrator. In **Manage sources**, check **Allow plugin downloads**.
2. Pick **Meshpoint Official (release candidate)**, **Einstein Experimental**, or **Custom repository**. Review the repository and revision, confirm trust and select **Add source**. Listing a source does not certify every plugin. Adding a source resolves the branch, tag, or commit to a fixed commit. No background update follows subsequent branch changes.
3. Browse the source and install only the desired items. Installation downloads and validates code; it does not enable it or install dependencies.
4. Install and enable the **RTL-SDR** host before enabling one of its receiver modules.
5. Install the module's native tools on the device. Refresh the plugin list to see missing command checks.
6. Check **Enabled** on the installed module and restart Meshpoint using the existing restart controls. Reload the dashboard to load its page.
7. Open the optional page, review its receiver settings, and press **Start**. Enablement alone leaves a receiver idle.

The official RC catalog is at `https://github.com/KMX415/meshpoint-plugins`, revision `main`. Its protected branch requires independent review and compatibility checks. The catalog still targets Meshpoint v0.8.0 RC; individual modules retain the validation status listed above. Catalog source code is trusted application code, with access to the Meshpoint process when enabled; it is not sandboxed.

Existing sources pointing to `https://github.com/KMX415/meshpoint` remain valid and are labelled **Meshpoint legacy catalog**. This migration does not rewrite their pins or the source of any installed plugin. The compatibility snapshot remains on `feat/v0.8.0`; add the official repository for new development and updates. Before explicitly switching an installed plugin to the official source, back up its configuration and data and follow the disable/restart/uninstall/reinstall steps below.

Einstein's independent catalog for experimental and additional plugins is at `https://github.com/javastraat/meshpoint-plugins`,
revision `main`. Selecting this source is separate from trusting the official catalog. Cards show the source responsible for updates and support. If
several sources offer the same plugin, its **Download source** picker chooses the
version to install. Installed plugins default to their original source, which is
retained for updates. To switch an installed plugin to another source, disable
it, restart, uninstall it, and install from the chosen source. Settings are retained.

## Dependency setup

A plugin may declare `requires = "plugin-name"` when it needs another plugin's
service or data. Use either `requires` or `[hook].host`, not both. Settings checks
the dependency chain before enabling; disabling a host also disables its enabled
dependents and reports them. Startup loads dependencies first and skips dependents
whose host cannot load. Missing dependencies and cycles are reported explicitly.

Reticulum supplies starting profiles for all six Meshpoint region labels,
with explicit frequency selection required for unknown regions. Saved radio
settings are preserved. See [Reticulum regions](RETICULUM-REGIONS.md).

The manager reports missing command names without executing the commands. A successful command check means the executable exists, not that USB access or reception has passed a hardware test.

Install native dependencies using the device's package manager or the tool's documented build procedure. Package names and availability depend on the device OS. Tools such as ACARS decoders and DAB receivers may require a source build; build and device validation remain part of RC testing. RDS is optional for Radio and should not block ordinary audio reception.

The dashboard does not run downloaded setup scripts as root, grant plugins sudo access, change USB permissions, or install Python packages into the base environment. Privileged one-click native dependency setup is not implemented. Reticulum has a reviewed, unprivileged library recipe: **Install Reticulum dependencies** downloads checksum-pinned RNS and LXMF wheels and extracts only their package trees into `data/plugins/environments/reticulum-v1/`. It runs no setup script or pip dependency upgrade.

Reticulum runs in its own worker process with a managed, unprivileged daemon. The parent communicates over private pipes; there is no extra HTTP listener or systemd unit. A worker or daemon failure leaves core Meshpoint capture running. RF, backbone, automatic LAN discovery, hosting, propagation and telemetry are off by default. Enable the specific interfaces and features you want, save, then restart Meshpoint. See the [Reticulum guide](../apps/reticulum/README.md).

## Updates and removal

Disable an app and restart Meshpoint before updating or uninstalling it. A loaded app cannot be safely unloaded from Python or have its mounted routes removed during a request.

Updating a source revision changes the catalog pin only. It does not update installed apps. Browse the pinned catalog and select **Update** for the individual disabled app. Updates must use the original source. The old code is restored if replacement or configuration persistence fails; the updated app remains disabled until explicitly enabled again.

Uninstall removes the installed app code. Configuration and separately stored captured data remain. Native tools are retained because several modules may share them. Data saved inside an app's own code directory is removed with that directory; plugin authors must store persistent data separately.

## Themes

**Settings > Themes** includes the existing Dark, High Contrast and Sunlight palettes, a custom palette editor, and a device default selector. The browser's saved choice takes precedence over the device default. Themes change presentation and need no radio hardware or native dependencies.

Custom themes can be saved or installed from a catalog. Reload after adding or editing a theme so its stylesheet is loaded. Built-in themes cannot be removed. Theme CSS must be local: external imports and asset URLs are rejected.

## Plugin authors

Each app has `plugin.toml`, an API version, declared capabilities, and an optional `backend/__init__.py` registration function. This integration supports authenticated HTTP routes, services, idle listeners, sidebar pages, page hooks, and topbar chips. Capture and protocol registration are still pending.

Frontend scripts and styles must be declared in the manifest. Only successfully loaded plugins expose these files through the authenticated asset endpoint. Backend files, setup files, and undeclared assets are not served. Optional pages currently require an administrator session.

Use `[deps].executables` for command availability checks and `[deps].apt` to describe package requirements. Neither field executes an installer. Keep dependencies optional, keep persistent data outside the installed code directory, and make listener construction side-effect free. Hardware opens only from an explicit Start action. Stop must tolerate an idle or partially initialized listener.

Receiver packages and page registries are adapted from Einstein PD2EMC's `javastraat/meshpoint` work at `b18d6742de6c4cf7fb2e743c690400bea5790a9f`. Source attribution is retained for the eventual port commits.


### Private plugin state and restore detection

In `register(reg)`, an app that needs device-local state can read two properties.

- `reg.private_state_dir` is a writable `Path` for the manifest name under
  `/var/lib/meshpoint-private/plugins/`. Meshpoint creates the directory with
  mode `0700` on first access. It survives updates, disablement, removal and
  reinstallation under the same name. Keep sensitive files here with mode
  `0600`. Never hard-link them or copy them into configuration, logs or data.
- `reg.restore_generation` is an opaque string shared by the installation.
  Save it with the private state and compare it before using that state.
  It stays stable across restarts and upgrades. Each restore commits a new
  random value before applying any live files. An interrupted apply counts,
  even if the app was disabled. Validation and upload alone have no effect.

For example, an app with replay protection should keep the identity, counters
and generation together. If the recorded generation differs, or an existing
identity lacks trustworthy counters, block incoming and outgoing sessions
until an administrator creates a fresh identity and re-pairs. Never mark an
old identity current just by replacing its generation. Public contacts can
remain in ordinary backups but need their trust re-established. The plugin
owns this policy and its file format.

The Linux installer and dashboard updater provision the root-owned marker.
After a source-only update, run the installer before using this feature.
If the host cannot provide safe storage, accessing either property raises
and registration can fail without affecting unrelated plugins. Older hosts
lack these properties. Keep sensitive features disabled on those hosts.

All enabled plugins share the Meshpoint account. This separation protects
against routine backup and restore, without isolating mutually untrusted
code. Restoring an entire disk image rolls back the marker too.

### Optional Meshtastic PRIVATE_APP transport

An enabled plugin declaring `service` can register a receiver in `register(reg)`.
This is a narrow binary interface for the native gateway concentrator. It
does not install a messaging plugin or require its libraries. A service
without a registered receiver gets no private radio handle. All HTTP routes
of a plugin registering a receiver require administrator access.

```python
def register(reg):
    def receive(payload, *, from_id, to_id, channel, packet_id, rssi, snr):
        # Enqueue work in the plugin. Keep the event loop responsive.
        inbox.put_nowait((from_id, channel, payload))

    reg.add_payload_handler(256, b"Q", receive)
    reg.add_service("example", lambda ctx: MyService(ctx.private_app))
```

Use a nonempty bytes prefix specific to your protocol. The prefix is part
of the payload. Overlapping prefixes on one channel conflict. The service
gets `None` if the radio, local identity or channel is unavailable. The
handle activates only after successful startup. Disabling the plugin
revokes it immediately. Check the plugin inventory and restart Meshpoint
after changing the bound channel, identity or radio, including a concentrator
restart. Old handles cannot follow a replacement receiver.

The default is the primary channel (slot 0). Secondary channels require both
the number and the exact local name in the plugin's settings. For example,
`channel: 1` and `channel_name: Example` must still agree after slots are
reordered. An optional name also pins the primary. A missing, ambiguous
or invalid key never falls back to another slot.

Only directed frames for this gateway on the active main RF network and
the bound PSK slot reach the handler. Serial, meshtasticd, MQTT, PKI,
broadcasts, self echoes and additional receive-only networks are excluded.
IDs are eight hexadecimal digits. Signal readings can be absent. A matching
channel and prefix do not prove peer identity. Authenticate messages and
apply replay and restore checks inside the plugin before acting on frames.
Callbacks may be synchronous or async. They run in order with room for
32 waiting frames. Duplicate source and packet IDs are filtered for up to
two minutes (256 entries). Keep callbacks short and handle dropped frames.

Meshpoint excludes decoded port 256 traffic from shared packet history,
dashboard notifications, MQTT and upstream reporting even if no app handles
the frame. Nonlocal traffic remains subject to existing relay policy.
Keep private data out of plugin logs and shared settings.

Use the handle on both sides of a multi-frame exchange.

- `radio.node_id` identifies the local gateway.
- `radio.remaining_budget_ms()` returns a thread-safe snapshot of the
  native rolling budget, or zero when TX is unavailable. Check this before
  starting **and** answering a session. Estimate the local cost including
  retries. A read reserves no airtime. Other traffic and limit edits can
  change the answer.
- `await radio.send(payload, dest=peer_id, channel=slot, hop_limit=None)`
  accepts 1–200 bytes including the registered prefix and a unicast
  destination. Pass the configured slot explicitly. Omitting the hop
  limit uses the gateway's setting. A plugin can lower it. Each frame
  shares normal TX arbitration and gets a final live permission and
  budget check immediately before submission.
- `result.status` is `rejected` before submission, `completed` after local
  radio completion, or `uncertain` if completion could not be established
  after submission. Only `completed` sets `result.success`. Start local
  retry timing there. Use protocol acknowledgments for peer delivery.
  Uncertain sends consume the same duty budget as completed sends.
  Use the returned `airtime_ms` for accounting. It includes Meshpoint's
  correction for affected SF11 and SF12 HAL estimates.
  Cancelling an await cannot recall an already submitted packet.

## Receiver regions and local channels

Radio starts with manual tuning. The Netherlands preset library is optional,
explicitly selected, and contains examples to verify locally. Existing favorites
are retained. FM audio correction starts at 75 microseconds for US and 50 for
EU_868; other regions require an explicit selection. A saved `plugins.radio.deemphasis_us`
overrides that starting value. The selected value applies to both FM audio paths.
See [ITU-R BS.450](https://www.itu.int/rec/R-REC-BS.450-4-201910-I/en).

Pagers, POCSAG, RTL433 and ACARS do not assume a local channel. Enter receive
frequencies on their pages before starting. Stop before changing frequency.
Selections remain for the running Meshpoint session; they do not automatically
write device configuration. For a persistent default, the first three accept
`plugins.<module>.frequency_mhz`; ACARS preserves `plugins.acars.freqs`.
ACARS accepts one to eight VHF channels; usable simultaneous channel spacing
also depends on the decoder and receiver. Invalid settings are rejected.

P2000 is specifically the Netherlands FLEX service at 169.65 MHz. DAB/DAB+
currently supports Band III only, and requires locally available broadcasts.
ADS-B remains a 1090 MHz receiver. None of these receiver choices change the
Meshpoint mesh radios or Reticulum RF settings.

P25 has a local draft adapter and catalog entry; it is not a release-ready receiver.
[OP25](https://github.com/boatbod/op25/blob/master/README.md) is the candidate
for Phase I/II voice and trunk tracking. Initial scope is unencrypted voice,
talkgroup selection and explicit system/control-channel setup. Native dependency
installation, SDR ownership, audio integration and Pi performance need validation.

See the [P25 candidate README](../apps/p25/README.md) for the current contract
and outstanding work. DAPNET capture/protocol integration remains pending.
Flock camera detection was discussed but is not an implemented catalog feature.

## Backup and recovery

Disable apps and restart before taking a consistent backup of their separate
databases. The main database has live-snapshot handling; optional databases do
not. Retain plugin configuration, source pins, custom themes and Reticulum
identity/data, and record the native tools installed outside Meshpoint's data
directory. See [backup and restore](CONFIGURATION.md#backup-and-restore).
Restoring an archive can restore enabled app flags and public-view policy;
review both before returning the device to normal use.
