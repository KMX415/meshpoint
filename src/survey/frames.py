"""Survey frame records, the in-memory store with per-job JSONL logs, and the catalog tally."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import threading
import time
from collections import Counter, deque
from typing import Optional

from src.survey.models import MULTI_SF_MAX_PREAMBLE

STATUS_OK, STATUS_BAD, STATUS_NO_CRC = "CRC_OK", "CRC_BAD", "NO_CRC"
_CR_NAMES = {1: "4/5", 2: "4/6", 3: "4/7", 4: "4/8"}
_LORAWAN_MTYPES = {0: "join-request", 1: "join-accept", 2: "unconf-up", 3: "unconf-down", 4: "conf-up", 5: "conf-down"}
SWITCH_SETTLE_S = 1.0       # a frame this soon after a sync word change may have been in flight (E2)


def modem_for_if_chain(if_chain: int) -> str:
    return "multi_sf" if if_chain < 8 else "single_sf" if if_chain == 8 else "fsk"


def airtime_ms(sf: int, bw_khz: float, cr_code: int, payload_bytes: int, preamble_symbols: float = 8.0, crc: bool = True) -> float:
    """Standard LoRa time-on-air with an explicit header. The HAL does not report the preamble length, so it is an input."""
    if not bw_khz or not sf:
        return 0.0
    t_sym_ms = (2 ** sf) / bw_khz
    de = 1 if t_sym_ms > 16 else 0
    cr = max(1, min(4, cr_code or 1))
    inner = (8 * payload_bytes - 4 * sf + 28 + (16 if crc else 0)) / (4 * (sf - 2 * de))
    payload_symbols = 8 + max(math.ceil(inner) * (cr + 4), 0)
    return round((preamble_symbols + 4.25 + payload_symbols) * t_sym_ms, 2)


def entropy_bits_per_byte(data: bytes) -> float:
    if not data:
        return 0.0
    counts = Counter(data)
    return round(-sum(c / len(data) * math.log2(c / len(data)) for c in counts.values()), 2)


def printable_fraction(data: bytes) -> float:
    return round(sum(1 for b in data if 32 <= b < 127) / len(data), 2) if data else 0.0


def classify(size: int, head: bytes, printable: float, entropy: float, sync: int) -> str:
    """Rough protocol guess from length, first byte, entropy and printable fraction. A hint, not an identification."""
    if printable >= 0.9 and size >= 4:
        return "text-like"
    if head:
        mtype, rfu, major = head[0] >> 5, (head[0] >> 2) & 7, head[0] & 3
        if mtype in _LORAWAN_MTYPES and rfu == 0 and major == 0:
            if (mtype == 0 and size == 23) or (mtype == 1 and size in (17, 33)) or (mtype >= 2 and size >= 12):
                return "lorawan-like(%s)" % _LORAWAN_MTYPES[mtype]
    if size >= 16 and sync == 0x2B:
        return "meshtastic-sized"
    if size >= 24 and entropy >= 6.0:
        return "random-looking"
    return "other"


def preamble_info(modem: str, bw_khz: float) -> dict:
    """What can honestly be said about the preamble. The SX1302 reports neither its length nor raw IQ (E3)."""
    if modem == "multi_sf":
        return {"max_symbols": MULTI_SF_MAX_PREAMBLE, "source": "decoded by a multi-SF demodulator (E3: those lock to 13 symbols or fewer)"}
    return {"max_symbols": None, "source": "single-SF demodulator; the HAL does not report preamble length"}


def make_record(frame, ctx: dict, store_payload: bool) -> dict:
    """Build the API record for a RawFrame. ``ctx`` carries job, step, label, sync word and timing."""
    payload = frame.payload
    status = frame.status_name
    modem = modem_for_if_chain(frame.if_chain)
    bw = frame.bandwidth_khz
    now = time.time()
    record = {
        "t": round(now, 3), "job": ctx.get("job"), "step": ctx.get("step"), "label": ctx.get("label", ""),
        "sync": "%02X" % ctx["sync"] if ctx.get("sync") is not None else None,
        "near_switch": (now - ctx.get("switched_at", 0)) < SWITCH_SETTLE_S,
        "status": status, "size": frame.size, "modem": modem, "if_chain": frame.if_chain, "rf_chain": frame.rf_chain,
        "freq_hz": frame.freq_hz, "foff_hz": frame.freq_offset_hz,
        # the concentrator reports channel centre minus transmitter (E7 sign test), so the transmitter sat at:
        "tx_freq_est_hz": frame.freq_hz - frame.freq_offset_hz,
        "bw_khz": bw, "sf": frame.spreading_factor, "cr": _CR_NAMES.get(frame.coderate, str(frame.coderate)),
        "rssi_channel": round(frame.rssi_channel, 1), "rssi_signal": round(frame.rssi_signal, 1),
        "snr": round(frame.snr, 1), "snr_min": round(frame.snr_min, 1), "snr_max": round(frame.snr_max, 1),
        "count_us": frame.count_us, "fine_timestamp_ns": frame.fine_timestamp_ns,
        "airtime_ms_8sym_preamble": airtime_ms(frame.spreading_factor, bw, frame.coderate, frame.size),
        "preamble": preamble_info(modem, bw),
    }
    if status == STATUS_OK:
        head = payload[:8]
        entropy, printable = entropy_bits_per_byte(payload), printable_fraction(payload)
        record.update({"head8": head.hex(), "sha256_16": hashlib.sha256(payload).hexdigest()[:16], "entropy": entropy,
                       "printable": printable, "class": classify(frame.size, head, printable, entropy, ctx.get("sync") or 0)})
        if store_payload:
            record["payload_hex"] = payload.hex()
    return record


class FrameStore:
    """Ring of recent survey frames, a catalog tally, per-job JSONL logs and live subscribers."""

    def __init__(self, max_frames: int = 5000, data_dir: Optional[str] = None):
        self._ring: deque = deque(maxlen=max_frames)
        self._seq = 0
        self._catalog: dict = {}
        self._data_dir = data_dir
        self._files: dict = {}
        self._subscribers: list = []
        self._lock = threading.Lock()

    def add(self, record: dict) -> dict:
        with self._lock:
            self._seq += 1
            record["seq"] = self._seq
            self._ring.append(record)
            self._tally(record)
            self._append_file(record)
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(record)
            except asyncio.QueueFull:
                pass
        return record

    def since(self, seq: int = 0, limit: int = 200, job: Optional[str] = None, status: Optional[str] = None) -> list:
        with self._lock:
            rows = [r for r in self._ring if r["seq"] > seq and (job is None or r["job"] == job)
                    and (status is None or r["status"] == status)]
        return rows[:limit]

    def subscribe(self, maxsize: int = 1000) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        if queue in self._subscribers:
            self._subscribers.remove(queue)

    @property
    def last_seq(self) -> int:
        return self._seq

    def catalog(self, job: Optional[str] = None) -> list:
        with self._lock:
            rows = [dict(v, key=k) for k, v in self._catalog.items() if job is None or job in v["jobs"]]
        for row in rows:
            row["jobs"] = sorted(row["jobs"])
            row["rssi_mean"] = round(row.pop("rssi_sum") / max(row["count"], 1), 1)
            row["snr_mean"] = round(row.pop("snr_sum") / max(row["count"], 1), 1)
            row["classes"] = dict(row["classes"])
        return sorted(rows, key=lambda r: -r["count"])

    def close(self) -> None:
        for handle in self._files.values():
            try:
                handle.close()
            except OSError:
                pass
        self._files.clear()

    def _tally(self, r: dict) -> None:
        key = "%d|%g|%d|%s|%s" % (r["freq_hz"], r["bw_khz"], r["sf"], r["sync"], r["modem"])
        row = self._catalog.setdefault(key, {
            "freq_hz": r["freq_hz"], "bw_khz": r["bw_khz"], "sf": r["sf"], "sync": r["sync"], "modem": r["modem"], "cr": r["cr"],
            "count": 0, "crc_ok": 0, "crc_bad": 0, "no_crc": 0, "first_t": r["t"], "last_t": r["t"], "rssi_min": r["rssi_channel"],
            "rssi_max": r["rssi_channel"], "rssi_sum": 0.0, "snr_sum": 0.0, "classes": Counter(), "jobs": set(),
            "foff_hz_last": r["foff_hz"], "sizes": [r["size"], r["size"]]})
        row["count"] += 1
        row[{"CRC_OK": "crc_ok", "CRC_BAD": "crc_bad"}.get(r["status"], "no_crc")] += 1
        row["last_t"] = r["t"]
        row["rssi_min"] = min(row["rssi_min"], r["rssi_channel"])
        row["rssi_max"] = max(row["rssi_max"], r["rssi_channel"])
        row["rssi_sum"] += r["rssi_channel"]
        row["snr_sum"] += r["snr"]
        row["foff_hz_last"] = r["foff_hz"]
        row["sizes"] = [min(row["sizes"][0], r["size"]), max(row["sizes"][1], r["size"])]
        if r.get("class"):
            row["classes"][r["class"]] += 1
        if r.get("job"):
            row["jobs"].add(r["job"])

    def _append_file(self, record: dict) -> None:
        job = record.get("job")
        if not self._data_dir or not job:
            return
        try:
            handle = self._files.get(job)
            if handle is None:
                os.makedirs(self._data_dir, exist_ok=True)
                handle = self._files[job] = open(os.path.join(self._data_dir, "%s.jsonl" % job), "a", encoding="utf-8")
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            handle.flush()
        except OSError:
            pass
