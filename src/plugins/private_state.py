"""Host-managed storage outside the trees copied or replaced by backup restore.

The installer and restore worker run this file with isolated system Python.
Keep their path independent of plugin code, application config and the venv.
"""
from __future__ import annotations

import os
import re
import secrets
import stat
import sys
import tempfile
from pathlib import Path

PRIVATE_ROOT = Path("/var/lib/meshpoint-private")
ROOT_UID = 0
_MARKER = "restore-generation"


def require_backup_path(path: Path, *, tree: bool = False) -> None:
    """Keep backup sources and restore destinations outside private storage."""
    resolved = path.resolve()
    private = PRIVATE_ROOT.resolve()
    if resolved.is_relative_to(private) or (tree and private.is_relative_to(resolved)):
        raise ValueError("Backup path overlaps private plugin storage")


def require_unlinked_state() -> None:
    """A hard link in the data tree looks like an ordinary file to copy2/cp."""
    if not PRIVATE_ROOT.exists():
        return

    def inspect(directory: Path) -> None:
        for item in directory.iterdir():
            info = item.lstat()
            if stat.S_ISDIR(info.st_mode):
                inspect(item)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                raise ValueError("Hard-linked files in private plugin storage")

    inspect(PRIVATE_ROOT)


def _check(path: Path, mode: int, uid: int, gid: int) -> None:
    info = path.lstat()
    if (info.st_mode, info.st_uid, info.st_gid) != (mode, uid, gid):
        raise PermissionError("Unsafe private plugin storage")


def _read_generation(gid: int) -> str:
    _check(PRIVATE_ROOT, stat.S_IFDIR | 0o750, ROOT_UID, gid)
    marker = PRIVATE_ROOT / _MARKER
    _check(marker, stat.S_IFREG | 0o640, ROOT_UID, gid)
    with marker.open("rb") as stream:
        raw = stream.read(66)
    if not re.fullmatch(rb"[0-9a-f]{64}\n", raw):
        raise ValueError("Invalid plugin restore generation")
    return raw[:-1].decode("ascii")


def plugin_state(name: str) -> tuple[Path, str]:
    """Return both registration values together or fail that plugin closed."""
    from src.plugins.manifest import _SLUG_RE

    if not _SLUG_RE.fullmatch(name):
        raise ValueError("Invalid plugin name")
    uid, gid = os.geteuid(), os.getegid()
    generation = _read_generation(gid)
    parent = PRIVATE_ROOT / "plugins"
    _check(parent, stat.S_IFDIR | 0o700, uid, gid)
    directory = parent / name
    directory.mkdir(mode=0o700, exist_ok=True)
    _check(directory, stat.S_IFDIR | 0o700, uid, gid)
    return directory, generation


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_generation(gid: int) -> None:
    # Only report success after both the contents and the rename are durable.
    fd, temporary = tempfile.mkstemp(dir=PRIVATE_ROOT, prefix=".generation-")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchown(fd, ROOT_UID, gid)
            os.fchmod(fd, 0o640)
            stream.write((secrets.token_hex(32) + "\n").encode("ascii"))
            stream.flush()
            os.fsync(fd)
        os.replace(temporary, PRIVATE_ROOT / _MARKER)
        _sync_dir(PRIVATE_ROOT)
    finally:
        Path(temporary).unlink(missing_ok=True)


def provision(uid: int, gid: int) -> None:
    """Create the host layout without changing a valid generation on upgrade."""
    for path, owner, mode in (
        (PRIVATE_ROOT, ROOT_UID, 0o750),
        (PRIVATE_ROOT / "plugins", uid, 0o700),
    ):
        try:
            path.mkdir(mode=mode)
        except FileExistsError:
            pass
        else:
            os.chown(path, owner, gid)
            path.chmod(mode)
            _sync_dir(path.parent)
        _check(path, stat.S_IFDIR | mode, owner, gid)
    try:
        _read_generation(gid)
    except FileNotFoundError:
        _write_generation(gid)


def main() -> None:
    import grp
    import pwd

    uid = pwd.getpwnam("meshpoint").pw_uid
    gid = grp.getgrnam("meshpoint").gr_gid
    if sys.argv[1:] == ["ensure"]:
        provision(uid, gid)
        return
    if len(sys.argv) != 4 or sys.argv[1] not in ("check", "rotate"):
        raise SystemExit("expected ensure or {check|rotate} CONFIG DATA")
    require_backup_path(Path(sys.argv[2]))
    require_backup_path(Path(sys.argv[3]), tree=True)
    # A git-only update can miss both install hooks. Bootstrap only an
    # absent tree, never repair a missing marker during a restore.
    if sys.argv[1] == "check" and not PRIVATE_ROOT.exists():
        provision(uid, gid)
    _read_generation(gid)
    _check(PRIVATE_ROOT / "plugins", stat.S_IFDIR | 0o700, uid, gid)
    if sys.argv[1] == "check":
        require_unlinked_state()
    else:
        _write_generation(gid)


if __name__ == "__main__":
    main()
