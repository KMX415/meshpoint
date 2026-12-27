# WisMesh Node (RAK6421 HAT)

Experimental **Meshpoint Node** support for the [RAK6421 WisMesh Pi HAT](https://store.rakwireless.com/products/meshtastic-raspberry-pi-hat-rak6421) and compatible WisBlock LoRa modules. This path uses **meshtasticd** (Portduino) for RF instead of an SX1302/SX1303 concentrator.

**Experimental.** This guide applies to revisions containing `scripts/upgrade_platform.py`. The original `feat/wismesh-hat` branch predates the upgrade safeguards.

**Do not use on gateway hardware.** RAK Hotspot V2, SenseCap M1, Syncrobit Chameleon, and DIY RAK2287 builds must stay on **Stable (main)**. The Node platform skips the concentrator HAL and replaces it with meshtasticd.

---

## Gateway vs Node

| | Gateway (Stable) | Node (Experimental) |
|---|---|---|
| **Hardware** | SX1302/SX1303 concentrator (8-channel) | RAK6421 WisMesh Pi HAT + WisBlock module |
| **RF owner** | Meshpoint HAL (`libloragw`) | **meshtasticd** |
| **Install** | `./scripts/install.sh` | `./scripts/install.sh --platform node` |
| **Native 8-channel RX** | Yes | No (single-radio via meshtasticd) |
| **Dashboard** | Full gateway UI | Same dashboard; RF path differs |

---

## Requirements

- Raspberry Pi 4 (64-bit Raspberry Pi OS Lite)
- **RAK6421 WisMesh Pi HAT** with a LoRa WisBlock module seated in **slot 1** (default install path)
- Network access for the meshtasticd package repo (installed by `install.sh`)
- A [Meshradar](https://meshradar.io) API key if you want cloud upstream (optional)

---

## Supported WisBlock modules

Meshpoint's Node installer configures **meshtasticd** with the preset for **slot 1** on the RAK6421 HAT. Pick a module that matches a preset in `/etc/meshtasticd/available.d/` on your Pi.

| Module | LoRa radio | Default preset (slot 1) | Status |
|--------|------------|---------------------------|--------|
| **RAK13300** | SX1262 (standard) | `lora-RAK6421-13300-slot1.yaml` | Validated on `feat/wismesh-hat` |
| **RAK13302** | SX1262 (high power) | `lora-RAK6421-13302-slot1.yaml` | Supported when that preset ships in your meshtasticd package |

Fresh installations default to **`lora-RAK6421-13302-slot1.yaml`**. Choose the matching module and slot with `MESHTASTICD_PRESET` when provisioning a new radio. Upgrades keep the installed daemon profile, even when it differs from this default.

If meshtasticd logs `Unable to find config for 6421 Pi Hat`, the preset file is missing from `/etc/meshtasticd/config.d/`:

```bash
ls /etc/meshtasticd/available.d/lora-RAK6421-*
sudo cp /etc/meshtasticd/available.d/lora-RAK6421-13300-slot1.yaml /etc/meshtasticd/config.d/
sudo systemctl restart meshtasticd meshpoint
```

Other WisBlock LoRa modules may work if meshtasticd publishes a matching `lora-RAK6421-*.yaml` preset, but only **RAK13300** has been hardware-validated on this branch so far. Open an issue if you test another SKU.

---

## Upgrade an existing WisMesh node

1. Make a restorable backup of the installation, service unit, Meshpoint configuration and database, `/etc/meshtasticd` and `/var/lib/meshtasticd`. Keep radio identity and channel keys private. A Git reset alone cannot restore this state.
2. Verify `device.platform: node` and `capture.sources: [meshtasticd]`. Record the current module, slot, region, modem settings, channels and transmit settings through the connected bridge. Resolve any radio read errors before proceeding.
3. For the first move from a legacy checkout, use a reviewed revision containing the upgrade helper. The old dashboard cannot check the target. Keep meshtasticd running and avoid stopping Meshpoint while a gateway unit with a concentrator stop hook is loaded. After staging the intended revision, run its application finisher from `/opt/meshpoint` with `sudo bash scripts/apply_finish.sh`. It refreshes dependencies, checks the loaded unit and restarts Meshpoint on success. Do not rerun setup.
4. Verify that the bridge reconnects with the same radio settings and the dashboard map loads. If migration fails, inspect the unit and any overrides before attempting a restart. Recover from the backup if necessary.

For later upgrades, **Settings → Updates** checks the target revision for the platform helper before switching. This also applies to dashboard rollback. The legacy remote update command pulls `main` without that check and is unavailable on WisMesh.

The bridge leaves existing radio settings alone at startup and reconnect. Only fresh provisioning authorizes a one-time initialization of a local radio with an unset region. Use the explicit radio controls for subsequent edits.

---

## Fresh installation

From a checkout containing the upgrade helper, run the following on a new WisMesh installation.

```bash
cd /opt/meshpoint
sudo ./scripts/install.sh --platform node
sudo meshpoint setup
sudo systemctl restart meshtasticd meshpoint
```

The setup wizard writes `device.platform: node` and `capture.sources: [meshtasticd]`.

---

## Verify

```bash
systemctl status meshtasticd meshpoint
ss -tn state established '( sport = :4403 or dport = :4403 )'
journalctl -u meshpoint -n 50 --no-pager | grep -E 'bridge connected|>> PKT|DM identity'
```

Healthy signs:

- `meshtasticd bridge connected to 127.0.0.1:4403`
- `Meshtastic DM identity:` listing meshtasticd's live node id
- OTA `>> PKT` lines continue under load (not only at boot)

Optional CLI probe (**stop Meshpoint first**; meshtasticd allows only one Phone API client):

```bash
sudo systemctl stop meshpoint
/opt/meshpoint/venv/bin/meshtastic --host localhost:4403 --info
sudo systemctl start meshpoint
```

---

## Operator rules

- **meshtasticd owns RF identity.** Meshpoint does not broadcast NodeInfo on the Node platform; meshtasticd advertises the HAT's node id.
- **PKI / mesh participant is gateway-only.** v0.7.6 PKI keypairs, inbound traceroute/telemetry replies, and periodic telemetry/position broadcasts run on SX1302 gateway installs only. Node platform skips them; meshtasticd handles crypto and on-mesh responses. When merging `main` into this branch, follow `docs/plans/wismesh-branch-merge.md` and run `tests/test_node_platform_invariants.py`.
- **Do not run** `meshtastic --host localhost:4403` while Meshpoint is running (steals the single client slot).
- **Restart order:** `meshtasticd` first, then `meshpoint`.
- **Direct messages** target meshtasticd's node id (derived from the HAT MAC), which may differ from `transmit.node_id` in `local.yaml`. Meshpoint routes DMs to both ids when they differ. Prefer removing a stale pinned `transmit.node_id` on Node installs unless you need it for upstream identity.

---

## Return to gateway mode

After replacing the HAT with a concentrator, follow [Switch Node back to Gateway](MIGRATE-GATEWAY-TO-NODE.md#switch-node-back-to-gateway). Changing release channels alone does not convert the radio configuration.

---

## Feedback

This track is early. Open an issue on [GitHub](https://github.com/KMX415/meshpoint/issues) with hardware model, branch SHA, and `journalctl -u meshpoint -u meshtasticd` excerpts (redact API keys and channel PSKs).
