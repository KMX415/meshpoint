# Additional receive networks (#164 candidate)

Experimental work on feat/164-rf-mapping. PR #189 remains outside RC.
Software validation and bounded single-pair hardware results are recorded below.
Broader reliability and carrier qualification remain incomplete.

## Scope

On an SX1302 gateway, Configuration > Radio offers a separate additional-receive card.
Choose a receive-only plan, add up to eight listeners, select LongSlow, LongModerate
or custom 125 kHz, and supply an explicit Meshtastic slot or exact MHz frequency.
Presets describe the expected network; the multi-SF modem listens across supported
spreading factors rather than filtering to that preset. SF5/SF6 remain unqualified.

Validate previews the actual frequencies and IF/RF assignments. Save is atomic and
requires a service restart. Saving does not retune a running radio. Refresh status
shows the active plan separately from the saved plan, with local CRC-valid frame
counts and last-reception times. Counts are not proof of Meshtastic decoding or
message delivery. This first version is metadata monitoring, not a second chat UI.

Passive frames bypass the shared decoder, node/key cache, packet database,
request correlation, callbacks, relay, MQTT and upstream exports. They cannot
populate main-network node actions or trigger ACK, traceroute or telemetry replies.
The pipeline guard also covers node-info requests before any future/current callback.
Existing channel keys are not changed or copied into listener settings.

## Configuration

```yaml
additional_receive:
  version: 1
  mode: explicit
  networks:
    - id: slow
      label: LongSlow monitor
      enabled: true
      preset: LONG_SLOW
      tuning:
        kind: slot
        slot: 27
```

For US, this is 905.3125 MHz. The region is inherited from the main radio.
An exact frequency uses `kind: frequency` and integer `frequency_hz`, without `slot`.
Unknown fields, keys, TX flags, invalid versions, duplicate enabled frequencies,
unsupported presets and impossible allocations are rejected. An empty explicit list
turns off additional listeners while retaining the main service modem.

Absent configuration preserves the legacy frequencies, with receive-only isolation.
It does not silently replace those frequencies with preset defaults. Legacy listeners
are identified in active status; they are not promised to match standard networks.

## Allocation and application

RF0 center, the service modem, main frequency/modulation, TX power and TX chain stay
unchanged. Additional channels fitting RF0 are assigned there; the rest must fit a
single RF1 window. Each 125 kHz channel must fit wholly inside the regional band and
within 737500 Hz of its RF center, per the HAL's 1.6 MHz receive window. RF1 center is
the deterministic midpoint of the feasible interval. RF1 stays receive-only.
The planner does not promise arbitrary coverage across a whole region. US default
LongFast plus either default LongSlow or LongModerate fits; all three do not.

Main-radio edits are checked against the saved explicit receive plan before being
accepted. Capture provenance includes the active main tuning and a revocable runtime
epoch. Packet-triggered TX rechecks both at the final queue boundary. Old queued
packets cannot authorize transmissions after restart or a main-setting change.

If an explicit plan fails HAL startup, the source attempts the original main service
configuration with additional channels disabled and exposes a fallback error. It does
not claim the saved plan is active. If main-only startup also fails, the existing capture
failure path reports the source unavailable. This is a main-only fallback, not a claim
that arbitrary hardware failures can always be recovered. Physical testing is pending.

## API

Admin-only GET `/api/config/additional-receive` returns saved preview plus active status.
POST `/api/config/additional-receive/preview` validates without persistence or hardware.
PUT `/api/config/additional-receive` validates, atomically saves and returns restart_required.
Node platforms reject these controls. No new remote-management or MQTT bridge is added.

## Before RC

- Test actual standard LongSlow and LongModerate slots with a stock sender, not
  custom frequencies chosen to match the old listener grid.
- Confirm main service RX/TX and periodic traffic with each valid receive plan.
- Save, restart service, reboot and verify identical effective settings.
- Confirm no additional-network request or relay-eligible packet causes main RF TX.
- Exercise malformed/unknown provenance, stale queued traffic and private channel keys.
- Check both RF chains on supported carriers; generic HAL arithmetic is not carrier qualification.
- Verify original Meshpoint and sender settings restored after hardware testing.

