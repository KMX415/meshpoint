"""Backup walkers prune excluded trees before touching their contents."""
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from src.backup.paths import iter_included_data_files
from src.api.routes import backup_routes
from src.config import AppConfig


def test_prunes_only_top_level_exclusions_and_estimate(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "keep").write_bytes(b"123")
    (data / "pre-restore-stash-file").write_bytes(b"excluded")
    for name in ["restore-incoming", "backup-staging", "pre-restore-stash-old"]:
        (data / name).mkdir()
        (data / name / "large").write_bytes(b"excluded")
    nested = data / "plugin" / "backup-staging"
    nested.mkdir(parents=True)
    (nested / "keep").write_bytes(b"4567")
    (data / "concentrator.db-wal").write_bytes(b"sidecar")
    real_scandir = os.scandir
    visited = []
    def scandir(path):
        visited.append(Path(path))
        return real_scandir(path)
    config = AppConfig()
    config.storage.database_path = str(data / "concentrator.db")
    with patch("src.backup.paths.os.scandir", side_effect=scandir), \
            patch.object(backup_routes, "resolve_local_config_path", return_value=tmp_path / "absent.yaml"):
        assert backup_routes._estimate_backup_bytes(config) == 7
    assert nested in visited
    assert data / "restore-incoming" not in visited
    assert data / "backup-staging" not in visited
    assert data / "pre-restore-stash-old" not in visited


def test_broken_symlink_is_skipped(tmp_path):
    link = tmp_path / "broken"
    try:
        link.symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("Symlink creation requires privileges on this platform")
    assert list(iter_included_data_files(tmp_path)) == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
def test_fifo_is_skipped(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    assert list(iter_included_data_files(tmp_path)) == []
