"""Compatibility with SD cards written by scripts/provision_config.py."""

import json
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from scripts.provision_config import generate_local_config, write_config_to_rootfs
from src.api.upstream_client import UpstreamClient
from src.cli import setup_wizard
from src.config import load_config
from src.coordinator import resolve_mesh_node_id
from src.models.device_identity import DeviceIdentity, _stable_device_id

LEGACY_ID = "daada57c-5f27-4e53-b4de-610596593888"


@pytest.fixture
def provisioned(tmp_path, monkeypatch):
    cfg = generate_local_config("Synthetic", "fixture-only", 0, 0)
    local = write_config_to_rootfs(tmp_path, cfg, LEGACY_ID)
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(local))
    return local


def test_provisioned_restarts_keep_settings_auth_and_radio_identity(provisioned):
    auth = provisioned.with_name("openhop-auth.json")
    auth.write_text(json.dumps({"api_key": "second-fixture"}))
    paths = [provisioned, provisioned.with_name(".device_id"), auth]
    original = [p.read_bytes() for p in paths]
    for _ in range(2):
        cfg = load_config()
        assert cfg.reporting_device_id == LEGACY_ID
        assert cfg.device.device_id is None
        assert resolve_mesh_node_id(cfg) is None
        assert LEGACY_ID not in repr(asdict(cfg))
        assert cfg.upstream.enabled is True
        assert cfg.upstream.auth_token == "fixture-only"
        assert [p.read_bytes() for p in paths] == original


def test_explicit_yaml_id_and_radio_pin_win(provisioned):
    saved = yaml.safe_load(provisioned.read_text())
    saved["device"]["device_id"] = "existing-device"
    saved["transmit"] = {"node_id": 12345}
    provisioned.write_text(yaml.safe_dump(saved))
    cfg = load_config()
    assert cfg.reporting_device_id == "existing-device"
    assert resolve_mesh_node_id(cfg) == 12345
    assert provisioned.with_name(".device_id").read_text() == LEGACY_ID


@pytest.mark.parametrize("bad", [
    None, b"", b"broken", b"\xff" * 36, b"0" * 36,
    LEGACY_ID.replace("-4e53-", "-1e53-").encode(),
    LEGACY_ID.encode() + b"\nextra", b"x" * 1024,
])
def test_missing_or_invalid_id_cannot_authorize_reporting(provisioned, bad):
    sidecar = provisioned.with_name(".device_id")
    if bad is None:
        sidecar.unlink()
    else:
        sidecar.write_bytes(bad)
    cfg = load_config()
    assert cfg.reporting_device_id is None
    transient = DeviceIdentity(device_id=_stable_device_id(cfg.reporting_device_id))
    client = UpstreamClient(cfg.upstream, transient, settings=cfg)
    assert not client._eligible
    assert cfg.upstream.auth_token == "fixture-only"


def test_install_excludes_machine_specific_identity_and_secrets():
    root = Path(__file__).resolve().parents[1]
    installer = (root / "scripts/install.sh").read_text(encoding="utf-8")
    copy = installer.split("rsync -a ", 1)[1].split('"${SCRIPT_DIR}/"', 1)[0]
    ignored = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    for filename in (".device_id", "local.yaml", "openhop-auth.json"):
        assert f"--exclude='/config/{filename}'" in copy
        assert f"config/{filename}" in ignored


def test_sidecar_is_bound_to_its_own_local_yaml(provisioned, tmp_path, monkeypatch):
    other = provisioned.with_name("alternate.yaml")
    other.write_bytes(provisioned.read_bytes())
    assert load_config(str(other)).reporting_device_id is None
    monkeypatch.chdir(provisioned.parent.parent)
    isolated = tmp_path / "local.yaml"
    isolated.write_bytes(provisioned.read_bytes())
    assert load_config(str(isolated)).reporting_device_id is None
    assert load_config().reporting_device_id == LEGACY_ID


@pytest.mark.parametrize("explicit", [None, ""])
def test_explicit_empty_id_cannot_silently_enable_legacy_reporting(provisioned, explicit):
    saved = yaml.safe_load(provisioned.read_text())
    saved["device"]["device_id"] = explicit
    provisioned.write_text(yaml.safe_dump(saved))
    assert not load_config().reporting_device_id


def test_unreadable_or_nonregular_id_is_ignored(provisioned, monkeypatch):
    sidecar = provisioned.with_name(".device_id")
    sidecar.unlink()
    sidecar.mkdir()
    assert load_config().reporting_device_id is None
    sidecar.rmdir()
    sidecar.write_text(LEGACY_ID)
    original = Path.lstat

    def unreadable(path, *args, **kwargs):
        if path == sidecar:
            raise PermissionError
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", unreadable)
    assert load_config().reporting_device_id is None


def test_disabled_and_replaced_id_fail_closed(provisioned):
    saved = yaml.safe_load(provisioned.read_text())
    saved["upstream"]["enabled"] = False
    provisioned.write_text(yaml.safe_dump(saved))
    cfg = load_config()
    identity = DeviceIdentity(device_id=LEGACY_ID)
    assert cfg.upstream.enabled is False
    assert not UpstreamClient(cfg.upstream, identity, settings=cfg)._eligible
    cfg.upstream.enabled = True
    client = UpstreamClient(cfg.upstream, identity, settings=cfg)
    assert client._eligible
    assert client._build_heartbeat()["device_id"] == LEGACY_ID
    cfg.device.device_id = "replacement"
    assert not client._valid_settings()


@pytest.mark.parametrize("configured", [None, "configured-id"])
def test_setup_reuses_provisioned_identity_and_preserves_pins(provisioned, monkeypatch, configured):
    monkeypatch.setattr(setup_wizard, "LOCAL_CONFIG_PATH", provisioned)
    saved = yaml.safe_load(provisioned.read_text())
    if configured:
        saved["device"]["device_id"] = configured
    saved["transmit"] = {"node_id": 12345}
    changes = {}
    setup_wizard._step_device_id(changes, saved)
    merged = setup_wizard._deep_merge(saved, changes)
    assert merged["device"]["device_id"] == (configured or LEGACY_ID)
    assert merged["transmit"]["node_id"] == 12345
    assert merged["upstream"] == saved["upstream"]
