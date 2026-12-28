"""Preserve the provisioned reporting ID on dashboard rollback to older builds."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile

import yaml

from src.config import AppConfig
from src.provisioned_identity import read_sidecar


class IdentityError(ValueError):
    """Operator-safe error. Never include config contents or parser diagnostics."""


def _insert_id(original: bytes, identity: str, saved: dict) -> bytes:
    """Insert one field without reserializing any secrets, comments or numbers."""
    text = original.decode("utf-8")
    doc = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(doc, yaml.MappingNode):
        raise IdentityError()
    devices = [v for k, v in doc.value if k.value == "device"]
    txs = [v for k, v in doc.value if k.value == "transmit"]
    if len(devices) != 1 or len(txs) != 1:
        raise IdentityError()
    node, tx = devices[0], txs[0]
    if not isinstance(node, yaml.MappingNode) or not isinstance(tx, yaml.MappingNode):
        raise IdentityError()
    if sum(k.value == "node_id" for k, _ in tx.value) != 1:
        raise IdentityError()
    if not node.value:
        raise IdentityError()
    # Anchored/merged mappings may affect a different section or another device.
    if any(isinstance(t, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken))
           for t in yaml.scan(text)):
        raise IdentityError()
    if "device_id" in saved["device"]:
        # A previous attempt may have been interrupted after the atomic rename.
        if saved["device"]["device_id"] != identity:
            raise IdentityError()
        return original
    first = node.value[0][0].start_mark
    newline = "\r\n" if "\r\n" in text else "\n"
    suffix = ", " if node.flow_style else newline + " " * first.column
    out = text[:first.index] + '"device_id": ' + json.dumps(identity) + suffix + text[first.index:]
    saved["device"]["device_id"] = identity
    if yaml.safe_load(out) != saved:
        raise IdentityError()
    return out.encode("utf-8")


def _version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


def _replace(
    path: Path, info: os.stat_result, original: bytes, data: bytes, identity: str,
) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".rollback-id-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            if os.name == "posix":
                current = os.fstat(f.fileno())
                if (current.st_uid, current.st_gid) != (info.st_uid, info.st_gid):
                    os.fchown(f.fileno(), info.st_uid, info.st_gid)
                os.fchmod(f.fileno(), stat.S_IMODE(info.st_mode) & 0o777)
            os.fsync(f.fileno())
        if (_version(path.lstat()) != _version(info) or path.read_bytes() != original or
                read_sidecar(path) != identity):
            raise IdentityError()
        os.replace(name, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def prepare_rollback_identity(cfg: AppConfig, *, supports_sidecar: bool) -> None:
    """Only old code needs a YAML copy, and only a pinned radio can safely use it."""
    pin = cfg.transmit.node_id
    path = cfg._provisioned_path
    if path is None or path.name != "local.yaml" or path.absolute() != path.resolve():
        raise IdentityError()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise IdentityError()
    original = path.read_bytes()
    identity = cfg.reporting_device_id
    if not identity or read_sidecar(path) != identity:
        raise IdentityError()
    saved = yaml.safe_load(original)
    if not isinstance(saved, dict):
        raise IdentityError()
    device = saved.get("device")
    tx = saved.get("transmit", {})
    if not isinstance(device, dict) or not device or not isinstance(tx, dict):
        raise IdentityError()
    if device.get("device_id", identity) != identity:
        raise IdentityError()
    if type(tx.get("node_id")) is not type(pin) or tx.get("node_id") != pin:
        raise IdentityError()
    if supports_sidecar:
        return
    if type(pin) is not int or not 0 < pin < 0xFFFFFFFF:
        raise IdentityError()
    updated = _insert_id(original, identity, saved)
    if updated != original:
        _replace(path, info, original, updated, identity)
