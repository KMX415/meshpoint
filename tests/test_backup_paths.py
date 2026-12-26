"""Backup walkers prune excluded trees before touching their contents."""
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from src.backup.paths import iter_included_data_files, resolve_data_dir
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


def test_private_state_cannot_overlap_configured_data(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    with patch("src.plugins.private_state.PRIVATE_ROOT", private):
        for data in (private, private / "one", tmp_path):
            with pytest.raises(ValueError, match="private plugin storage"):
                resolve_data_dir(str(data / "concentrator.db"))
            with pytest.raises(ValueError, match="private plugin storage"):
                list(iter_included_data_files(data))
        assert resolve_data_dir(str(tmp_path / "data" / "concentrator.db")) == (
            tmp_path / "data"
        ).resolve()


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
