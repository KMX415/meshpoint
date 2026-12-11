"""One-shot indexed signal sample. Standard library only; never reads payloads."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import uuid

MAX_CANDIDATES = 12000
MAX_OBSERVATIONS = 5000
MAX_BYTES = 2 * 1024 * 1024
SECONDS = 3.0
FIELDS = {"id", "source_id", "protocol", "timestamp", "rssi", "snr",
          "via_mqtt", "frequency_mhz", "spreading_factor", "bandwidth_khz", "capture_source"}
REQUIRED = FIELDS - {"snr"}


class ExportError(Exception):
    """Safe error message, containing no database values."""


def dates_and_windows(values):
    try:
        days = sorted({date.fromisoformat(v) for v in values})
    except (ValueError, TypeError):
        raise ExportError("Use ISO UTC dates: YYYY-MM-DD.") from None
    if not 1 <= len(days) <= 3 or len(days) != len(values):
        raise ExportError("Choose one to three distinct dates.")
    if (days[0] < date(1970, 1, 1) or (days[-1] - days[0]).days > 31
            or days[-1] >= datetime.now(timezone.utc).date()):
        raise ExportError("Choose past UTC dates within a 31-day span.")
    # ISO timestamps can carry offsets. Read adjacent local dates, then filter UTC.
    # This also avoids treating naive timestamps as UTC.
    windows = []
    for day in days:
        low, high = (day - timedelta(days=1)).isoformat(), (day + timedelta(days=2)).isoformat()
        if windows and low <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], high)
        else:
            windows.append([low, high])
    return [d.isoformat() for d in days], windows


def finite(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def read_sample(database, dates, *, max_candidates=MAX_CANDIDATES,
                max_observations=MAX_OBSERVATIONS, seconds=SECONDS):
    if (type(max_candidates) is not int or not 1 <= max_candidates <= MAX_CANDIDATES
            or type(max_observations) is not int or not 1 <= max_observations <= MAX_OBSERVATIONS
            or not finite(seconds, 0.001, SECONDS)):
        raise ExportError("Limits may be reduced, not increased.")
    names, windows = dates_and_windows(dates)
    try:
        path = Path(database).resolve(strict=True)
    except OSError:
        raise ExportError("Database missing or inaccessible; nothing was created.") from None
    started = time.monotonic()
    deadline = started + seconds

    def check_time():
        if time.monotonic() >= deadline:
            raise ExportError("Read deadline reached. No sample saved; do not automatically retry.")

    stats = {d: {"retained_rows": 0, "exported_rows": 0, "excluded": Counter()} for d in names}
    nodes, receivers, observations = {}, {}, []
    diagnostics = Counter()
    examined = 0
    epoch = uuid.uuid4().hex
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            db.execute("BEGIN")
            table = db.execute("SELECT type,sql FROM sqlite_master WHERE name='packets'").fetchone()
            if not table or table[0] != "table" or "VIRTUAL" in (table[1] or "").upper():
                raise ExportError("Expected a regular packets table.")
            columns = {r[1] for r in db.execute("PRAGMA table_info(packets)")}
            if not REQUIRED <= columns:
                raise ExportError("Required signal/provenance columns missing; share the error, not the database.")
            indexes = list(db.execute("PRAGMA index_list(packets)"))
            match = next((r for r in indexes if r[1] == "idx_packets_timestamp" and not r[4]), None)
            info = list(db.execute("PRAGMA index_xinfo(idx_packets_timestamp)"))
            if not match or not info or info[0][2] != "timestamp" or info[0][4] != "BINARY":
                raise ExportError("Expected timestamp index missing; no full-table scan or index creation attempted.")

            # Enforce the privacy boundary in SQLite as well as in the SELECT list.
            def authorize(action, table_name, column, _database, _trigger):
                if action == sqlite3.SQLITE_READ:
                    return sqlite3.SQLITE_OK if table_name == "packets" and column in FIELDS else sqlite3.SQLITE_DENY
                if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_TRANSACTION):
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY

            db.set_authorizer(authorize)
            fields = []
            for col in ("id", "source_id", "protocol", "timestamp", "rssi", "snr", "via_mqtt",
                        "frequency_mhz", "spreading_factor", "bandwidth_khz", "capture_source"):
                if col not in columns:
                    fields.append("NULL")
                elif col in ("source_id", "protocol", "timestamp", "capture_source"):
                    fields.append(f"CASE WHEN typeof({col})='text' THEN substr({col},1,129) END")
                else:
                    fields.append(f"CASE WHEN typeof({col}) IN ('integer','real') THEN {col} END")
            query = ("SELECT " + ",".join(fields) + " FROM packets INDEXED BY idx_packets_timestamp "
                     "WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp,id LIMIT ?")
            plan = db.execute("EXPLAIN QUERY PLAN " + query, (*windows[0], max_candidates + 1)).fetchall()
            if not any("SEARCH packets USING INDEX idx_packets_timestamp" in r[3] for r in plan):
                raise ExportError("Indexed date lookup unavailable; no broad scan attempted.")
            for low, high in windows:
                check_time()
                cursor = db.execute(query, (low, high, max_candidates - examined + 1))
                for row in cursor:
                    check_time()
                    if examined >= max_candidates:
                        raise ExportError("Candidate limit reached. No partial sample saved; do not increase limits.")
                    examined += 1
                    _row_id, node, protocol, stamp, rssi, snr, mqtt, freq, sf, bw, capture = row
                    try:
                        ts = datetime.fromisoformat(stamp)
                        if ts.tzinfo is None:
                            raise ValueError()
                        ts = ts.astimezone(timezone.utc)
                    except (ValueError, TypeError, OverflowError):
                        diagnostics["invalid_or_naive_timestamp"] += 1
                        continue
                    day = ts.date().isoformat()
                    if day not in stats:
                        continue
                    stat = stats[day]
                    stat["retained_rows"] += 1
                    reason = None
                    if mqtt not in (0, 1):
                        reason = "unknown_mqtt_provenance"
                    elif mqtt != 0:
                        reason = "mqtt"
                    elif not node or len(node) > 128 or protocol not in ("meshtastic", "meshcore"):
                        reason = "unknown_source_or_protocol"
                    elif not finite(rssi, -141, 0):
                        reason = "missing_or_invalid_rssi"
                    elif (not finite(freq, 100, 1000) or not finite(sf, 5, 12) or sf != int(sf)
                          or not finite(bw, 0.001, 500)):
                        reason = "unknown_radio_settings"
                    elif not capture or not capture.strip() or len(capture) > 128:
                        reason = "unknown_capture_source"
                    if reason:
                        stat["excluded"][reason] += 1
                        continue
                    if len(observations) >= max_observations:
                        raise ExportError("Observation limit reached. No partial sample saved; do not increase limits.")
                    node_key = (protocol, node)
                    nodes.setdefault(node_key, f"node-{len(nodes) + 1}")
                    receivers.setdefault(capture, f"receiver-{len(receivers) + 1}")
                    if snr is not None and not finite(snr, -40, 40):
                        diagnostics["invalid_snr_omitted"] += 1
                        snr = None
                    observations.append(dict(receiver=receivers[capture], epoch=epoch,
                        observation_id=f"obs-{len(observations) + 1}", node=nodes[node_key],
                        time=int(ts.timestamp()), rssi=rssi, snr=snr, protocol=protocol,
                        radio=[round(freq * 1000000), int(sf), round(bw * 1000)],
                        path="unknown", cell=None, cell_time=None))
                    stat["exported_rows"] += 1
            check_time()
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            raise ExportError("Read deadline reached. No sample saved; do not automatically retry.") from None
        raise ExportError("Read-only database query failed or was busy. Stop and share this error.") from None
    observations.sort(key=lambda r: (r["time"], int(r["observation_id"].split("-")[1])))
    return dict(schema=1, kind="meshpoint-signal-sample", data_origin="operator-local-retained",
                sample_id=epoch, dates_utc=names, indexed_query_finished=True,
                capture_complete=False, aliases_scope="this-file-only", receivers=list(receivers.values()),
                limits=dict(candidate_rows=max_candidates, observations=max_observations,
                            read_seconds=seconds, output_bytes=MAX_BYTES),
                candidate_rows_examined=examined, dates=stats, diagnostics=dict(diagnostics),
                observations=observations,
                limitations=["Retained rows are not proof of continuous capture or complete history.",
                             "Signal can include relays; direct paths, locations and antenna changes are unverified.",
                             "Aliases cannot be matched to other exports; preserve this original file.",
                             "Malformed/non-ISO timestamp rows outside indexed lexical windows cannot be assessed."])


def save_sample(output, result, *, max_bytes=MAX_BYTES):
    if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_BYTES:
        raise ExportError("Invalid byte limit.")
    body = (json.dumps(result, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    if len(body) > max_bytes:
        raise ExportError("Output byte limit reached. No sample saved.")
    target = Path(output).absolute()
    if target.exists() or target.is_symlink():
        raise ExportError("Output already exists; it will not be replaced.")
    # Same-directory hard link publishes a fully written file and refuses overwrite.
    # Failure (including unsupported filesystems) leaves no partial destination.
    fd, temporary = tempfile.mkstemp(prefix=".signal-export-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return len(body)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--date", action="append", required=True, help="Past UTC date, repeat up to three times")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.output.exists() or args.output.is_symlink():
            raise ExportError("Output already exists; stop rather than rerun.")
        result = read_sample(args.database, args.date)
        size = save_sample(args.output, result)
    except (ExportError, OSError) as exc:
        message = str(exc) if isinstance(exc, ExportError) else "File access failed. No successful export; stop and report the error."
        print(message, file=sys.stderr)
        return 1
    print(f"Saved {len(result['observations'])} observations in {size} bytes. No upload performed.")
    for day, counts in result["dates"].items():
        print(f"{day} UTC: {counts['retained_rows']} retained, {counts['exported_rows']} exported, "
              f"{sum(counts['excluded'].values())} excluded")
    print("Dates with no rows or excluded observations remain gaps; they are not evidence of silence.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
