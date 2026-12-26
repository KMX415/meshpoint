"""Select the installed radio platform before an upgrade can restart Meshpoint.

Run with the installed venv's Python in isolated mode. Never source local.yaml
as shell code or import the application while its dependencies are changing.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

import yaml

ROOT = Path("/opt/meshpoint")
UNIT = Path("/etc/systemd/system/meshpoint.service")
PROVISION = Path("/etc/meshpoint/pimesh.json")
HAT = Path("/proc/device-tree/hat/product")
TEMPLATES = {
    "gateway": "meshpoint.service",
    "node": "meshpoint-node.service",
    "pimesh": "meshpoint-pimesh.service",
}


def installed_platform(requested: str = "auto") -> str:
    local = ROOT / "config/local.yaml"
    if (local.exists() or local.is_symlink()) and not local.is_file():
        raise ValueError("Cannot resolve local.yaml")
    if local.is_file():
        try:
            saved = yaml.safe_load(local.read_text())
        except yaml.YAMLError:
            # Parser exceptions may contain secrets from the source document.
            raise ValueError("Cannot read the platform from local.yaml") from None
        if not isinstance(saved, dict):
            raise ValueError("Expected a configuration mapping in local.yaml")
    else:
        saved = {}
    device = saved.get("device", {})
    capture = saved.get("capture", {})
    if not isinstance(device, dict) or not isinstance(capture, dict):
        raise ValueError("Invalid device or capture settings")
    platform = device.get("platform")
    board = device.get("radio_hat", "")
    sources = capture.get("sources", [])
    if (
        ("platform" in device and platform not in ("gateway", "node"))
        or not isinstance(board, str)
        or not isinstance(sources, list)
    ):
        raise ValueError("Invalid radio platform settings")

    # PiMesh also uses platform=node and, in Meshtastic mode, meshtasticd.
    if PROVISION.exists() or PROVISION.is_symlink() or board.startswith("pimesh-"):
        if not PROVISION.is_file():
            raise ValueError("Missing PiMesh provision record")
        record = json.loads(PROVISION.read_text())
        if (
            not isinstance(record, dict)
            or record.get("schema") != 1
            or record.get("board") not in ("pimesh-v1", "pimesh-v2")
            or (local.exists() and (platform != "node" or record["board"] != board))
        ):
            raise ValueError("PiMesh provisioning and saved platform disagree")
        detected = "pimesh"
    elif platform == "node":
        if "concentrator" in sources or "meshtasticd" not in sources:
            raise ValueError("Check WisMesh capture sources before upgrading")
        detected = "node"
    elif (
        ("meshtasticd" in sources and "concentrator" not in sources)
        or (HAT.is_file() and b"6421" in HAT.read_bytes())
    ):
        raise ValueError("Check device.platform and WisMesh capture settings before upgrading")
    else:
        # Older gateway configurations predate device.platform.
        if platform is None and UNIT.is_file():
            unit = UNIT.read_bytes()
            if b"meshtasticd.service" in unit or b"meshpoint-radio-boot.service" in unit:
                raise ValueError("Missing node configuration. Check local.yaml before upgrading")
        detected = "gateway"
    if requested not in ("auto", detected):
        raise ValueError("Requested platform conflicts with this installation. Migrate explicitly first.")
    return detected


def activate(platform: str) -> None:
    scripts = ROOT / "scripts"
    wanted = (scripts / TEMPLATES[platform]).read_bytes()
    current = UNIT.read_bytes() if UNIT.exists() else None
    if UNIT.is_symlink():
        raise ValueError("Check the linked Meshpoint unit before upgrading")
    if current != wanted:
        # Repair the stock gateway unit left by older updaters on nodes.
        # Never silently discard an operator's custom radio startup commands.
        stock_gateway = (scripts / TEMPLATES["gateway"]).read_bytes()
        if current is not None and platform != "gateway" and current != stock_gateway:
            raise ValueError("Check the custom Meshpoint unit before upgrading")
        with tempfile.NamedTemporaryFile(dir=UNIT.parent, delete=False) as tmp:
            tmp.write(wanted)
        try:
            os.chmod(tmp.name, 0o644)
            os.replace(tmp.name, UNIT)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    elif platform == "gateway":
        return

    # Reload on node retries too: disk may be correct after an interrupted
    # attempt while the manager still has the gateway ExecStopPost loaded.
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    if platform == "gateway":
        return
    required = "meshtasticd.service" if platform == "node" else "meshpoint-radio-boot.service"
    result = subprocess.run(
        ["systemctl", "show", "meshpoint.service",
         "--property=LoadState,After,Wants,ExecStartPre,ExecStopPost"],
        check=True, capture_output=True, text=True,
    )
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if (
        props.get("LoadState") != "loaded"
        or "reset_concentrator.sh" in result.stdout
        or any(required not in props.get(key, "").split() for key in ("After", "Wants"))
    ):
        raise ValueError("Unsafe Meshpoint unit. Check systemd overrides before restarting.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--platform", default="auto", choices=["auto", *TEMPLATES])
    parser.add_argument("--activate", action="store_true")
    args = parser.parse_args()
    try:
        chosen = installed_platform(args.platform)
        if args.activate:
            activate(chosen)
        print(chosen)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Upgrade stopped: {error}") from None
