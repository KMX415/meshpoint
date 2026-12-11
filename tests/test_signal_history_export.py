"""Offline exporter safety and evidence tests; never opens a real receiver."""
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "export_signal_history.py"
spec = importlib.util.spec_from_file_location("signal_export", SCRIPT)
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)
DATES = ["2020-01-06", "2020-01-07", "2020-01-09"]
SCHEMA = """
CREATE TABLE packets (id INTEGER PRIMARY KEY, source_id TEXT, protocol TEXT, timestamp TEXT,
 rssi REAL, snr REAL, via_mqtt INTEGER, frequency_mhz REAL, spreading_factor INTEGER,
 bandwidth_khz REAL, capture_source TEXT, decoded_payload TEXT, channel_hash TEXT);
CREATE INDEX idx_packets_timestamp ON packets(timestamp);
CREATE TABLE nodes (public_key TEXT);
CREATE TABLE messages (text TEXT);
INSERT INTO nodes VALUES ('KEY_CANARY');
INSERT INTO messages VALUES ('MESSAGE_CANARY');
"""


def add(db, stamp="2020-01-06T10:01:02+00:00", **changes):
    values = dict(source_id="REAL_NODE_CANARY", protocol="meshtastic", timestamp=stamp,
                  rssi=-93.5, snr=7.25, via_mqtt=0, frequency_mhz=906.875,
                  spreading_factor=11, bandwidth_khz=250, capture_source="CAPTURE_CANARY",
                  decoded_payload="BODY_CANARY", channel_hash="CHANNEL_CANARY")
    values.update(changes)
    db.execute("INSERT INTO packets (" + ",".join(values) + ") VALUES (" +
               ",".join("?" for _ in values) + ")", list(values.values()))


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.database = self.root / "source.db"
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript(SCHEMA)
        self.output = self.root / "sample.json"

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self, rows):
        with closing(sqlite3.connect(self.database)) as db:
            for values in rows:
                add(db, **values)
            db.commit()

    def read(self, **limits):
        return export.read_sample(self.database, DATES, **limits)

    def test_exact_dates_aliases_signal_order_and_no_database_writes(self):
        self.rows([dict(stamp="2020-01-09T10:01:02Z", rssi=-87), {},
                   dict(stamp="2020-01-07T10:01:02Z", rssi=-90),
                   dict(stamp="2020-01-08T10:01:02Z"),
                   dict(stamp="2019-01-01T10:01:02Z")])
        before = self.database.read_bytes()
        result = self.read()
        self.assertEqual([r["rssi"] for r in result["observations"]], [-93.5, -90, -87])
        self.assertEqual({r["node"] for r in result["observations"]}, {"node-1"})
        self.assertTrue(result["indexed_query_finished"])
        self.assertFalse(result["capture_complete"])
        self.assertTrue(all(r["path"] == "unknown" and r["cell"] is None for r in result["observations"]))
        self.assertEqual(before, self.database.read_bytes())
        self.assertEqual({r["radio"][0] for r in result["observations"]}, {906875000})

    def test_query_authorizer_never_reads_private_columns_or_other_tables(self):
        self.rows([{}])
        connect = sqlite3.connect
        reads = []

        class Audited(sqlite3.Connection):
            def set_authorizer(self, authorizer):
                def audit(action, table, col, database, trigger):
                    if action == sqlite3.SQLITE_READ:
                        reads.append((table, col))
                    return authorizer(action, table, col, database, trigger)
                super().set_authorizer(audit)

        with patch.object(export.sqlite3, "connect", side_effect=lambda *a, **kw: connect(*a, factory=Audited, **kw)):
            result = self.read()
        self.assertTrue(reads)
        self.assertTrue(all(table == "packets" and col in export.FIELDS for table, col in reads))
        body = json.dumps(result)
        for canary in ("REAL_NODE_CANARY", "CAPTURE_CANARY", "BODY_CANARY", "MESSAGE_CANARY", "KEY_CANARY", "CHANNEL_CANARY"):
            self.assertNotIn(canary, body)

    def test_timezone_boundaries_naive_and_invalid_dates(self):
        self.rows([dict(stamp="2020-01-05T23:30:00-02:00"),
                   dict(stamp="2020-01-08T00:30:00+02:00"),
                   dict(stamp="2020-01-06T00:30:00+02:00"),
                   dict(stamp="2020-01-06T10:00:00"), dict(stamp="2020-01-06broken")])
        result = self.read()
        self.assertEqual(len(result["observations"]), 2)
        self.assertEqual(result["diagnostics"]["invalid_or_naive_timestamp"], 2)
        self.assertEqual(result["dates"][DATES[2]]["exported_rows"], 0)

    def test_exclusion_reconciliation_and_missing_snr(self):
        self.rows([{}, dict(via_mqtt=1), dict(via_mqtt=None), dict(rssi=None),
                   dict(frequency_mhz=None), dict(capture_source=""), dict(protocol="unknown"),
                   dict(snr=99)])
        result = self.read()
        counts = result["dates"][DATES[0]]
        self.assertEqual(counts["retained_rows"], counts["exported_rows"] + sum(counts["excluded"].values()))
        self.assertEqual(counts["exported_rows"], 2)
        self.assertIsNone(result["observations"][-1]["snr"])
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("ALTER TABLE packets DROP COLUMN snr")
        self.assertEqual(len(self.read()["observations"]), 2)

    def test_missing_provenance_and_index_stop_without_schema_changes(self):
        self.rows([{}])
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("DROP INDEX idx_packets_timestamp")
        before = self.database.read_bytes()
        with self.assertRaisesRegex(export.ExportError, "index missing"):
            self.read()
        self.assertEqual(before, self.database.read_bytes())
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("ALTER TABLE packets DROP COLUMN via_mqtt")
        with self.assertRaisesRegex(export.ExportError, "columns missing"):
            self.read()

    def test_row_caps_stop_without_biased_sample(self):
        self.rows([{}, {}, {}])
        self.assertEqual(len(self.read(max_candidates=3, max_observations=3)["observations"]), 3)
        for limits in (dict(max_candidates=2), dict(max_observations=2)):
            with self.assertRaises(export.ExportError):
                self.read(**limits)
        self.assertFalse(self.output.exists())

    def test_deadline_and_busy_database_stop(self):
        self.rows([{}])
        with patch.object(export.time, "monotonic", side_effect=[0, 4, 4, 4]):
            with self.assertRaisesRegex(export.ExportError, "deadline"):
                self.read()
        with closing(sqlite3.connect(self.database)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            with self.assertRaisesRegex(export.ExportError, "busy"):
                self.read()

    def test_invalid_limits_and_date_scope(self):
        for limits in (dict(max_candidates=12001), dict(max_observations=5001), dict(seconds=4), dict(seconds=float("nan"))):
            with self.assertRaises(export.ExportError):
                self.read(**limits)
        for days in ([], [DATES[0]] * 2, ["bad"], ["2020-01-01", "2020-03-01"], ["9999-12-31"], ["0001-01-01"]):
            with self.assertRaises(export.ExportError):
                export.read_sample(self.database, days)

    def test_protocol_and_capture_identity_are_separate(self):
        self.rows([{}, dict(protocol="meshcore"), dict(capture_source="second"),
                   dict(frequency_mhz=915)])
        rows = self.read()["observations"]
        self.assertEqual(len({r["node"] for r in rows}), 2)
        self.assertEqual(len({r["receiver"] for r in rows}), 2)
        self.assertEqual(len({r["observation_id"] for r in rows}), 4)

    def test_atomic_output_byte_cap_and_no_overwrite(self):
        self.rows([{}])
        result = self.read()
        with self.assertRaisesRegex(export.ExportError, "byte limit"):
            export.save_sample(self.output, result, max_bytes=1)
        self.assertFalse(self.output.exists())
        size = export.save_sample(self.output, result)
        self.assertEqual(size, self.output.stat().st_size)
        self.assertLess(size, export.MAX_BYTES)
        if os.name != "nt":
            self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        before = self.output.read_bytes()
        with self.assertRaises(export.ExportError):
            export.save_sample(self.output, result)
        self.assertEqual(before, self.output.read_bytes())
        self.assertFalse(list(self.root.glob(".signal-export-*")))

    def test_failed_publication_cleans_temporary_and_preserves_existing_destination(self):
        self.rows([{}])
        result = self.read()
        def race(_source, destination):
            Path(destination).write_text("existing", encoding="utf-8")
            raise FileExistsError()
        with patch.object(export.os, "link", side_effect=race):
            with self.assertRaises(FileExistsError):
                export.save_sample(self.output, result)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "existing")
        self.assertFalse(list(self.root.glob(".signal-export-*")))

    def test_wal_live_writer_and_snapshot(self):
        self.rows([{}])
        with closing(sqlite3.connect(self.database)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            add(writer)
            # Uncommitted writer is not blocked by this read; snapshot excludes it.
            self.assertEqual(len(self.read()["observations"]), 1)
            writer.commit()
            self.assertEqual(len(self.read()["observations"]), 2)

    def test_large_strings_not_exported_and_empty_sample_is_explicit(self):
        self.rows([dict(source_id="x" * 100000), dict(capture_source="y" * 100000)])
        result = self.read()
        self.assertEqual(result["observations"], [])
        self.assertEqual(result["dates"][DATES[0]]["retained_rows"], 2)
        self.assertFalse(result["capture_complete"])

    def test_small_indexed_sample_ignores_large_old_history(self):
        with closing(sqlite3.connect(self.database)) as db:
            db.executemany("INSERT INTO packets (timestamp) VALUES (?)",
                           [("2019-01-01T00:00:00Z",)] * 110000)
            for day, count in zip(DATES, (1231, 997, 913)):
                for i in range(count):
                    add(db, stamp=f"{day}T{i % 24:02d}:01:02Z",
                        source_id=f"node-private-{i % 30}")
            db.commit()
        result = self.read()
        self.assertEqual(result["candidate_rows_examined"], 3141)
        self.assertEqual(len(result["observations"]), 3141)
        self.assertEqual([result["dates"][d]["exported_rows"] for d in DATES], [1231, 997, 913])
        self.assertLess(export.save_sample(self.output, result), export.MAX_BYTES)

    def test_partial_index_is_rejected(self):
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("DROP INDEX idx_packets_timestamp")
            db.execute("CREATE INDEX idx_packets_timestamp ON packets(timestamp) WHERE via_mqtt=0")
        with self.assertRaisesRegex(export.ExportError, "index missing"):
            self.read()

    def test_standalone_cli_missing_db_does_not_create_and_success_preserves_evidence(self):
        self.rows([{}])
        standalone = self.root / "export_signal_history.py"
        standalone.write_bytes(SCRIPT.read_bytes())
        command = [sys.executable, "-B", str(standalone), "--database", str(self.database),
                   "--date", DATES[0], "--output", str(self.output)]
        self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
        digest = hashlib.sha256(self.output.read_bytes()).hexdigest()
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.assertEqual(hashlib.sha256(self.output.read_bytes()).hexdigest(), digest)
        missing = self.root / "missing.db"
        result = subprocess.run([sys.executable, "-B", str(standalone), "--database", str(missing),
                                 "--date", DATES[0], "--output", str(self.root / "new.json")], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing.exists())
        self.assertFalse((self.root / "new.json").exists())


if __name__ == "__main__":
    unittest.main()
