"""Path resolution helpers for backup and restore."""

from __future__ import annotations

import os
import re
from pathlib import Path

from src.config import _get_local_yaml_path
from src.plugins.private_state import require_backup_path

_EXCLUDED_DATA_DIR_PATTERN = re.compile(
    r"^(restore-incoming|backup-staging|pre-restore-stash-)"
)

MAX_UPLOAD_BYTES = 500 * 1024 * 1024


def resolve_meshpoint_root() -> Path:
    """Return the Meshpoint install root (``MESHPOINT_DIR`` or cwd)."""
    return Path(os.environ.get("MESHPOINT_DIR", ".")).resolve()


def resolve_local_config_path() -> Path:
    """Resolved ``local.yaml`` path (honours ``CONCENTRATOR_CONFIG``)."""
    path = _get_local_yaml_path()
    require_backup_path(path)
    return path


def resolve_data_dir(database_path: str) -> Path:
    """Parent directory of the SQLite database file."""
    data_dir = Path(database_path).resolve().parent
    require_backup_path(data_dir, tree=True)
    return data_dir


def is_excluded_data_relative(relative_parts: tuple[str, ...]) -> bool:
    """True when a ``data/`` subtree should not be included in backups."""
    if not relative_parts:
        return False
    head = relative_parts[0]
    return bool(_EXCLUDED_DATA_DIR_PATTERN.match(head))


def iter_included_data_files(data_dir: Path):
    """Yield backup files without descending into excluded top-level trees."""
    require_backup_path(data_dir, tree=True)
    for dirpath, dirnames, filenames in os.walk(data_dir):
        base = Path(dirpath)
        if base == data_dir:
            dirnames[:] = [name for name in dirnames
                          if not is_excluded_data_relative((name,))]
        for name in filenames:
            path = base / name
            # Preserve the old exclusion of top-level files as well as folders.
            if is_excluded_data_relative(path.relative_to(data_dir).parts):
                continue
            # os.walk skips directory links, but copy2 follows file links.
            if not path.is_symlink() and path.is_file():
                yield path


def restore_finish_script(meshpoint_root: Path | None = None) -> Path:
    root = meshpoint_root or resolve_meshpoint_root()
    return root / "scripts" / "restore_finish.sh"


def launch_restore_finish_script(meshpoint_root: Path | None = None) -> Path:
    root = meshpoint_root or resolve_meshpoint_root()
    return root / "scripts" / "launch_restore_finish.sh"


def restore_incoming_dir(data_dir: Path) -> Path:
    return data_dir / "restore-incoming"
