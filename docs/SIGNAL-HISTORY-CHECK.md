# Meshpoint signal-history check

**Simpler option:** use the [one-command history check](SIGNAL-SAMPLE-QUICKSTART.md#history-check-including-a-previous-permission-error). It also handles installations where only the Meshpoint service account can read the database, without changing permissions. The original manual instructions below remain for reference.

This optional, one-time check tells us which dates your Meshpoint still has locally and whether they contain comparable signal observations. It helps us use existing history before asking anyone to install a collector or change retention.

**No Meshpoint upgrade, settings change, restart, radio transmission or automatic upload.** The script reads the local database and prints an aggregate report. It needs Python 3.11 or newer; no extra Python packages are required.

## Run once on your Meshpoint

SSH into your own Meshpoint as usual. Paste this block into its Linux shell. It downloads into a new temporary folder and verifies the exact tested script before running it:

```sh
umask 077
check_dir=$(mktemp -d) || exit 1
cd "$check_dir" || exit 1
curl --fail --show-error --location --max-time 30 \
  'https://raw.githubusercontent.com/KMX415/meshpoint/codex/history-retention-checker/scripts/inspect_signal_retention.py' \
  --output inspect_signal_retention.py || exit 1
printf '%s  %s\n' \
  '840987c37a2182ae47f24294a1274ce1f103f280b9581c663adc19ea6c1cd1b8' \
  'inspect_signal_retention.py' | sha256sum --check || exit 1
python3 -B inspect_signal_retention.py \
  --database /opt/meshpoint/data/concentrator.db > history-check.json
check_status=$?
if [ "$check_status" -eq 0 ]; then
  cat history-check.json
  printf '\nReport saved at: %s/history-check.json\n' "$check_dir"
else
  printf 'Check failed. Share the error; do not keep retrying.\n'
fi
```

The checksum pins the tested contents even though the download uses a branch URL. If verification fails, stop; do not bypass it. You can inspect the Python file before running it.

The database path is the usual installation path. If yours differs, substitute your actual existing database path. A missing database is never created. If you get a permission error, share the error rather than changing permissions or restarting anything.

## Send back the report

Review `history-check.json`, then send that file privately to the person who asked you to run the check. Copying the terminal output is also fine. Do not send your database, configuration files or passwords.

The report contains dates, aggregate counts, possible comparison dates, disk/free-space sizes and first/last local row numbers. It excludes message contents, node identifiers, coordinates and keys. Dates/counts and storage sizes are still operational information: share only if comfortable. The script itself makes no network calls or uploads.

## What the results mean

- `scan_complete: true`: all currently retained rows were examined. It does not mean the receiver captured continuously or retained all its history.
- `observed_date_span`: oldest/newest observed UTC dates. Boundary dates may be partial.
- `candidate_comparisons`: matching node/radio observations across dates and shared UTC hours. These are leads to review, not proof of antenna gain or direct radio paths.
- `diagnostics`: missing or unusable evidence, such as unknown radio settings. No candidates does not mean no mesh activity.
- `limit_reached` or `time_limit_reached`: the report is partial. Share it as-is; do not repeatedly rerun or increase the limits.
- `configured_retention_limit: null`: settings were not inspected or guessed. It does not mean unlimited retention.

The default scan examines at most 100,000 recent rows with a three-second cooperative scan deadline and 0.2-second database lock wait. The deadline is not a hard operating-system I/O timeout. Read-only queries still use CPU/disk and SQLite WAL coordination. Stop on errors or unexpected behavior; do not schedule repeated scans.

## Verification

Nine self-contained tests cover counts, caps, exclusions, separate radios, privacy, missing/empty databases and standalone command-line use. From the repository root:

```sh
python3 -B -m unittest tests.test_signal_retention_inventory -v
```

The identical checker source completed a Raspberry Pi 4 / Meshpoint 0.8.0 / Python 3.13.5 check in approximately 1.9 seconds. The service stayed running, and a subsequent non-MQTT packet confirmed later reception. This does not establish busy-device performance, zero packet loss or unchanged latency. No radio settings were changed and no transmission was initiated.

This check requests no retention changes or raw-data export. The temporary folder contains only the downloaded script and aggregate report; no service or scheduled task is installed.
