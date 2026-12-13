"""Autonomous parameter discovery: find the bandwidth, SF, sync word and coding rate of a signal near a frequency, unaided.

Three stages, all built from the measurements in the survey experiments:

1. wide  - the eight multi-SF channels (125 kHz, every SF at once, E3/E4) around the frequency, rotating sync words.
           One pass identifies SF, coding rate and sync word of any 125 kHz signal whose preamble is 13 symbols or fewer.
2. grid  - single-SF channel over bandwidth x SF (the only way to hear 250/500 kHz or long-preamble signals, E3),
           rotating sync words (switching is free, E2). Ordered by priors and pruned by hints; stops at the first lock.
3. confirm - park on the winning parameters, gather statistics, and report with a confidence.

The SX1302 reports neither preamble length nor IQ, so the preamble is reported as a bound inferred from which demodulator
heard it. A signal that never produces a header the chip can parse is not found, only CRC_BAD / silence is reported.
"""

from __future__ import annotations

import statistics
import time
from collections import defaultdict

from src.survey.models import RETUNE_DEAD_S, Step, parse_sync_word

DEFAULT_SYNC_WORDS = (0x34, 0x12, 0x2B)         # LoRaWAN public, private, Meshtastic
DEFAULT_SFS = (11, 9, 7, 10, 8, 12)             # Meshtastic and LoRaWAN-like first
DEFAULT_BWS = (250, 125, 500)
DEFAULTS = {"probe_s": 20.0, "single_s": 12.0, "confirm_s": 45.0, "budget_s": 900.0, "min_ok": 2}


def settings(params: dict) -> dict:
    out = dict(DEFAULTS)
    out.update({k: params[k] for k in DEFAULTS if k in params and params[k] is not None})
    hints = params.get("hints") or {}
    out["sync_words"] = [parse_sync_word(w) for w in (hints.get("sync_words") or DEFAULT_SYNC_WORDS)]
    out["sfs"] = [int(s) for s in (hints.get("sf") or DEFAULT_SFS)]
    out["bws"] = [int(b) for b in (hints.get("bw_khz") or DEFAULT_BWS)]
    return out


def grid(cfg: dict) -> list:
    """(bw, sf) in priority order: every SF for the first bandwidth, then the next."""
    return [(bw, sf) for bw in cfg["bws"] for sf in cfg["sfs"]]


def estimate_s(cfg: dict) -> float:
    return (cfg["probe_s"] * len(cfg["sync_words"]) + RETUNE_DEAD_S
            + len(grid(cfg)) * (cfg["single_s"] + RETUNE_DEAD_S) + cfg["confirm_s"] + RETUNE_DEAD_S)


def group_frames(records: list) -> dict:
    """Group frames by the parameters that identify a signal. Frames near a sync word change are ignored (E2: in-flight)."""
    groups: dict = defaultdict(list)
    for r in records:
        if r.get("near_switch"):
            continue
        groups[(r["modem"], r["freq_hz"], r["bw_khz"], r["sf"], r["sync"], r["cr"])].append(r)
    return groups


def best_group(groups: dict, min_ok: int):
    """The group with the most CRC_OK frames, if it has at least ``min_ok``; else None."""
    scored = [(sum(1 for r in rows if r["status"] == "CRC_OK"), key) for key, rows in groups.items()]
    scored = [item for item in scored if item[0] >= min_ok]
    return max(scored)[1] if scored else None


def summarize_group(key: tuple, rows: list) -> dict:
    modem, freq_hz, bw, sf, sync, cr = key
    ok = [r for r in rows if r["status"] == "CRC_OK"]
    bad = [r for r in rows if r["status"] == "CRC_BAD"]
    foffs = [r["foff_hz"] for r in rows]
    times = sorted(r["t"] for r in ok)
    gaps = [b - a for a, b in zip(times, times[1:])]
    sizes = [r["size"] for r in ok] or [0]
    classes: dict = {}
    for r in ok:
        classes[r.get("class", "other")] = classes.get(r.get("class", "other"), 0) + 1
    return {
        "modem": modem, "channel_freq_hz": freq_hz, "tx_freq_est_hz": int(statistics.median(r["tx_freq_est_hz"] for r in rows)),
        "bw_khz": bw, "sf": sf, "cr": cr, "sync_word": sync, "frames_ok": len(ok), "frames_crc_bad": len(bad),
        "crc_ok_ratio": round(len(ok) / len(rows), 2) if rows else 0.0,
        "rssi_channel_median": round(statistics.median(r["rssi_channel"] for r in rows), 1),
        "snr_median": round(statistics.median(r["snr"] for r in rows), 1),
        "foff_hz_median": int(statistics.median(foffs)), "foff_hz_spread": int(max(foffs) - min(foffs)),
        "payload_bytes": {"min": min(sizes), "max": max(sizes)},
        "median_interval_s": round(statistics.median(gaps), 2) if gaps else None, "classes": classes,
        "airtime_ms_8sym_preamble": rows[0]["airtime_ms_8sym_preamble"],
        "preamble_max_symbols": rows[0]["preamble"]["max_symbols"], "preamble_source": rows[0]["preamble"]["source"],
    }


