# Bobcat Miner 300 G285 installation and verification

Use this guide for the **G285** with an RK3566 host and onboard SX1302.
It needs manual setup. The [G295 guide](BOBCAT-300.md) uses SPI5 and GPIO 147.
**Never apply the G295 overlay, SPI aliases or power hook to a G285.**

On a working installation, keep your existing setup. On a new one, choose
the SPI configuration and the power hook **separately**. Two images named
`BobcatArmbian285.img.xz` shipped under the same release label. On one, the
kernel powers the radio. On the other, the service switches the power.

| Check on the running G285 | Service hook |
| --- | --- |
| SPI1 is working and the kernel holds both power rails on | [A. Pulse GPIO 149 only](#a-kernel-owns-both-power-lines) |
| SPI1 is working and GPIO 125 and 122 are confirmed userspace power switches | [B. Cycle power and reset](#b-userspace-controls-both-power-lines) |
| SPI pins conflict, a GPIO has an unexpected owner or the wiring is unknown | Stop and identify the active device tree before installing either hook. |

- [Identify the image and inspect the running board](#1-identify-the-image-and-board)
- [Check SPI1](#2-check-spi1)
- [Configure Meshpoint](#3-configure-meshpoint)
- [Choose one service hook](#4-choose-one-service-hook)
- [Verify the installation](#5-verify-the-installation)
- [Hardware results and limits](#hardware-results-and-limits)

## 1. Identify the image and board

For a fresh install, use Ethernet and a 16 GB or larger microSD card.
Connect the correct antenna before powering the unit. Download the **G285 SD**
image from [sicXnull/Bobcat-Armbian 1.0](https://github.com/sicXnull/Bobcat-Armbian/releases/tag/1.0).
Check the compressed file against the publisher's digest before writing it
with an SD imaging tool. Follow the [G280/G285 SD boot instructions](https://github.com/sicXnull/Bobcat-Armbian).
Leave the original eMMC untouched. Do not run the 29X eMMC flasher.

```bash
sha256sum BobcatArmbian285.img.xz
```

| Report | SHA-256 of the compressed image |
| --- | --- |
| December 2026 asset, [@jrbecart's checksums](https://github.com/KMX415/meshpoint/issues/137#issuecomment-7932760201) | `7ea2802c02a0b8c79228dcbcc9a72810847d6daf656ab4a6c1a035aa9e941202` |
| October 2026 image, [@giukio's #165](https://github.com/KMX415/meshpoint/pull/165) (historical reference) | `a75f1ca460f982ad435aa7fd8d94cb24192a64bdf855fc5610a0eb9f82195270` |

Both image-specific reports used kernel `6.18.4-current-rockchip64`. The boot file
`/boot/dtb/rockchip/rk3566-bobcat.dtb` on @jrbecart's board had SHA-256
`c8acf46975ae6e8e4b1de65101953e87f0aefee2347c0ca0c016653ee0b1c9fb`.
A filename or kernel version alone cannot identify the running device tree.

On first login, secure the Armbian account and confirm the board booted from
the card. On an existing install, save a copy of the card, configuration,
data, boot files and service overrides before making changes. Inspect the
effective unit with `sudo systemctl cat meshpoint` and stop Meshpoint before
changing the radio or boot configuration.

```bash
findmnt -no SOURCE /
tr -d '\0' < /proc/device-tree/model
echo
uname -r
sha256sum /boot/dtb/rockchip/rk3566-bobcat.dtb
grep -E 'fdtfile|\.dtb' /boot/boot.cmd /boot/armbianEnv.txt
ls -l /dev/spidev*
sudo cat /sys/kernel/debug/gpio
```

Use the [image maintainer's package holds](https://github.com/sicXnull/Bobcat-Armbian)
before upgrading packages. A kernel change from 6.18.4 to 6.18.10 prevented
boot on the reported 285EU. Verify the package names on your system first.

```bash
sudo apt-mark hold linux-image-current-rockchip64 linux-dtb-current-rockchip64 \
  linux-u-boot-bobcat-29x-current
apt-mark showhold
sudo apt update
sudo apt install -y git device-tree-compiler
```

Avoid a distribution upgrade. Review held packages and security updates
against board support before changing the kernel, DTB or bootloader.

## 2. Check SPI1

Inspect the **running** tree. The following commands only read it. If GPIO
debug information is unavailable, inspect the line consumers with `gpioinfo`
and map chip offsets to the Linux sysfs numbers before selecting a hook.

```bash
sudo dtc -I fs -O dts /proc/device-tree | less
readlink -f /sys/class/spidev/spidev1.0/device
```

Look for `spi@fe620000` (SPI1), `spi-gpio`, regulator nodes, their GPIOs and
their status. A missing `status` property can mean the node is enabled.
Choose the matching case below. If the board or wiring differs, stop and
identify it before editing the tree.

| What you find | What to do |
| --- | --- |
| Hardware SPI1 already provides `/dev/spidev1.0` and no other controller claims its pins | Keep the current DTB and overlays. Continue to step 3. |
| SPI1 is absent, pins are free and the image supports the `spi1` overlay | [@banshee1971's #137](https://github.com/KMX415/meshpoint/issues/137) used `spi1`. Add it to the existing `overlays=` list in `/boot/armbianEnv.txt`, preserving other entries. Reboot and verify the hardware device. |
| The older 285EU tree enables both hardware SPI1 and a competing `spi-gpio` on the same pins | Follow the conditional repair below. Adding another overlay will not resolve a pin conflict. |

### Older 285EU tree only

[@giukio](https://github.com/KMX415/meshpoint/pull/165) found that the boot
script loaded `rk3566-bobcat.dtb` regardless of `fdtfile`. The tree exposed
both `spidev1.0` and `spidev4.0` and the chip read `0x00`. A second SPI
device alone does not establish a conflict.

**Skip these edits on the regulator-powered image.** Proceed only if the
actual boot script, live tree and on-disk blob match the older layout,
including the conflicting `/spi-gpio` and unused `/lora-3v3-regulator` on
GPIO **121**. Confirm GPIOs **125 and 122** are the userspace-controlled
power lines. Never disable a regulator that supplies the radio. If unsure,
stop here. Keep a recovery copy of the boot partition off the card.

```bash
(
  set -eu
  dtb=/boot/dtb/rockchip/rk3566-bobcat.dtb
  test ! -e "$dtb.g285-backup"
  test ! -e "$dtb.g285-new"
  sudo cp -a "$dtb" "$dtb.g285-backup"
  sudo cp -a "$dtb" "$dtb.g285-new"
  for node in /spi-gpio /lora-3v3-regulator; do
    sudo fdtget -p "$dtb.g285-new" "$node" >/dev/null
    sudo fdtput -t s "$dtb.g285-new" "$node" status disabled
    test "$(sudo fdtget -t s "$dtb.g285-new" "$node" status)" = disabled
  done
  sudo mv "$dtb.g285-new" "$dtb"
  sync
)
```

Only after successful verification, reboot and repeat the read-only checks.
Expect `Bobcat 285`, no competing controller and working hardware SPI1.
If boot fails, power off and restore `rk3566-bobcat.dtb.g285-backup` to
`rk3566-bobcat.dtb` on the card from another computer. Leave eMMC alone.

## 3. Configure Meshpoint

For **fresh installs only**, clone the release candidate and inspect the
installer. Skip the full OS upgrade by commenting out the single
`apt-get upgrade -y -qq` line in the fresh-install branch of `scripts/install.sh`.
Keep the package index update and dependency installation. Run the gateway
installer only after checking that change.

```bash
sudo git clone --branch feat/v0.8.1 https://github.com/KMX415/meshpoint.git /opt/meshpoint
cd /opt/meshpoint
sudo nano scripts/install.sh
sudo git diff -- scripts/install.sh
```

```bash
sudo bash /opt/meshpoint/scripts/install.sh --platform gateway
sudo systemctl disable --now meshpoint
sudo meshpoint setup
```

Decline the wizard's reboot prompt until the drop-in is ready. Enter your
own [activation key](https://meshradar.io) in the wizard and choose the region
for your radio and local network. The RC wizard scans `/dev/spidev0.*`, so
it can report no concentrator on SPI1. If setup stops with a probe error,
resolve it before continuing.

Edit `/opt/meshpoint/config/local.yaml` and merge these fields into the
existing sections. Include `concentrator` once in `capture.sources` and
keep any other intended sources. Preserve channel keys, identity, radio
settings and credentials. Keep TX and
relay off during bring-up. The original #165 installation used a
`/dev/spidev0.0` symlink. The RC accepts the real SPI1 path directly as in
#137. Avoid creating an alias over an existing device.

```yaml
capture:
  sources: [concentrator]
  concentrator_spi_device: /dev/spidev1.0
transmit:
  enabled: false
relay:
  enabled: false
```

## 4. Choose one service hook

**Check power ownership before editing systemd.** These are Linux sysfs GPIO
numbers. Check the running tree and GPIO consumers again after any boot change.
Both paths require an active-high reset on GPIO 149 that can be driven
through the sysfs GPIO interface. Stop if reset is reserved by a driver or ownership is
unclear. Each block replaces the Pi reset hooks and restores the RC unit's
sudoers and configuration/data preparation.

```bash
sudo usermod -aG dialout meshpoint
sudo systemctl cat meshpoint
sudo systemctl edit meshpoint
```

Save **one complete block**. Consolidate any existing board hooks from other
drop-ins, preserving unrelated settings. A later drop-in can append a second
reset sequence. Setting `RESET_GPIO=149` alone cannot perform this sequence.

### A. Kernel owns both power lines

Use this when the live tree and GPIO consumers show always-on regulators
`lora_3v3` and `lora_enable` on GPIO 125 and 122 (`lora-power` and
`lora-enable`). [@jrbecart's reset-only hook](https://github.com/KMX415/meshpoint/issues/137#issuecomment-7792924038)
leaves both lines alone, including on shutdown. An export returning
`EBUSY` is a reason to check ownership. Ignoring the error and then writing
the missing `direction` files can prevent the service from starting.

```ini
[Service]
ExecStartPre=
ExecStartPre=+/bin/bash -c "cp /opt/meshpoint/config/sudoers-meshpoint /etc/sudoers.d/meshpoint && chmod 440 /etc/sudoers.d/meshpoint"
ExecStartPre=+/bin/chown -R meshpoint:meshpoint /opt/meshpoint/config
ExecStartPre=+/bin/chown -R meshpoint:meshpoint /opt/meshpoint/data
ExecStartPre=+/bin/sh -c 'chown root:dialout /dev/spidev1.0 && chmod 660 /dev/spidev1.0'
# 125/122 are DT always-on regulators (already high) -> only pulse SX1302 reset (149, active high)
ExecStartPre=+/bin/sh -c '[ -d /sys/class/gpio/gpio149 ] || echo 149 > /sys/class/gpio/export'
ExecStartPre=+/bin/sleep 0.2
ExecStartPre=+/bin/sh -c 'echo out > /sys/class/gpio/gpio149/direction'
ExecStartPre=+/bin/sh -c 'echo 1 > /sys/class/gpio/gpio149/value'
ExecStartPre=+/bin/sleep 0.1
ExecStartPre=+/bin/sh -c 'echo 0 > /sys/class/gpio/gpio149/value'
ExecStartPre=+/bin/sleep 0.1
ExecStartPre=+/bin/sh -c 'echo in > /sys/class/gpio/gpio149/direction'
ExecStartPre=+/bin/sleep 0.5
ExecStopPost=
ExecStopPost=+/bin/sh -c 'echo out > /sys/class/gpio/gpio149/direction 2>/dev/null; echo 1 > /sys/class/gpio/gpio149/value 2>/dev/null || true'
```

### B. Userspace controls both power lines

Use this only when you have confirmed 125 and 122 are the power switches
and both are available to userspace. This follows @banshee1971's #137
power cycle and reset timing. It limits permission changes to SPI1.0 and
stops on a failed export. On shutdown, assert reset **before** cutting
power, as [@giukio recommended](https://github.com/KMX415/meshpoint/pull/165#issuecomment-6465688483).
If either line is driver-owned, do not use this block.

```ini
[Service]
ExecStartPre=
ExecStartPre=+/bin/bash -c "cp /opt/meshpoint/config/sudoers-meshpoint /etc/sudoers.d/meshpoint && chmod 440 /etc/sudoers.d/meshpoint"
ExecStartPre=+/bin/chown -R meshpoint:meshpoint /opt/meshpoint/config
ExecStartPre=+/bin/chown -R meshpoint:meshpoint /opt/meshpoint/data
ExecStartPre=+/bin/sh -c 'chown root:dialout /dev/spidev1.0 && chmod 660 /dev/spidev1.0'

# Power enables, before reset
ExecStartPre=+/bin/sh -c '[ -d /sys/class/gpio/gpio125 ] || echo 125 > /sys/class/gpio/export'
ExecStartPre=+/bin/sh -c '[ -d /sys/class/gpio/gpio122 ] || echo 122 > /sys/class/gpio/export'
ExecStartPre=+/bin/sleep 0.2
ExecStartPre=+/bin/sh -c 'echo out > /sys/class/gpio/gpio125/direction'
ExecStartPre=+/bin/sh -c 'echo out > /sys/class/gpio/gpio122/direction'
ExecStartPre=+/bin/sh -c 'echo 0 > /sys/class/gpio/gpio125/value'
ExecStartPre=+/bin/sh -c 'echo 0 > /sys/class/gpio/gpio122/value'
ExecStartPre=+/bin/sleep 1
ExecStartPre=+/bin/sh -c 'echo 1 > /sys/class/gpio/gpio125/value'
ExecStartPre=+/bin/sh -c 'echo 1 > /sys/class/gpio/gpio122/value'

# SX1302 reset, then release the GPIO to input
ExecStartPre=+/bin/sh -c '[ -d /sys/class/gpio/gpio149 ] || echo 149 > /sys/class/gpio/export'
ExecStartPre=+/bin/sleep 0.1
ExecStartPre=+/bin/sh -c 'echo out > /sys/class/gpio/gpio149/direction'
ExecStartPre=+/bin/sleep 0.1
ExecStartPre=+/bin/sh -c 'echo 1 > /sys/class/gpio/gpio149/value'
ExecStartPre=+/bin/sleep 0.1
ExecStartPre=+/bin/sh -c 'echo 0 > /sys/class/gpio/gpio149/value'
ExecStartPre=+/bin/sleep 0.1
ExecStartPre=+/bin/sh -c 'echo in > /sys/class/gpio/gpio149/direction'
ExecStartPre=+/bin/sleep 0.5

ExecStopPost=
ExecStopPost=+/bin/sh -c 'echo out > /sys/class/gpio/gpio149/direction && echo 1 > /sys/class/gpio/gpio149/value && echo 0 > /sys/class/gpio/gpio125/value && echo 0 > /sys/class/gpio/gpio122/value'
```

## 5. Verify the installation

Reload and inspect the effective commands before starting. Check that only
the intended board hooks remain and the Raspberry Pi reset script is absent
from the **effective** pre-start and post-stop lists.

```bash
sudo systemctl daemon-reload
systemctl show meshpoint -p ExecStartPre -p ExecStopPost
```

```bash
sudo systemctl enable --now meshpoint
systemctl show meshpoint -p ActiveState -p NRestarts
ls -l /dev/spidev1.0
sudo journalctl -u meshpoint -b --no-pager | grep -E 'chip version|concentrator started|ERROR|Failed'
```

1. Look for chip version `0x10`, `SX1302 concentrator started` and the
   expected region and modem settings. Confirm actual packets from a known
   Meshtastic node on the dashboard at `http://<device-ip>:8080`.
2. Check three consecutive service restarts and a warm reboot. After a clean
   shutdown, wait for power-off, unplug and reconnect power. Confirm automatic
   startup, stable restart count and fresh reception without manual intervention.
3. Only with the antenna connected and the region, power and duty-cycle
   settings checked, enable TX if wanted. Confirm reception on a second
   node. A local TX completion log alone cannot establish delivery.
4. If configured, check MQTT and Meshradar independently. Publishing a map
   report does not confirm that a remote map displayed it.

## Hardware results and limits

This guide builds on [@banshee1971's original SPI1 and GPIO report](https://github.com/KMX415/meshpoint/issues/137),
[the guide by Giulio Berti (@giukio)](https://github.com/KMX415/meshpoint/pull/165),
[the reconciliation in #167](https://github.com/KMX415/meshpoint/pull/167)
and @jrbecart's follow-up tests. These are reports from individual boards.
The combined guide has not been bench-tested on the latest RC.

| Board and build | Reported observations |
| --- | --- |
| 285EU, EU868 (869.525 MHz), Meshpoint 0.7.9, older image | [@giukio](https://github.com/KMX415/meshpoint/pull/165#issuecomment-6465688483) saw RX, chip `0x10` after a clean reboot and several service restarts. A separate node listed the gateway and received its chat messages. His service stop cut the power rails without asserting reset first. He did not compare stop orders or unplug after enabling TX. |
| G285, US LongFast (906.875 MHz), v0.8.0 (`4e78804`), reset only | [@jrbecart](https://github.com/KMX415/meshpoint/issues/137#issuecomment-7792924038) decoded a text and heard a transmitted position return via a relay. Four service restarts and a warm reboot succeeded. The [subsequent outage report](https://github.com/KMX415/meshpoint/issues/137#issuecomment-7932760201) recorded 3.5 days of radio operation but no MQTT recovery until a restart. |
| Same G285, RC `2ea4e18`, reset only | [Clean shutdown and unplug/replug](https://github.com/KMX415/meshpoint/issues/137#issuecomment-8286282094) produced automatic concentrator startup at 33 s, MQTT and Meshradar by 34 s, first RX at 53 s and zero restarts. A second node confirmed relayed NodeInfo and telemetry. |
| Same RC, [MQTT startup recovery after #225](https://github.com/KMX415/meshpoint/issues/137#issuecomment-8274891742) | Without an external watchdog or DNS wait, MQTT recovered 55 s after a broker refusal cleared and 32 s after DNS returned. RX, TX and relay continued during the DNS outage. A separate 7.5-day run had zero service restarts. |

The frequencies above describe the test networks. These results do not
cover every G285 revision, forced power loss on the RC,
USB companion support, calibrated RF output or the current public map backend.

## Troubleshooting and upgrades

- **GPIO export or direction fails.** Stop and recheck the active tree and
  line owners. Never try to take a rail away from the kernel. If power is
  always on, remove any inherited power writes and use A.
- **Chip reads `0x00`.** Confirm the booted DTB, SPI controller, SPI permissions
  and reset pulse. A manual probe may inherit `spi-lsb-first`. @jrbecart
  reported success with mode 0, MSB first (`lsbfirst = False` in py-spidev).
  An in-app warning about Pi GPIO 17/25 can occur even when the board hook
  worked. Do not install Pi `pinctrl` to drive those pins on this board.
- **LongFast detects packets but rejects them.** [@timelf123's report](https://github.com/KMX415/meshpoint/issues/137#issuecomment-8270721708)
  remains open for comparison. Both units reported model ID `0x00`, distinct
  from chip version `0x10`. [@jrbecart's data](https://github.com/KMX415/meshpoint/issues/137#issuecomment-8274891943)
  includes successful SF11 / 250 kHz / `0x2B` reception, with limited data
  stronger than −80 dBm. Compare like-for-like signal levels, RSSI, SNR and
  CRC failures before attributing a cause.
- **Upgrades.** Keep the package holds. After a successful fresh install,
  revert only the temporary installer edit after inspecting `git diff` so
  updates see a clean checkout. The RC installer skips the full OS upgrade
  when it detects an existing install. Back up before updating and compare
  the stock [gateway unit](../scripts/meshpoint.service) with the override
  after each update. Recheck the running DTB and ownership after any image
  change. If a change fails, restore the saved boot files, configuration
  and overrides before starting again.
