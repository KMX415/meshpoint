"""Host storage contract, using only a disposable tree and the current user."""
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from src.plugins import private_state as state


@unittest.skipUnless(os.name == "posix", "Linux service permissions required")
class TestPrivatePluginState(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "private"
        self.marker = self.root / "restore-generation"
        self.uid, self.gid = os.geteuid(), os.getegid()
        self.enterContext(patch.object(state, "PRIVATE_ROOT", self.root))
        self.enterContext(patch.object(state, "ROOT_UID", self.uid))
        state.provision(self.uid, self.gid)

    def test_provision_and_upgrade_preserve_separate_directories_and_generation(self):
        self.assertFalse(list((self.root / "plugins").iterdir()))
        directory, generation = state.plugin_state("app-one")
        self.assertRegex(generation, r"^[a-f0-9]{64}$")
        for path, mode in ((self.root, 0o750), (self.marker, 0o640),
                           (directory.parent, 0o700), (directory, 0o700)):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
        (directory / "identity").write_text("fixture")
        state.provision(self.uid, self.gid)
        self.assertEqual(state.plugin_state("app-one"), (directory, generation))
        other, epoch = state.plugin_state("app-two")
        self.assertEqual(epoch, generation)
        self.assertNotEqual(directory, other)
        self.assertFalse((other / "identity").exists())
        self.assertEqual((directory / "identity").read_text(), "fixture")

    def test_missing_or_corrupt_marker_cannot_be_recreated_by_plugin_load(self):
        self.marker.unlink()
        with self.assertRaises(FileNotFoundError):
            state.plugin_state("example")
        self.assertFalse(self.marker.exists())
        self.marker.write_bytes(b"truncated")
        self.marker.chmod(0o640)
        with self.assertRaises(ValueError):
            state.plugin_state("example")
        with self.assertRaises(ValueError):
            state.provision(self.uid, self.gid)
        self.assertFalse((self.root / "plugins/example").exists())

    def test_rejects_unsafe_names_links_and_writable_marker(self):
        for name in ("..", "/tmp", "../other", "two/apps", "app\n"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                state.plugin_state(name)
        other, _ = state.plugin_state("other")
        (other.parent / "linked").symlink_to(other)
        with self.assertRaises(PermissionError):
            state.plugin_state("linked")
        other.chmod(0o755)
        with self.assertRaises(PermissionError):
            state.plugin_state("other")
        self.marker.chmod(0o660)
        with self.assertRaises(PermissionError):
            state.plugin_state("example")
        self.marker.unlink()
        self.marker.symlink_to(other)
        with self.assertRaises(PermissionError):
            state.provision(self.uid, self.gid)

    def test_file_sync_failure_leaves_original_and_cleans_temporary(self):
        before = self.marker.read_bytes()
        with patch.object(os, "fsync", side_effect=OSError), self.assertRaises(OSError):
            state._write_generation(self.gid)
        self.assertEqual(self.marker.read_bytes(), before)
        self.assertFalse(list(self.root.glob(".generation-*")))

    def test_directory_sync_failure_propagates_without_reverting_new_marker(self):
        before = self.marker.read_bytes()
        with patch.object(state, "_sync_dir", side_effect=OSError), self.assertRaises(OSError):
            state._write_generation(self.gid)
        self.assertNotEqual(self.marker.read_bytes(), before)
        self.assertEqual(state.plugin_state("example")[1], self.marker.read_text().strip())
