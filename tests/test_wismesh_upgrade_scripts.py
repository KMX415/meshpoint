"""Run the radio installer and dashboard finisher in a disposable fake host."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

BASH = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")
pytestmark = pytest.mark.skipif(not BASH or not Path(BASH).is_file(), reason="Bash required")
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
APP = Path("opt/meshpoint")
CONFIG = Path("etc/meshtasticd/config.yaml")
PROFILE = CONFIG.parent / "config.d/lora-RAK6421-13300-slot2.yaml"
MARKER = APP / "config/.wismesh-meshtastic-pending"

# No host commands on PATH. Only ordinary file utilities run in the test tree.
STUBS = r"""
PATH="$PWD/empty-bin"
dirname() { command -p dirname "$@"; }
grep() { command -p grep "$@"; }
mkdir() { command -p mkdir "$@"; }
cat() { command -p cat "$@"; }
cp() { command -p cp "$@"; }
bash() { command -p bash "$@"; }
id() { echo 'meshpoint adm systemd-journal dialout'; }
logger() { :; }
chown() { :; }
curl() { :; }
gpg() { :; }
apt-get() { echo "apt $*" >> calls; }
find() { echo "find $*" >> calls; }
systemctl() { echo "systemctl $*" >> calls; }
install() { : > "${!#}"; }
private_state() { echo "state $*" >> calls; }
if [[ "$HAS_DAEMON" == 1 ]]; then meshtasticd() { :; }; fi
"""


def put(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def run(root, script, *, daemon=False, platform="node", fail=""):
    for name in ("install_meshtasticd.sh", "apply_finish.sh", "post_update.sh"):
        src = (SCRIPTS / name).read_text(encoding="utf-8")
        for prefix in ("/opt/", "/etc/", "/var/lib/", "/boot/"):
            src = src.replace(prefix, "." + prefix)
        src = src.replace("/usr/bin/systemctl", "systemctl").replace("/usr/bin/python3", "private_state")
        put(root / APP / "scripts" / name, STUBS + src)
    result = subprocess.run(
        [BASH, "--noprofile", "--norc", (APP / "scripts" / script).as_posix()],
        cwd=root, capture_output=True, timeout=15,
        env=dict(os.environ, HAS_DAEMON=str(int(daemon)), PLATFORM=platform, FAIL=fail,
                 BASH_ENV="", MESHPOINT_DIR="", MESHPOINT_SERVICE="",
                 MESHTASTICD_PRESET="", MESHTASTICD_MAC_SOURCE=""),
    )
    calls = root / "calls"
    return result, calls.read_text().splitlines() if calls.exists() else []


def test_existing_radio_keeps_custom_slot_and_identity(tmp_path):
    original = {
        CONFIG: "General:\n  MACAddressSource: wlan0\n",
        PROFILE: "Lora:\n  CS: 7\n",
        Path("var/lib/meshtasticd/prefs/radio.proto"): "synthetic",
    }
    for path, value in original.items():
        put(tmp_path / path, value)
    result, calls = run(tmp_path, "install_meshtasticd.sh", daemon=True)
    assert result.returncode == 0, result.stderr
    assert calls == []
    assert not (tmp_path / MARKER).exists()
    assert [p.name for p in (tmp_path / PROFILE.parent).iterdir()] == [PROFILE.name]
    for path, value in original.items():
        assert (tmp_path / path).read_bytes() == value.encode()


@pytest.mark.parametrize("existing", [CONFIG, PROFILE, Path("var/lib/meshtasticd/state"), None])
def test_partial_radio_install_stops_without_reprovisioning(tmp_path, existing):
    if existing:
        put(tmp_path / existing, "keep")
    result, calls = run(tmp_path, "install_meshtasticd.sh", daemon=existing is None)
    assert result.returncode == 1, result.stderr
    assert b"Incomplete meshtasticd installation" in result.stdout
    assert calls == []
    assert not (tmp_path / MARKER).exists()
    if existing:
        assert (tmp_path / existing).read_text() == "keep"


@pytest.mark.parametrize("has_preset", [False, True])
def test_new_radio_provisions_once(tmp_path, has_preset):
    preset = "lora-RAK6421-13302-slot1.yaml"
    for folder in ("etc/apt/sources.list.d", "etc/apt/trusted.gpg.d"):
        (tmp_path / folder).mkdir(parents=True)
    if has_preset:
        put(tmp_path / APP / "config/meshtasticd" / preset, "Lora:\n  CS: 8\n")
    result, calls = run(tmp_path, "install_meshtasticd.sh")
    if not has_preset:
        assert result.returncode != 0
        assert b"Preset not found" in result.stdout
        assert not (tmp_path / MARKER).exists()
        assert "systemctl restart meshtasticd" not in calls
        return
    assert result.returncode == 0, result.stderr
    assert (tmp_path / MARKER).is_file()
    assert (tmp_path / CONFIG).is_file()
    assert (tmp_path / PROFILE.parent / preset).read_text() == "Lora:\n  CS: 8\n"
    assert "systemctl restart meshtasticd" in calls
    (tmp_path / MARKER).unlink()  # first setup completed
    (tmp_path / "calls").unlink()
    result, calls = run(tmp_path, "install_meshtasticd.sh", daemon=True)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / MARKER).exists()
    assert calls == []


@pytest.mark.parametrize("platform,fail", [
    ("node", ""), ("pimesh", ""), ("gateway", ""), ("node", "pip"), ("node", "migration"),
    ("gateway", "quarantine"), ("gateway", "verify"), ("gateway", "check"),
])
def test_dashboard_apply_requires_success_and_limits_hal_patch(tmp_path, platform, fail):
    app = tmp_path / APP
    (app / ".git").mkdir(parents=True)
    put(app / "requirements.txt")
    put(tmp_path / "opt/sx1302_hal/libloragw/src/loragw_sx1302.c", "unpatched")
    put(app / "scripts/patch_hal.sh", "echo patch >> calls\n")
    put(app / "scripts/verify_runtime.py")
    exe = app / "venv/bin/python"
    put(exe, r"""#!/bin/bash
case "$*" in
  *" -m pip install "*) stage=pip ;;
  *" -m pip check "*) stage=check ;;
  *"upgrade_platform.py --activate") stage=migration ;;
  *"--quarantine") stage=quarantine ;;
  *"verify_runtime.py") stage=verify ;;
  *) exit 9 ;;
esac
echo "$stage $*" >> calls
[[ "$FAIL" != "$stage" ]] || exit 1
echo "$PLATFORM"
""")
    exe.chmod(0o755)
    result, calls = run(tmp_path, "apply_finish.sh", platform=platform, fail=fail)
    assert result.returncode == (1 if fail else 0), result.stderr
    steps = ["pip", "check", "quarantine", "verify", "migration"]
    expected = steps[:steps.index(fail) + 1] if fail else steps
    assert [c.split()[0] for c in calls if c.split()[0] in steps] == expected
    assert ("patch" in calls) == (platform == "gateway" and not fail)
    services = [c for c in calls if c.startswith("systemctl ")]
    assert services == ([] if fail else ["systemctl restart meshpoint"])
    if not fail:
        assert calls[-1] == services[0]
