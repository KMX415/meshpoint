# Survey controller (experimental, opt-in)

Lets an operator, or an AI driving the HTTP API, retune the concentrator on a schedule, rotate sync words, capture raw frames
with their demodulator context, and ask the unit to work out an unknown signal's parameters by itself. Off by default.

```yaml
# config/local.yaml
survey:
  enabled: true
  max_job_s: 3600          # hard cap per job; the radio then returns to normal reception
  max_frames: 5000         # in-memory ring of recent frames
  allow_payload: false     # true lets a job store full payloads; otherwise only 8 header bytes, a hash, entropy
  data_dir: data/survey    # one JSONL log per job
```

## What it does to the unit

While a job runs the unit is not receiving its normal channel: the decode pipeline, relay, MQTT and upstream see nothing,
the wrapper refuses to transmit, and Meshradar shows a gap. When the queue is empty the service's own plan and sync word
are restored (about 2.9 s). Frames stay diverted and TX stays refused until that restore succeeds. A job also ends on cancel, on error, or at its time limit. Every request is audited
(`admin_audit.jsonl`). The service always boots in normal mode.

- **Transmissions.** A packet already on air finishes before the first retune. One still waiting its turn is refused.
- **Additional receive networks** are put back with their settings and counts. If the full plan does not restart after three
  tries, the unit runs the main channel only and says so: `degraded` stays true, with the reason in `last_error`. The next
  survey's restore tries the full plan again. If nothing restarts, the unit stays isolated and retries about every 30 s.
- **Shutdown** stops the concentrator before the controller lets go of it.
- **Restarting the concentrator** from the dashboard is refused during a job; abort the job first.

## Measured facts the API relies on (RAK2287, survey experiments E1 to E4)

- A retune (any plan change) costs about 2.9 s of dead time. Changing only the sync word is about 1 ms.
- The sync word is global: one value at a time for every channel, so a step with several sync words splits its dwell between them.
- The 8 multi-SF channels are 125 kHz, and hear every SF at once. Meshpoint sets their receive preamble to 16 symbols.
  E3 heard nothing longer than 13 symbols on them, but that was measured before this setting existed, so it describes that
  configuration and is not a hardware limit.
- The single-SF channel (bandwidth 125, 250 or 500 kHz, one SF) reaches (1600 - bw) / 2 kHz either side of radio 0.
- The chip does not report the preamble length and does not expose IQ. IQ comes from the RTL-SDR scout (lora-spectrum plugin).

## API (all under `/api/survey`, dashboard login required, admin for anything that changes state)

| Route | Purpose |
| --- | --- |
| `GET /status` | mode (`normal`, `survey`, `park`, `discover`, `restoring`), current job, radio state, `degraded` |
| `GET /capabilities` | limits and the facts above, machine readable |
| `POST /jobs` | `survey` (a list of steps, repeated) or `park` (one step) |
| `POST /discover` | autonomous parameter search (below) |
| `GET /jobs`, `GET /jobs/{id}` | job state, progress, result |
| `DELETE /jobs/{id}`, `POST /abort` | cancel one job, or everything |
| `GET /frames?since=&job=&status=&limit=` | recent frames, with `last_seq` for polling |
| `GET /stream?since=&job=` | the same frames as server-sent events |
| `GET /catalog?job=` | tally per (frequency, bandwidth, SF, sync word, demodulator) |

A step: `{"freq_mhz": 904.6, "bw_khz": 500, "sf": 8, "multi_sf": true, "sync_words": ["34", "12"], "dwell_s": 60, "label": "us915 sb2"}`.
`freq_mhz` is the centre of radio 0 and of the single-SF channel; with `multi_sf` the eight 125 kHz channels sit at
the centre plus -700, -500, ... +700 kHz. A US915 sub-band is exactly `freq_mhz = 903.0 + 1.6 * n`, `bw_khz = 500`, `sf = 8`, `multi_sf = true`.

```
curl -b cookie -X POST :8080/api/survey/jobs -H 'content-type: application/json' -d '{
  "kind":"survey","name":"sub-bands 1-2","repeat":2,
  "steps":[{"freq_mhz":903.0,"bw_khz":500,"sf":8,"multi_sf":true,"sync_words":["34","12","2B"],"dwell_s":60},
           {"freq_mhz":904.6,"bw_khz":500,"sf":8,"multi_sf":true,"sync_words":["34","12","2B"],"dwell_s":60}]}'
```

### Frame record

`seq, t, job, step, label, sync, near_switch, status (CRC_OK/CRC_BAD/NO_CRC), size, modem (multi_sf/single_sf/fsk), if_chain,
freq_hz (channel centre), foff_hz, tx_freq_est_hz (channel minus offset: the transmitter's estimated frequency), bw_khz, sf, cr,
rssi_channel, rssi_signal, snr, snr_min, snr_max, count_us (concentrator microsecond clock), fine_timestamp_ns,
airtime_ms_8sym_preamble, preamble{rx_configured_symbols, measured_symbols (always null)}` and for CRC_OK frames `head8, sha256_16, entropy, printable, class`
(a rough protocol guess) and, only when the job asked and `allow_payload` is true, `payload_hex`.
`near_switch` marks a frame within 1 s of a sync word change, which may have been in flight under the previous word.

### Autonomous discovery

`POST /discover {"freq_mhz": 906.375, "hints": {"bw_khz": [250], "sf": [9, 11], "sync_words": ["2B"]}, "budget_s": 600}`
runs, with no outside help: (1) a wide pass with the eight multi-SF channels rotating sync words, (2) if that finds nothing, a
single-SF grid over bandwidth and SF in priority order (hints prune it), stopping at the first lock, (3) a confirmation park on
the winner. The job result is `found` (parameters, evidence, confidence), `weak` (only CRC_BAD or too few frames)
or `none`, plus the list of everything tried. A scout can pass its bandwidth and SF estimates as hints to cut the search from
minutes to seconds. Defaults and the time estimate are returned when the job is created.

Limits: it can only find signals that actually transmit during the windows, and that the chip can demodulate and header-parse.
