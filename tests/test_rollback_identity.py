"""Rollback of a public-only client must not reassign a receiver or change its RF ID."""

from types import SimpleNamespace

import pytest
import yaml

from src.api.update import apply, identity
from src.config import load_config
from src.coordinator import resolve_mesh_node_id
from src.transmit.tx_service import TxService


ID = "daada57c-5f27-4e53-b4de-610596593888"
PIN = 12345678
TARGET = "a" * 40


@pytest.fixture
def card(tmp_path):
    path = tmp_path / "local.yaml"
    path.write_bytes(
        b"# Keep comments and Windows newlines\r\n"
        b"device:\r\n  device_name: 'Lab'\r\n"
        b"upstream:\r\n  auth_token: 'test-only'\r\n  enabled: true\r\n"
        b"transmit:\r\n  node_id: 12345678\r\n  enabled: false\r\n"
        b"other: {password: 'unchanged'}\r\n"
    )
    path.with_name(".device_id").write_text(ID)
    path.with_name("openhop-auth.json").write_bytes(b'{"api_key":"other-fixture"}')
    return path


def updater(monkeypatch, card, *, supported=False, config=None, error=False, fail_reset=False):
    calls = []
    cfg = config or load_config(str(card))

    def run(args, cwd, timeout):
        calls.append(args[2])
        if args[2] == "rev-parse":
            assert args[3:6] == ["--verify", "--quiet", "--end-of-options"]
            if args[-1] == TARGET + "^{commit}":
                return 0, TARGET, ""
            assert args[-1] == TARGET + ":src/provisioned_identity.py"
            if error:
                return 1, "", "test-only"
            return (0, "b" * 40, "") if supported else (1, "", "")
        assert args[2:] == ["reset", "--hard", TARGET]
        return int(fail_reset), "", ""

    def schedule(_):
        calls.append("finish")
        return SimpleNamespace(pid=1)

    monkeypatch.setattr(apply, "schedule_detached_apply_finish", schedule)
    return apply.UpdateApplier(config=cfg, runner=run), calls


def test_stock_reads_saved_id_and_pin_without_reserializing_settings(card, monkeypatch):
    original = card.read_bytes()
    perm = card.stat().st_mode
    sidecar = card.with_name(".device_id")
    auth = card.with_name("openhop-auth.json")
    prior = (sidecar.read_bytes(), auth.read_bytes())
    updater_, calls = updater(monkeypatch, card)
    assert card.read_bytes() == original
    result = updater_.rollback(sha=TARGET)
    assert result.success and calls == ["rev-parse", "rev-parse", "reset", "finish"]
    assert card.read_bytes() == original.replace(
        b"  device_name:", f'  "device_id": "{ID}"\r\n  device_name:'.encode()
    )
    assert card.stat().st_mode == perm
    assert (sidecar.read_bytes(), auth.read_bytes()) == prior
    cfg = load_config(str(card))
    assert cfg.device.device_id == ID and resolve_mesh_node_id(cfg) == PIN
    tx = TxService(wrapper=None, transmit_config=cfg.transmit, device_id=cfg.device.device_id)
    assert tx.source_node_id == PIN and tx.node_id_source == "config"
    assert cfg.upstream.auth_token == "test-only"


def test_flow_config_and_retry_after_reset_failure(card, monkeypatch):
    import json
    original = yaml.safe_load(card.read_bytes())
    card.write_text(json.dumps(original))
    updater_, _ = updater(monkeypatch, card, fail_reset=True)
    assert not updater_.rollback(sha=TARGET).success
    first = card.read_bytes()
    original["device"]["device_id"] = ID
    assert json.loads(first) == original
    assert not updater_.rollback(sha=TARGET).success
    assert card.read_bytes() == first


