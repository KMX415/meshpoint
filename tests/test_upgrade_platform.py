"""Exercise the upgrade selector and service handoff on a synthetic install."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from unittest.mock import Mock, call

import pytest

from scripts import upgrade_platform as upgrade

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
WISMESH = """device: {platform: node}
capture:
  sources: [meshtasticd]
  meshtasticd: {preset: lora-RAK6421-13302-slot1.yaml}
radio: {region: US, spreading_factor: 11}
transmit: {enabled: true}
"""


@pytest.fixture
def host(tmp_path, monkeypatch):
    for name, path in (
        ("ROOT", tmp_path), ("UNIT", tmp_path / "meshpoint.service"),
        ("PROVISION", tmp_path / "pimesh.json"), ("HAT", tmp_path / "hat"),
    ):
        monkeypatch.setattr(upgrade, name, path)
    (tmp_path / "config").mkdir()
    (tmp_path / "scripts").mkdir()
    for template in upgrade.TEMPLATES.values():
        shutil.copyfile(SCRIPTS / template, tmp_path / "scripts" / template)
    local = tmp_path / "config/local.yaml"
    local.write_text(WISMESH)
    upgrade.UNIT.write_bytes((SCRIPTS / "meshpoint.service").read_bytes())
    return local


def systemd(monkeypatch, dependency="meshtasticd.service"):
    manager = Mock()
    manager.return_value.stdout = (
        f"LoadState=loaded\nAfter=network-online.target {dependency}\nWants={dependency}\n"
    )
    monkeypatch.setattr(upgrade.subprocess, "run", manager)
    return manager


def test_wismesh_repairs_gateway_unit_before_restart_and_rechecks_on_retry(host, monkeypatch):
    manager = systemd(monkeypatch)
    before = host.read_bytes()
    assert b"reset_concentrator.sh --hold" in upgrade.UNIT.read_bytes()
    for _ in range(2):
        platform = upgrade.installed_platform()
        assert platform == "node"
        upgrade.activate(platform)
        assert upgrade.UNIT.read_bytes() == (SCRIPTS / "meshpoint-node.service").read_bytes()
        assert host.read_bytes() == before
        assert manager.call_args_list[0] == call(["systemctl", "daemon-reload"], check=True)
        assert manager.call_args_list[1].args[0][:3] == ["systemctl", "show", "meshpoint.service"]
        assert manager.call_count == 2
        manager.reset_mock()


@pytest.mark.parametrize("problem", ["reset", "no ordering", "missing service", "reload"])
def test_unsafe_loaded_unit_stops_upgrade(host, monkeypatch, problem):
    manager = systemd(monkeypatch)
    if problem == "reload":
        manager.side_effect = subprocess.CalledProcessError(1, ["systemctl", "daemon-reload"])
    elif problem == "reset":
        manager.return_value.stdout += "ExecStopPost=/opt/meshpoint/scripts/reset_concentrator.sh --hold"
    elif problem == "no ordering":
        manager.return_value.stdout += "After=network-online.target\n"
    else:
        manager.return_value.stdout += "LoadState=not-found\n"
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        upgrade.activate(upgrade.installed_platform())


def test_custom_unit_and_ambiguous_configuration_are_preserved(host, monkeypatch):
    manager = systemd(monkeypatch)
    upgrade.UNIT.write_text("custom unit")
    with pytest.raises(ValueError, match="custom"):
        upgrade.activate("node")
    assert upgrade.UNIT.read_text() == "custom unit"
    with pytest.raises(ValueError):
        upgrade.installed_platform("gateway")
    for broken in (
        "device: [private-value", "device: {platform: unknown}", "device: {platform: node}",
        "capture: {sources: [meshtasticd]}", WISMESH.replace("meshtasticd]", "concentrator]"),
    ):
        host.write_text(broken)
        with pytest.raises(ValueError) as err:
            upgrade.installed_platform()
        assert "private-value" not in str(err.value)
    host.unlink()
    upgrade.UNIT.write_bytes((SCRIPTS / "meshpoint-node.service").read_bytes())
    with pytest.raises(ValueError):
        upgrade.installed_platform()
    manager.assert_not_called()


@pytest.mark.parametrize("board,source", [("pimesh-v1", "meshtasticd"), ("pimesh-v2", "meshcore_usb")])
def test_pimesh_requires_matching_provision_and_keeps_boot_order(host, monkeypatch, board, source):
    manager = systemd(monkeypatch, "meshpoint-radio-boot.service")
    host.write_text(f"device: {{platform: node, radio_hat: {board}}}\ncapture: {{sources: [{source}]}}")
    with pytest.raises(ValueError, match="PiMesh"):
        upgrade.installed_platform()
    upgrade.PROVISION.write_text(json.dumps({"schema": 1, "board": board}))
    platform = upgrade.installed_platform()
    assert platform == "pimesh"
    upgrade.activate(platform)
    assert upgrade.UNIT.read_bytes() == (SCRIPTS / "meshpoint-pimesh.service").read_bytes()
    assert manager.call_count == 2
    host.write_text(WISMESH)
    with pytest.raises(ValueError, match="PiMesh"):
        upgrade.installed_platform()


def test_existing_and_legacy_gateways_retain_reset_hooks(host, monkeypatch):
    manager = systemd(monkeypatch)
    for device in ("", "device: {platform: gateway}"):
        host.write_text("capture: {sources: [concentrator]}\n" + device)
        assert upgrade.installed_platform() == "gateway"
        upgrade.activate("gateway")
        assert b"reset_concentrator.sh --hold" in upgrade.UNIT.read_bytes()
    manager.assert_not_called()
    upgrade.HAT.write_bytes(b"RAK6421\0")
    with pytest.raises(ValueError, match="WisMesh"):
        upgrade.installed_platform()


def test_installer_respects_saved_platform_before_hardware_detection(host):
    bash = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")
    if not bash or not Path(bash).exists():
        pytest.skip("Requires bash")
    text = (SCRIPTS / "install.sh").read_text(encoding="utf-8")
    block = text[text.index("_detect_install_platform()"):text.index("# Detect upgrade vs")]
    block = block.replace("/proc/device-tree/hat/product", "hat").replace("/etc/meshpoint/pimesh.json", "pimesh.json")
    # Only the selection function runs. No installation or host tools.
    block = block.replace('"${MESHPOINT_DIR}/venv/bin/python"', "select_saved")
    stub = """
