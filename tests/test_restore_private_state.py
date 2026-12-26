"""Exercise the detached restore in a disposable Linux tree with no host actions."""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from src.plugins import private_state

ROOT = Path(__file__).resolve().parents[1]

# Kill only the child Bash process, immediately after the first live overwrite.
STUBS = r"""
logger() { :; }
date() { echo 20260101T120000Z; }
fake_systemctl() {
    echo "$1" >> calls
    case "$1" in
        stop) [[ "$FAULT" != stop ]] ;;
        show) if [[ "$FAULT" == active ]]; then echo active; else echo inactive; fi ;;
    esac
}
cp() {
    command cp "$@" || return
    if [[ "$FAULT" == interrupt && "$3" == "$CONCENTRATOR_CONFIG" ]]; then
        kill -KILL "$BASHPID"
    fi
}
"""


@unittest.skipUnless(sys.platform == "linux" and shutil.which("flock"), "Linux restore tools required")
class TestPrivateStateRestore(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "config/local.yaml"
        self.data = self.root / "data/live"
        for target in (self.config, self.data):
            target.parent.mkdir()
            target.write_text("before")

        # Only the copied helper sees the test account and temporary private root.
        private = self.root / "private"
        self.helper = self.root / "src/plugins/private_state.py"
        self.helper.parent.mkdir(parents=True)
        helper = (ROOT / "src/plugins/private_state.py").read_text()
        for original, replacement in (
            ('PRIVATE_ROOT = Path("/var/lib/meshpoint-private")', f"PRIVATE_ROOT = Path({str(private)!r})"),
            ('pwd.getpwnam("meshpoint").pw_uid', "os.geteuid()"),
            ('grp.getgrnam("meshpoint").gr_gid', "os.getegid()"),
            ("ROOT_UID = 0", "ROOT_UID = os.geteuid()"),
        ):
            self.assertIn(original, helper)
            helper = helper.replace(original, replacement)
        self.helper.write_text(helper)
        subprocess.run(["/usr/bin/python3", "-I", "-B", self.helper, "ensure"], check=True, timeout=10)
        self.marker = private / "restore-generation"
        self.original = self.marker.read_text()
        self.secret = private / "plugins/example/identity"
        self.secret.parent.mkdir(mode=0o700)
        self.secret.write_text("private fixture")

    def finish(self, fault=""):
        bundle = self.root / f"bundle-{fault}"
        for name in ("config/local.yaml", "data/live", "manifest.json"):
            if name == "manifest.json" and fault == "layout":
                continue
            path = bundle / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("restored")
        if fault == "old-data":
            (bundle / "data/restore-generation").write_text(self.original)
            alias = bundle / "data/plugins/example/identity"
            alias.parent.mkdir(parents=True)
            alias.write_text("obsolete")
        with tarfile.open(self.root / "backup.tar.gz", "w:gz") as archive:
            archive.add(bundle, "bundle")

        script = (ROOT / "scripts/restore_finish.sh").read_text()
        script = script.replace("/usr/bin/systemctl", "fake_systemctl").replace("/bin/chown", ":")
        script = script.replace("/run/meshpoint-restore.lock", "restore.lock")
        script = script.replace("/tmp/meshpoint-restore-extract.", "./extract.")
        self.assertNotIn("/run/", script)
        self.assertNotIn("/bin/systemctl", script)
        self.assertNotIn("/bin/chown", script)
        result = subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "-s", "--", "backup.tar.gz"],
            cwd=self.root, input=STUBS + script, capture_output=True, text=True, timeout=15,
            env={"PATH": os.defpath, "MESHPOINT_DIR": str(self.root), "FAULT": fault,
                 "CONCENTRATOR_CONFIG": str(self.config), "MESHPOINT_SERVICE": "fixture"},
        )
        self.assertEqual(self.secret.read_text(), "private fixture")
        self.assertNotIn(self.original.strip(), result.stdout + result.stderr)
        for file in self.data.parent.glob("pre-restore-stash-*/**/*"):
            if file.is_file():
                self.assertNotIn(b"private fixture", file.read_bytes())
                self.assertNotIn(self.original.strip().encode(), file.read_bytes())
        return result

    def test_git_only_upgrade_can_restore_but_missing_existing_marker_blocks(self):
        self.marker.unlink()
        result = self.finish("missing")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "calls").exists())
        self.assertFalse(self.marker.exists())

        # Simulate a pre-feature installation with no private tree at all.
        self.marker.parent.rename(self.root / "aside")
        self.secret = self.root / "aside/plugins/example/identity"
        result = self.finish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.marker.read_text(), self.original)

    def test_linked_private_state_is_never_stashed(self):
        (self.data.parent / "alias").hardlink_to(self.secret)
        result = self.finish()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.marker.read_text(), self.original)
        self.assertFalse(list(self.data.parent.glob("pre-restore-stash-*")))

    def test_old_data_tree_cannot_supply_a_private_directory_or_generation(self):
        with patch.object(private_state, "PRIVATE_ROOT", self.marker.parent), \
                patch.object(private_state, "ROOT_UID", os.geteuid()):
            before_dir, before_gen = private_state.plugin_state("example")
            # No plugin is running during the restore.
            result = self.finish("old-data")
            self.assertEqual(result.returncode, 0, result.stderr)
            directory, generation = private_state.plugin_state("example")
        self.assertEqual((self.data.parent / "restore-generation").read_text(), self.original)
        self.assertEqual(directory, before_dir)
        self.assertEqual((directory / "identity").read_text(), "private fixture")
        self.assertNotEqual(generation, before_gen)
        self.assertEqual(generation, self.marker.read_text().strip())

    def test_second_restore_cannot_stop_the_service_or_rotate(self):
        import fcntl

        with (self.root / "restore.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.finish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("another restore is in progress", result.stdout)
        self.assertFalse((self.root / "calls").exists())
        self.assertEqual(self.marker.read_text(), self.original)

    def test_pre_apply_failures_leave_generation_and_live_files_alone(self):
        for fault in ("stop", "active", "layout", "rotation"):
            with self.subTest(fault=fault):
                if fault == "rotation":
                    # Let preflight succeed, then fail just before atomic replacement.
                    self.helper.write_text(self.helper.read_text().replace(
                        "os.replace(temporary, PRIVATE_ROOT / _MARKER)", "raise SystemExit(19)",
                    ))
                result = self.finish(fault)
                self.assertNotEqual(result.returncode, 0)
                if fault == "rotation":
                    self.assertEqual(result.returncode, 19, result.stderr)
                self.assertEqual(self.marker.read_text(), self.original)
                self.assertEqual(self.config.read_text(), "before")
                self.assertEqual(self.data.read_text(), "before")

    def test_interrupted_apply_and_successful_retry_each_invalidate_old_state(self):
        result = self.finish("interrupt")
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        self.assertEqual(self.config.read_text(), "restored")
        self.assertEqual(self.data.read_text(), "before")
        interrupted = self.marker.read_text()
        self.assertNotEqual(interrupted, self.original)

        result = self.finish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(self.marker.read_text(), {self.original, interrupted})
        self.assertEqual(self.data.read_text(), "restored")
        stashes = self.data.parent.glob("pre-restore-stash-*/config/local.yaml")
        self.assertCountEqual([file.read_text() for file in stashes], ["before", "restored"])
        self.assertEqual((self.root / "calls").read_text().splitlines()[-1], "start")
