"""Tests for backup archive construction."""

from __future__ import annotations

import json
import sqlite3
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.backup.archive_builder import BackupArchiveBuilder


class TestBackupArchiveBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config_dir = self.root / "config"
        self.data_dir = self.root / "data"
        self.config_dir.mkdir()
        self.data_dir.mkdir()
        (self.config_dir / "local.yaml").write_text(
            "device:\n  device_id: test-device-001\n",
            encoding="utf-8",
        )
        db_path = self.data_dir / "concentrator.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE nodes (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO nodes(name) VALUES ('alpha')")
            conn.commit()
        finally:
            conn.close()
        (self.data_dir / "keys.yaml").write_text("private_key: deadbeef\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_private_state_and_linked_files_stay_out_of_archive(self) -> None:
        private = self.root / "private"
        identity = private / "plugin" / "identity.json"
        identity.parent.mkdir(parents=True)
        identity.write_bytes(b"synthetic identity")
        generation = private / "restore-generation"
        generation.write_bytes(b"synthetic generation")
        try:
            (self.data_dir / "file-link").symlink_to(identity)
            (self.data_dir / "generation-link").symlink_to(generation)
            (self.data_dir / "dir-link").symlink_to(private, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink creation requires privileges on this platform")
        with patch("src.plugins.private_state.PRIVATE_ROOT", private):
            result = BackupArchiveBuilder(
                local_config_path=self.config_dir / "local.yaml",
                data_dir=self.data_dir,
            ).build()
        self.addCleanup(result.archive_path.unlink, missing_ok=True)
        with tarfile.open(result.archive_path, "r:gz") as tar:
            files = {m.name.split("/", 1)[1] for m in tar if m.isfile()}
        expected = {"config/local.yaml", "data/keys.yaml", "data/concentrator.db"}
        self.assertEqual(files, expected | {"manifest.json"})
        self.assertEqual({entry.path for entry in result.manifest.entries}, expected)

    def test_hard_link_cannot_smuggle_private_contents_into_backup(self) -> None:
        private = self.root / "private"
        private.mkdir()
        secret = private / "identity"
        secret.write_bytes(b"fixture")
        (self.data_dir / "alias").hardlink_to(secret)
        with patch("src.plugins.private_state.PRIVATE_ROOT", private):
            with self.assertRaisesRegex(ValueError, "Hard-linked"):
                BackupArchiveBuilder(
                    local_config_path=self.config_dir / "local.yaml",
                    data_dir=self.data_dir,
                ).build()

    def test_explicit_config_inside_private_state_is_rejected(self) -> None:
        with patch("src.plugins.private_state.PRIVATE_ROOT", self.config_dir):
            with self.assertRaisesRegex(ValueError, "private plugin storage"):
                BackupArchiveBuilder(
                    local_config_path=self.config_dir / "local.yaml",
                    data_dir=self.data_dir,
                ).build()

    def test_builds_tar_with_manifest_and_files(self) -> None:
        builder = BackupArchiveBuilder(
            meshpoint_root=self.root,
            local_config_path=self.config_dir / "local.yaml",
            data_dir=self.data_dir,
            database_path="data/concentrator.db",
            device_id="test-device-001",
            device_name="Lab Meshpoint",
        )
        # Excluded trees and files never enter the archive, but nested names do.
        (self.data_dir / "pre-restore-stash-old").mkdir()
        (self.data_dir / "pre-restore-stash-old" / "secret").write_text("excluded")
        (self.data_dir / "backup-staging-file").write_text("excluded")
        nested = self.data_dir / "plugin" / "backup-staging"
        nested.mkdir(parents=True)
        (nested / "keep").write_text("included")
        result = builder.build()
        try:
            with tarfile.open(result.archive_path, "r:gz") as tar:
                names = tar.getnames()
                bundle_dirs = {n.split("/")[0] for n in names if "/" in n}
                self.assertEqual(len(bundle_dirs), 1)
                prefix = next(iter(bundle_dirs))
                manifest_member = f"{prefix}/manifest.json"
                self.assertIn(manifest_member, names)
                manifest = json.loads(
                    tar.extractfile(manifest_member).read().decode("utf-8"),
                )
                self.assertEqual(manifest["device_id"], "test-device-001")
                paths = {entry["path"] for entry in manifest["entries"]}
                self.assertIn("config/local.yaml", paths)
                self.assertIn("data/concentrator.db", paths)
                self.assertIn("data/keys.yaml", paths)
                self.assertIn("data/plugin/backup-staging/keep", paths)
                self.assertNotIn("data/pre-restore-stash-old/secret", paths)
                self.assertNotIn("data/backup-staging-file", paths)
        finally:
            try:
                result.archive_path.unlink(missing_ok=True)
            except PermissionError:
                pass


if __name__ == "__main__":
    unittest.main()