set -e
MESHPOINT_DIR=. SCRIPT_DIR=. PLATFORM=auto
info() { :; }
fail() { exit 1; }
select_saved() { echo node; }
"""
    def detect():
        result = subprocess.run(
            [bash, "--noprofile", "--norc", "-s"],
            input=stub + block + '\necho "$INSTALL_PLATFORM"\n',
            cwd=upgrade.ROOT, capture_output=True, text=True, check=True, timeout=10,
        )
        return result.stdout.strip()

    assert detect() == "node"
    host.unlink()
    assert detect() == "gateway"
    upgrade.HAT.write_bytes(b"RAK6421\0")
    assert detect() == "node"
    upgrade.PROVISION.touch()
    assert detect() == "pimesh"
    assert "--exclude='/config/local.yaml'" in text
    assert "--exclude='/config/.wismesh-meshtastic-pending'" in text


@pytest.mark.parametrize("platform,installer", [
    ("node", "install_meshtasticd.sh"), ("pimesh", "install_pimesh.sh"), ("gateway", ""),
])
@pytest.mark.parametrize("fresh", [True, False])
def test_manual_service_activation_order(host, platform, installer, fresh):
    bash = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")
    if not bash or not Path(bash).exists():
        pytest.skip("Requires bash")
    if fresh:
        host.unlink()
    text = (SCRIPTS / "install.sh").read_text(encoding="utf-8")
    block = text[text.index("SERVICE_READY=0"):text.index("systemctl enable meshpoint\n")]
    block = block.replace('"${MESHPOINT_DIR}/venv/bin/python"', "activate")
    stub = """
set -eu
MESHPOINT_DIR=. SCRIPT_DIR=. INSTALL_PLATFORM=$1
info() { :; }
activate() { echo "activate $*"; }
cp() { echo "copy $1"; }
systemctl() { echo "$*"; }
bash() {
    echo "provision $1"
    if [[ $INSTALL_PLATFORM == pimesh ]]; then : > config/local.yaml; fi
}
"""
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-s", "--", platform],
        input=stub + block, cwd=upgrade.ROOT, capture_output=True, text=True,
        check=True, timeout=10,
    )
    provision = [f"provision ./scripts/{installer}"] if installer else []
    if fresh:
        expected = provision + [f"copy ./scripts/{upgrade.TEMPLATES[platform]}", "daemon-reload"]
    else:
        expected = [f"activate -I -B ./scripts/upgrade_platform.py --platform {platform} --activate"] + provision
    assert result.stdout.splitlines() == expected
