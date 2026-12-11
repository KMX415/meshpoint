"""Offline one-command launcher tests; all network/authentication is stubbed."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.test_signal_history_export import SCHEMA, add

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("launcher", ROOT / "scripts/run_signal_sample.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)
SOURCE = (ROOT / "scripts/export_signal_history.py").read_bytes()


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.database = self.root / "source.db"
        self.output = self.root / "result.json"
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.executescript(SCHEMA)
            add(db)
            db.commit()

    def tearDown(self):
        self.tmp.cleanup()

    def test_download_is_pinned_and_rejects_corruption_and_oversize(self):
        with patch.object(launcher.urllib.request, "urlopen", return_value=io.BytesIO(SOURCE)) as request:
            self.assertEqual(launcher.download("export"), SOURCE)
        self.assertIn("b7d95e0c69e978ad6447a48ef9210394313ece54", request.call_args.args[0])
        for body in (b"wrong", b"x" * 131073):
            with patch.object(launcher.urllib.request, "urlopen", return_value=io.BytesIO(body)):
                with self.assertRaises(launcher.LaunchError):
                    launcher.download("export")
        checker = (ROOT / "scripts/inspect_signal_retention.py").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(hashlib.sha256(checker).hexdigest(), launcher.WORKERS["check"][1])

    def test_readable_database_needs_no_sudo(self):
        with patch.object(launcher.subprocess, "run") as run:
            command = launcher.reader_command(self.database, "export", ["2020-01-06"], "meshpoint")
        run.assert_not_called()
        self.assertEqual(command[0], sys.executable)
        self.assertIn("-I", command)

    def test_denied_path_uses_service_account_not_root_and_no_permission_change(self):
        fake_pwd = SimpleNamespace(getpwnam=lambda user: SimpleNamespace(pw_uid=1001))
        with patch.object(launcher, "service_account_needed", return_value=True), \
             patch.dict(sys.modules, {"pwd": fake_pwd}), \
             patch.object(launcher.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            command = launcher.reader_command(self.database, "check", [], "meshpoint")
        self.assertEqual(run.call_args.args[0], ["sudo", "-u", "meshpoint", "-v"])
        self.assertEqual(command[:6], ["sudo", "-n", "-u", "meshpoint", "--", "/usr/bin/python3"])
        self.assertNotIn("-S", command)

    def test_denied_authentication_and_root_service_account_stop(self):
        with patch.object(launcher, "service_account_needed", return_value=True), \
             patch.dict(sys.modules, {"pwd": SimpleNamespace(getpwnam=lambda _: SimpleNamespace(pw_uid=1001))}), \
             patch.object(launcher.subprocess, "run", return_value=SimpleNamespace(returncode=1)):
            with self.assertRaisesRegex(launcher.LaunchError, "not approved"):
                launcher.reader_command(self.database, "check", [], "meshpoint")
        with patch.object(launcher, "service_account_needed", return_value=True), \
             patch.dict(sys.modules, {"pwd": SimpleNamespace(getpwnam=lambda _: SimpleNamespace(pw_uid=0))}):
            with self.assertRaisesRegex(launcher.LaunchError, "root"):
                launcher.reader_command(self.database, "check", [], "meshpoint")

    def test_permission_error_and_missing_database_are_distinct(self):
        with patch.object(Path, "is_file", side_effect=PermissionError):
            self.assertTrue(launcher.service_account_needed(self.database))
        with self.assertRaisesRegex(launcher.LaunchError, "not found"):
            launcher.service_account_needed(self.root / "missing.db")

    def test_parent_writes_report_privately_and_no_overwrite(self):
        launcher.save(self.output, {"schema": 1})
        before = self.output.read_bytes()
        with self.assertRaises(FileExistsError):
            launcher.save(self.output, {"schema": 2})
        self.assertEqual(before, self.output.read_bytes())
        self.assertFalse(list(self.root.glob(".meshpoint-sample-*")))
        if os.name != "nt":
            self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)

    def test_collect_rejects_failure_timeout_and_bad_output_without_saving(self):
        for result in (SimpleNamespace(returncode=1, stdout=b"PRIVATE", stderr=b"Safe failure"),
                       SimpleNamespace(returncode=0, stdout=b"not json", stderr=b""),
                       SimpleNamespace(returncode=0, stdout=b"{}", stderr=b""),
                       SimpleNamespace(returncode=0, stdout=b"x" * (launcher.MAX_OUTPUT + 1), stderr=b"")):
            with patch.object(launcher.subprocess, "run", return_value=result):
                with self.assertRaises(launcher.LaunchError):
                    launcher.collect(SOURCE, ["reader"], "export")
        with patch.object(launcher.subprocess, "run", side_effect=subprocess.TimeoutExpired("reader", 15)):
            with self.assertRaises(subprocess.TimeoutExpired):
                launcher.collect(SOURCE, ["reader"], "export")
        self.assertFalse(self.output.exists())

    def test_main_validation_before_network_and_single_attempt(self):
        base = ["export", "2020-01-06", "--database", str(self.database), "--output", str(self.output)]
        with patch.object(launcher.os, "geteuid", return_value=0, create=True), \
             patch.object(launcher, "download") as download:
            self.assertEqual(launcher.main(base), 1)
        download.assert_not_called()
        with patch.object(launcher.os, "geteuid", return_value=1000, create=True), \
             patch.object(launcher, "download") as download:
            self.assertEqual(launcher.main(["export", "bad"]), 1)
        download.assert_not_called()
        with patch.object(launcher.os, "geteuid", return_value=1000, create=True), \
             patch.object(launcher, "download", return_value=SOURCE) as download, \
             patch.object(launcher, "reader_command", return_value=["reader"]), \
             patch.object(launcher, "collect", return_value={"schema": 1, "observations": []}) as collect:
            self.assertEqual(launcher.main(base), 0)
            self.assertEqual(launcher.main(base), 1)
        self.assertEqual(download.call_count, 1)
        self.assertEqual(collect.call_count, 1)

    def test_worker_on_readable_fixture_and_parent_saved_file(self):
        # Linux root is intentionally refused; the separate Linux permission rehearsal
        # runs this exact worker as an unprivileged account against a protected fixture.
        if getattr(os, "geteuid", lambda: -1)() == 0:
            self.skipTest("Use the unprivileged Linux permission rehearsal")
        before = self.database.read_bytes()
        command = launcher.reader_command(self.database, "export", ["2020-01-06"], "meshpoint")
        result = launcher.collect(SOURCE, command, "export")
        self.assertEqual(len(result["observations"]), 1)
        launcher.save(self.output, result)
        self.assertEqual(json.loads(self.output.read_text())["observations"][0]["rssi"], -93.5)
        self.assertEqual(before, self.database.read_bytes())


if __name__ == "__main__":
    unittest.main()