@pytest.mark.parametrize("pin", [None, 0, -1, True, 0xFFFFFFFF, 0x100000000, "1234"])
def test_old_target_unsafe_without_real_radio_pin_but_bridge_works(card, monkeypatch, pin):
    raw = yaml.safe_load(card.read_bytes())
    if pin is None:
        raw.pop("transmit")
    else:
        raw["transmit"]["node_id"] = pin
    original = yaml.safe_dump(raw).encode()
    card.write_bytes(original)
    updater_, calls = updater(monkeypatch, card)
    events = []
    result = updater_.rollback(sha=TARGET, on_step=lambda *args: events.append(args))
    assert not result.success and result.failed_step == "rollback identity"
    assert "reset" not in calls and "finish" not in calls
    assert "test-only" not in repr(result) and ID not in repr(events)
    assert events[-1][1] == "error"
    updater_, calls = updater(monkeypatch, card, supported=True)
    assert updater_.rollback(sha=TARGET).success
    assert calls[-2:] == ["reset", "finish"]
    assert card.read_bytes() == original


@pytest.mark.parametrize("mode", ["explicit", "disabled", "bad-id", "empty", "absent"])
def test_unrelated_rollbacks_skip_identity_handling(card, monkeypatch, mode):
    raw = yaml.safe_load(card.read_bytes())
    if mode == "explicit":
        raw["device"]["device_id"] = "existing"
    if mode == "empty":
        raw["device"]["device_id"] = None
    if mode == "disabled":
        raw["upstream"]["enabled"] = False
    if mode == "bad-id":
        card.with_name(".device_id").write_text("broken")
    if mode == "absent":
        card.with_name(".device_id").unlink()
    original = yaml.safe_dump(raw).encode()
    card.write_bytes(original)
    updater_, calls = updater(monkeypatch, card)
    assert updater_.rollback(sha=TARGET).success
    assert calls == ["reset", "finish"] and card.read_bytes() == original


@pytest.mark.parametrize("change", [
    "pin", "explicit", "malformed", "duplicate", "alias", "sidecar", "permission",
    "interrupted", "concurrent", "git",
])
def test_no_reset_or_partial_write_when_preparation_is_unsafe(card, monkeypatch, change):
    updater_, calls = updater(monkeypatch, card, error=change == "git")
    saved = card.read_bytes()
    if change == "pin":
        card.write_bytes(saved.replace(b"12345678", b"98765432"))
    if change == "explicit":
        card.write_bytes(saved.replace(b"device_name:", b"device_id:"))
    if change == "malformed":
        card.write_bytes(saved + b"private: [test-only")
    if change == "duplicate":
        card.write_bytes(saved + b"device: {device_name: Second}")
    if change == "alias":
        card.write_bytes(saved.replace(b"device:", b"device: &dev") + b"copy: *dev")
    if change == "sidecar":
        card.with_name(".device_id").write_text(ID.replace("daada", "aaada"))
    if change in ("permission", "interrupted"):
        def fail(*args, **kwargs):
            raise PermissionError("test-only")

        monkeypatch.setattr(identity.os, "replace" if change == "interrupted" else "fsync", fail)
    expected = card.read_bytes()
    if change == "concurrent":
        expected += b"# operator change\n"

        def race(*args):
            card.write_bytes(expected)

        monkeypatch.setattr(identity.os, "fsync", race)
    result = updater_.rollback(sha=TARGET)
    assert not result.success and "reset" not in calls
    assert ID not in repr(result) and "test-only" not in repr(result)
    assert card.read_bytes() == expected
    assert not list(card.parent.glob(".rollback-id-*"))


@pytest.mark.parametrize("change", ["deleted", "replaced", "pin", "malformed", "explicit"])
def test_bridge_cannot_bypass_identity_recheck(card, monkeypatch, change):
    updater_, calls = updater(monkeypatch, card, supported=True)
    sidecar = card.with_name(".device_id")
    if change == "deleted":
        sidecar.unlink()
    elif change == "replaced":
        sidecar.write_text(ID.replace("daada", "aaada"))
    elif change == "pin":
        card.write_bytes(card.read_bytes().replace(b"12345678", b"87654321"))
    elif change == "malformed":
        card.write_text("device: {name: test}\ntransmit: !!set {node_id: null}\n")
    elif change == "explicit":
        card.write_bytes(card.read_bytes().replace(b"device_name:", b"device_id:"))
    original = card.read_bytes()
    assert not updater_.rollback(sha=TARGET).success
    assert "reset" not in calls and card.read_bytes() == original
