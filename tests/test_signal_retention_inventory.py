"""Standalone retention check: disposable SQLite only, no collector dependencies."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.inspect_signal_retention import inspect


def create_source(path):
    with closing(sqlite3.connect(path)) as db:
        db.execute('''CREATE TABLE packets (
            id INTEGER PRIMARY KEY, source_id TEXT, protocol TEXT, timestamp TEXT,
            rssi REAL, via_mqtt INTEGER, frequency_mhz REAL, spreading_factor INTEGER,
            bandwidth_khz REAL, capture_source TEXT, decoded_payload TEXT
        )''')
        db.commit()


def add(path, count=1, *, hour, **fields):
    with closing(sqlite3.connect(path)) as db:
        for i in range(count):
            row = dict(source_id='node-a', protocol='meshtastic', rssi=-90,
                       via_mqtt=0, frequency_mhz=915., spreading_factor=7,
                       bandwidth_khz=125., capture_source='usb-1',
                       timestamp=datetime.fromtimestamp(hour+i, timezone.utc).isoformat())
            row.update(fields)
            db.execute('INSERT INTO packets ('+','.join(row)+') VALUES ('+
                       ','.join('?' for _ in row)+')', tuple(row.values()))
        db.commit()


class TestSignalRetentionInventory(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='retention-audit-test-')
        self.path = Path(self.temp.name)/'source.sqlite3'
        create_source(self.path)
        self.day = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())

    def tearDown(self):
        self.temp.cleanup()

    def populate(self):
        for day in range(3):
            for hour in (12, 13):
                for node in ('private-node-a', 'private-node-b', 'private-node-c'):
                    add(self.path, 4, hour=self.day+day*86400+hour*3600,
                        source_id=node, decoded_payload='PRIVATE MESSAGE')

    def test_matched_dates_and_counts_without_identifiers_or_writes(self):
        self.populate()
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('No network')):
            result = inspect(self.path, configured_limit=100000)
        self.assertTrue(result['scan_complete'])
        self.assertEqual(result['examined_rows'], 72)
        self.assertEqual(len(result['dates']), 3)
        self.assertEqual(result['candidate_comparisons'][0]['qualifying_node_radio_groups'], 3)
        self.assertEqual(result['candidate_comparisons'][0]['signal_rows'], [24, 24])
        self.assertNotIn('private-node', json.dumps(result))
        self.assertNotIn('PRIVATE MESSAGE', json.dumps(result))
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)
        self.assertFalse(result['retention_change_recommended'])

    def test_row_cap_is_explicit_not_full_retention_claim(self):
        self.populate()
        result = inspect(self.path, max_rows=10)
        self.assertEqual(result['examined_rows'], 10)
        self.assertTrue(result['limit_reached'])
        self.assertFalse(result['scan_complete'])

    def test_mqtt_and_bad_signal_are_excluded(self):
        add(self.path, 4, hour=self.day, via_mqtt=1)
        add(self.path, 3, hour=self.day, rssi=None)
        result = inspect(self.path)
        self.assertEqual(result['diagnostics'], {'mqtt_rows': 4, 'missing_or_invalid_rssi': 3})
        self.assertEqual(result['dates'][0]['signal_rows'], 0)
        self.assertFalse(result['candidate_comparisons'])

    def test_different_radios_cannot_be_paired(self):
        for day, capture in ((0, 'radio-one'), (1, 'radio-two')):
            for hour in (12, 13):
                add(self.path, 4, hour=self.day+day*86400+hour*3600, capture_source=capture)
        result = inspect(self.path)
        self.assertFalse(result['candidate_comparisons'])
        self.assertEqual(sum(d['signal_rows'] for d in result['dates']), 16)

    def test_unknown_capture_and_invalid_settings_are_not_candidates(self):
        add(self.path, 3, hour=self.day, capture_source=None)
        add(self.path, 4, hour=self.day, frequency_mhz=-1)
        result = inspect(self.path)
        self.assertEqual(result['diagnostics'], {'unknown_capture_source': 3, 'unknown_radio_settings': 4})
        self.assertFalse(result['candidate_comparisons'])

    def test_empty_database_makes_no_coverage_claim(self):
        result = inspect(self.path)
        self.assertTrue(result['scan_complete'])
        self.assertEqual(result['dates'], [])
        self.assertIsNone(result['first_retained_row'])

    def test_missing_database_is_not_created(self):
        absent = Path(self.temp.name)/'missing.sqlite3'
        with self.assertRaises(FileNotFoundError):
            inspect(absent)
        self.assertFalse(absent.exists())

    def test_time_budget_is_explicit(self):
        self.populate()
        result = inspect(self.path, seconds=.000001)
        self.assertTrue(result['time_limit_reached'])
        self.assertFalse(result['scan_complete'])

    def test_standalone_cli_from_another_directory(self):
        self.populate()
        script = Path(__file__).resolve().parents[1]/'scripts/inspect_signal_retention.py'
        result = subprocess.run([sys.executable, '-B', str(script), '--database', str(self.path)],
                                cwd=self.temp.name, capture_output=True, text=True, timeout=10,
                                check=True)
        self.assertEqual(json.loads(result.stdout)['examined_rows'], 72)
        self.assertEqual(result.stderr, '')


if __name__ == '__main__':
    unittest.main()
