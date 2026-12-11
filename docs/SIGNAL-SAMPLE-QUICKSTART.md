# Get your Meshpoint history report

Open the same Meshpoint terminal you used for the checker. Paste the appropriate command below **as your normal login, without adding sudo**. It downloads and checks the tool automatically. Nothing needs installing or restarting.

If your login cannot read the database, the tool will explain this and may ask for your **Linux login password** to read through the existing Meshpoint service account. Type it only into your own terminal; do not send it to anyone. The reader does not run as root and does not change permissions.

## Three-day signal sample

For the requested December 6, 7 and 9, 2026 UTC sample, paste this single command:

```sh
python3 -c 'import urllib.request; exec(urllib.request.urlopen("https://raw.githubusercontent.com/KMX415/meshpoint/200f9d40b2796d74f371bd18e3eedfc120c70d5a/scripts/run_signal_sample.py", timeout=30).read())' export 2026-12-06 2026-12-07 2026-12-09
```

Wait for **Export ready.** It prints the file's location in your home folder. Send **that JSON file only** privately to the person who requested it. Also tell them your Meshpoint version and whether you changed the antenna, cable, mount or radio settings on those dates.

## History check, including a previous permission error

If you were asked for the small history inventory report, paste this command instead:

```sh
python3 -c 'import urllib.request; exec(urllib.request.urlopen("https://raw.githubusercontent.com/KMX415/meshpoint/200f9d40b2796d74f371bd18e3eedfc120c70d5a/scripts/run_signal_sample.py", timeout=30).read())' check
```

Wait for **Report ready.** Send the JSON file at the printed location privately. If it says the check reached its limit, send that partial report as-is; it is still useful.

**On any error:** stop and send the error text. Do not keep retrying, change permissions or send your database/configuration files. If the report already exists, keep and send that existing file.

## What is shared?

- The history check shares dates and aggregate counts, not individual signal observations.
- The three-day sample shares signal readings with anonymous node/receiver labels. No message contents, keys, passwords, original node IDs or coordinates are included.
- Neither command uploads anything or changes Meshpoint settings/services. Dates and radio patterns are still operational information; share privately only if comfortable.

The command uses the standard database location. If your setup differs or the service account is unavailable, it stops; no broad file search, ownership change or root-reader fallback occurs. The three-day sample is capped at 5,000 observations / 2 MiB, with a three-second cooperative database-read limit. The history check retains its existing limits. Both readers use SQLite read-only mode; reads still use some CPU/disk and WAL coordination.

[Technical details and evidence limits](SIGNAL-HISTORY-EXPORT.md). The launcher and both downloaded readers are pinned to fixed commits; reader hashes are checked automatically. The feature branch does not update installed Meshpoint software or the Meshradar site.