#134 remains held. Region changes, dual-sync/LoRaWAN, #167 and #180 remain separate.

## Local validation, 2026-11-30

- CI-equivalent Python suite: 2172 passed, 11 skipped (the CI exclusions remain).
- The existing USB shell migration tests require Git Bash on Windows; the WindowsApps
  bash launcher failed four cases. All passed when rerun with Git Bash, without installer edits.
- Ruff passed. Existing frontend suite: 36 passed; four new receive-control tests passed.
- Headless Chromium exercised the actual FastAPI validation routes with synthetic state:
  valid US slot 27, rejection of the incompatible slot 6 combination, save dispatch,
  stale-preview invalidation, and desktop/mobile overflow checks passed.
- Initial software validation did not include hardware; the later hardware findings are recorded below.
- The node-info exchange integration is now included on this separate branch with
  the same guarded-reply contract as the other automatic responses. PR CI also checks
  the combined tree against the newer traceroute UI on RC.


## TX-enabled receive lifecycle regression

Hardware tracing found main IF8 frames correctly classified as `main` but carrying
an inactive receive epoch. The API server replaced `ConcentratorCaptureSource.start`
to configure TX gain, bypassing epoch activation, explicit-plan fallback, and the
normal reset sequencing. The isolation gate then rejected valid main captures
before they reached the decoder or storage.

TX gain is now supplied to the source and applied between HAL configuration and
start within its normal lifecycle. Gain table values and receive-only policy are
unchanged. Three new regression cases failed before the fix and pass afterward:
TX-enabled main capture reaches the shared queue and storage while extra captures
remain excluded; restart revokes old provenance; explicit-plan fallback preserves
TX gain and both early/late reset orderings. The CI-equivalent suite passes with
2172 tests, 11 skips, and the existing short-JWT-test-key warning.


### Hardware recheck after the lifecycle fix

- US LongSlow slot 27 (905.3125 MHz, SF12) and LongModerate slot 6
  (902.6875 MHz, SF11) were tested separately with stock presets and no
  frequency override. Saved plans survived service restart.
- All eight distinct additional-network probes were captured. No transmission
  was attributable to those probes. One transmission during the LongModerate
  window was positively attributed to unrelated main-network traffic. The audit
  records trusted trigger provenance and packet-ID correlation, not only a global
  send counter.
- Fresh main-channel RX controls reached decoded message storage with both plans.
  Main-network relay controls were admitted while passive-network probes remained
  excluded, confirming the original inactive-epoch failure is fixed.
- Main TX delivered 3 of 4 unique controls directly to the USB receiver. One missed
  return remains unexplained despite native completion; do not describe this as
  complete TX reliability qualification. Earlier reused-text failures are retained
  in the private test evidence and are not silently counted as successes.
- Exact original USB settings and Meshpoint code/config were restored; service and
  dashboard checks passed. No reboot or multi-carrier qualification was performed.
- Local evidence: `meshpoint-164-rx-lifecycle-fix.json` in the private validation
  directory. No device identifiers, keys, or captured message contents belong in
  upstream reports. The branch remains separate and unmerged.


### Node-info integration follow-up

The existing #171 implementation was applied from a19dc457 onto this separate
branch. Legitimate test captures now carry trusted main-network provenance.
`reply_nodeinfo` uses the existing guarded-reply mechanism, including propagation
of the triggering capture to the native queue and worker rechecks. No isolation
rule or channel-key fallback was relaxed.

Focused coverage: 126 Python tests and 10 frontend tests passed. Public/private
main-network replies remain valid; receive-only, unknown, missing, revoked and
retuned provenance is rejected. Native queue/worker invalidation prevents HAL
send and airtime accounting; a later manual request still works after its normal
cooldown. Eight regression cases failed before the guard was applied.

This follow-up is software validation only. The earlier hardware results apply
to 16f44ec6; no deployment or RF test was performed for this integration change.
PR #189 remains outside RC, and #134 remains held.
