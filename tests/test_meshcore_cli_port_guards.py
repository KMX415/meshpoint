"""Check CLI and setup port selection with synthetic owners and USB aliases."""
from argparse import Namespace
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import config
from src.capture import meshcore_usb_detect as detect
from src.cli import hardware_detect, meshcore_radio_command as cli, meshcore_radio_config, wizard_meshcore

GPS, CAPTURE, RELAY, FREE = (f"/dev/ttyACM{i}" for i in range(4))
ALIAS = "/dev/serial/by-id/assigned"
PIN = "/dev/serial/by-path/pinned"


@pytest.fixture
def usb(monkeypatch):
    cfg = config.AppConfig()
    cfg.capture.sources = ["serial"]
    cfg.capture.serial = [config.SerialDeviceConfig(serial_port=ALIAS)]
    cfg.relay.enabled, cfg.relay.serial_port = True, RELAY
    cfg.transmit.enabled = False
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    aliases = {ALIAS: CAPTURE, PIN: FREE}
    monkeypatch.setattr(detect, "os", SimpleNamespace(path=SimpleNamespace(
        realpath=lambda p: aliases.get(p, p), normcase=lambda p: p,
    )))
    monkeypatch.setattr(detect, "glob", SimpleNamespace(
        glob=lambda p: [GPS, CAPTURE, RELAY, FREE] if "ACM" in p else [],
    ))
    gps = [GPS]
    monkeypatch.setattr(detect.UsbPortClassifier, "known_gps_devices", lambda self: gps)
    monkeypatch.setattr(cli.time, "sleep", Mock())
    return SimpleNamespace(aliases=aliases, gps=gps)


def test_reboot_never_unpins_for_reserved_or_gps_device(usb, monkeypatch):
    enable = Mock()
    monkeypatch.setattr(cli, "_enable_auto_detect", enable)
    assert cli._auto_detect_port() == FREE
    usb.gps.append(FREE)
    assert cli._reboot_and_redetect(FREE) is None
    enable.assert_not_called()


def test_reassigned_pin_stops_before_service_or_radio_access(usb, monkeypatch):
    usb.aliases[PIN] = CAPTURE
    stop = Mock(side_effect=AssertionError("must not stop the service"))
    monkeypatch.setattr(cli, "_stop_service", stop)
    monkeypatch.setattr(cli, "_read_usb_config", lambda _: ({}, {"serial_port": PIN}))
    monkeypatch.setattr(cli.os.path, "exists", lambda _: True)
    with pytest.raises(SystemExit, match="reserved"):
        cli.run_meshcore_radio(Namespace(port=None, region="US"))
    stop.assert_not_called()


def test_wizard_rechecks_saved_and_new_capture_owners(usb, monkeypatch):
    report = hardware_detect.HardwareReport(meshcore_usb_candidates=[GPS, CAPTURE, RELAY, FREE])
    wizard = {"capture": {"sources": ["serial"], "serial_port": PIN}}
    configure = Mock()
    monkeypatch.setattr(wizard_meshcore, "configure_meshcore_radio", configure)
    wizard_meshcore.maybe_add_meshcore_usb(wizard, report, Mock(return_value=True), Mock())
    configure.assert_not_called()
    assert "meshcore_usb" not in wizard["capture"]


@pytest.mark.parametrize("changed", ["prompt", "reboot"])
def test_wizard_skips_unsafe_writes_and_verification(usb, monkeypatch, changed):
    monkeypatch.setattr(wizard_meshcore, "_release_serial_port", lambda: nullcontext(True))
    monkeypatch.setattr(meshcore_radio_config, "query_radio", Mock(return_value=Mock()))
    write, verify = Mock(return_value=True), Mock()
    monkeypatch.setattr(meshcore_radio_config, "configure_radio", write)
    monkeypatch.setattr(meshcore_radio_config, "verify_radio", verify)

    def confirm(*args, **kwargs):
        if changed == "prompt":
            usb.aliases[ALIAS] = FREE
        return True

    monkeypatch.setattr(wizard_meshcore.time, "sleep", lambda _: usb.gps.append(FREE))
    wizard_meshcore.configure_meshcore_radio(
        FREE, "US", confirm, Mock(), excluded=frozenset({ALIAS}),
    )
    assert write.call_count == int(changed == "reboot")
    verify.assert_not_called()