def confidence(ok: int, bad: int, ratio: float, foff_spread: int, bw_khz: float) -> str:
    if ok >= 5 and ratio >= 0.6 and foff_spread < bw_khz * 1000 * 0.1:
        return "high"
    if ok >= 2:
        return "medium"
    return "low"


def preamble_inference(winner: dict, wide_found_same: bool) -> str:
    if winner["modem"] == "multi_sf":
        return "13 symbols or fewer (a multi-SF demodulator locked)"
    if winner["bw_khz"] == 125 and not wide_found_same:
        return "probably 14 or more (heard only by the single-SF demodulator; multi-SF heard nothing at the same settings)"
    return "unknown (single-SF demodulator; the chip does not report preamble length)"


async def run(controller, job) -> dict:
    cfg = settings(job.params)
    freq = float(job.params["freq_mhz"])
    started = time.time()
    searched: list = []
    deadline = started + cfg["budget_s"]

    def out_of_budget(next_s: float) -> bool:
        return time.time() + next_s + RETUNE_DEAD_S > deadline

    def note(stage: str, step: Step, records: list) -> None:
        searched.append({"stage": stage, "bw_khz": step.bw_khz, "sf": step.sf, "multi_sf": step.multi_sf,
                         "sync_words": ["%02X" % w for w in step.sync_words], "dwell_s": step.dwell_s,
                         "frames_ok": sum(1 for r in records if r["status"] == "CRC_OK"),
                         "frames_crc_bad": sum(1 for r in records if r["status"] == "CRC_BAD")})
        job.progress = {"stage": stage, "searched": len(searched), "elapsed_s": round(time.time() - started, 1)}

    all_groups: dict = defaultdict(list)

    def absorb(records: list) -> dict:
        for key, rows in group_frames(records).items():
            all_groups[key].extend(rows)
        return all_groups

    # 1. wide
    wide_step = Step(freq_mhz=freq, bw_khz=cfg["bws"][0], sf=cfg["sfs"][0], multi_sf=True, sync_words=cfg["sync_words"],
                     dwell_s=cfg["probe_s"] * len(cfg["sync_words"]), label="discover wide")
    records = await controller.listen(job, 0, wide_step)
    note("wide", wide_step, records)
    winner_key = best_group(absorb(records), cfg["min_ok"])
    wide_found = winner_key is not None

    # 2. grid
    if winner_key is None:
        for n, (bw, sf) in enumerate(grid(cfg)):
            if out_of_budget(cfg["single_s"]):
                break
            step = Step(freq_mhz=freq, bw_khz=bw, sf=sf, multi_sf=False, sync_words=cfg["sync_words"],
                        dwell_s=max(cfg["single_s"], 0.5 * len(cfg["sync_words"])), label="discover grid")
            records = await controller.listen(job, n + 1, step)
            note("grid", step, records)
            winner_key = best_group(absorb(records), cfg["min_ok"])
            if winner_key is not None:
                break

    if winner_key is None:
        weak = [(len(rows), key) for key, rows in all_groups.items()]
        result = {"status": "weak" if weak else "none", "elapsed_s": round(time.time() - started, 1), "searched": searched,
                  "candidates": [dict(summarize_group(key, all_groups[key])) for _, key in sorted(weak, reverse=True)[:5]],
                  "note": "no parameters produced %d CRC_OK frames within the budget" % cfg["min_ok"]}
        return result

    # 3. confirm: park on the winner's exact parameters
    modem, freq_hz, bw, sf, sync, cr = winner_key
    # A multi-SF channel sits 100 kHz off the plan centre (channels are at centre +-100, 300, 500, 700 kHz), so centre the
    # plan 100 kHz below the winning channel; the single-SF channel at the centre is then set to the same SF, harmlessly.
    centre_mhz = freq_hz / 1e6 - (0.1 if modem == "multi_sf" else 0.0)
    confirm_step = Step(freq_mhz=centre_mhz, bw_khz=int(bw), sf=int(sf), multi_sf=(modem == "multi_sf"),
                        sync_words=[int(sync, 16)], dwell_s=cfg["confirm_s"], label="discover confirm")
    records = await controller.listen(job, len(searched) + 1, confirm_step)
    note("confirm", confirm_step, records)
    confirmed = group_frames(records).get(winner_key, [])
    rows = list(all_groups[winner_key]) + [r for r in confirmed if r not in all_groups[winner_key]]
    summary = summarize_group(winner_key, rows)
    summary["confidence"] = confidence(summary["frames_ok"], summary["frames_crc_bad"], summary["crc_ok_ratio"],
                                       summary["foff_hz_spread"], summary["bw_khz"])
    summary["preamble_inference"] = preamble_inference(summary, wide_found)
    return {"status": "found", "elapsed_s": round(time.time() - started, 1), "parameters": summary, "searched": searched}
