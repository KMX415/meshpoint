# One-time Meshpoint signal export

This optional script reads retained signal observations for up to three agreed UTC dates. It needs Python 3.11 or newer and no extra packages. It does not install a collector, change retention/settings, restart Meshpoint, transmit, upload, or contact AWS.

## What you are sharing

The file includes UTC observation times, RSSI, optional SNR, protocol, frequency, spreading factor and bandwidth. Nodes and capture sources receive anonymous labels, consistent within this one file. Receiver identity in the file is a sample-local label, not independently authenticated. Signal/date/radio patterns can still be identifying; share privately only if comfortable.

It does not select or export message contents, decoded payloads, channel hashes, public/private keys, credentials, configuration files, node names, original node IDs, original capture-source names, destination IDs or coordinates. No identity mapping or salt is saved. Each separate run gets a new sample identity and aliases; retain the original file instead of rerunning to extend it. Separate exports cannot be linked reliably without a separately reviewed identity mechanism.

## Run once

Use the [one-command instructions](SIGNAL-SAMPLE-QUICKSTART.md). No manual script transfer or checksum command is required. The launcher pins and verifies the reader, requests the existing non-root service account only when needed, and writes the resulting file in your home folder as your login user. It never changes database permissions or runs the reader as root.

The three-date command is for December 6, 7 and 9, 2026 UTC; dates are command arguments, not hardcoded exporter logic. Send only the resulting JSON privately. Include software version and any antenna/cable/mount/radio-setting change context; do not send database/configuration files or passwords.

The standalone exporter source SHA-256 is `3fca983e9daf1f7267fee34c45a9587aefe4acfbff738c85088321ef59da0417`. The launcher verifies it automatically. Preserve the original returned file, and stop on errors rather than retrying or increasing limits.

## Limits and effect on the device

- At most three past UTC dates within 31 days.
- Indexed timestamp lookup only. Missing or unsuitable index stops the export; the script never creates an index or falls back to scanning the full table.
- Adjacent dates may be read to normalize timezones; only the requested UTC dates appear as observations. Overlapping query ranges are merged so a stored row is read once.
- At most 12,000 candidate rows inspected and 5,000 qualifying observations saved, within a three-second cooperative read deadline and a 0.2-second SQLite lock wait.
- Output at most 2 MiB. A limit/error saves no partial sample. A fully written file is published without replacing existing files. If the filesystem does not support safe publication, it stops.
- No database writes: SQLite opens in read-only mode with query-only enabled. SQLite still uses CPU/disk and WAL coordination; the deadline is not a hard operating-system I/O timeout. No busy-device latency guarantee is implied by local tests.
- With the one-command launcher, the script runs from memory and the only persistent new file is the output report. A temporary output file is removed on normal completion/failure; no service, timer or uploader is installed.

## Meaning of the evidence

`indexed_query_finished` means the bounded date queries finished. `capture_complete` remains false: retained records do not prove continuous receiver uptime, complete retention or complete radio reception. Bad/non-ISO timestamps outside the indexed lexical ranges cannot be assessed. Dates with missing/invalid provenance or signal/radio values carry exclusion counts.

The exporter excludes MQTT and unknown MQTT provenance. Non-MQTT is not proof of a direct path. Every exported observation explicitly says `path: unknown`, `cell: null`; zero hop defaults are not promoted to direct-path evidence. Each stored packet row remains an observation, not a unique delivered message or a physical-node count. Missing SNR stays missing. Source aliases preserve protocol separation; capture-source aliases preserve separate receivers.

These fields can support careful within-file, matched-radio/hour signal analysis and checking whether a change persisted on a later day. They cannot validate geographical heatmaps, direct-range badges, delivery success or antenna gain. An independently reviewed importer and actual data qualification are still needed before displaying new real evidence in staging.

## Local verification

Sixteen standalone tests passed on Windows/Python 3.13 and Linux/Python 3.12. They cover privacy at the SQLite read boundary, date/timezone selection, counts and aliases, schema/index/row/time/byte bounds, busy databases, concurrent WAL writing, no overwrite, standalone use and exact source-file preservation in offline fixtures.

A synthetic rehearsal with 110,000 older rows plus 3,141 selected observations returned exactly 3,141 observations in an 803,066-byte file. It also exercised offline hourly evidence storage and duplicate replay. This was not a run on the operator's hardware and contained no operator observations.

From the repository root: `python3 -B -m unittest tests.test_signal_history_export -v`.

The one-command launcher adds nine tests for pinned downloads, permission handling, rejected root readers, authentication failure, safe output and single-attempt behavior. All 25 combined tests pass on Windows and unprivileged Linux. A separate protected Linux fixture verified denied login access and successful existing non-root owner access without permission or database-content changes. No operator device was used for these tests.
