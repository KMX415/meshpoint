"""No host enumeration or serial access. Model hotplug by moving fake aliases."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from src.capture import meshcore_usb_detect as detect
from src.config import AppConfig, SerialDeviceConfig
from src.hal.usb_classifier import PortClass


FIRST = "/dev/ttyACM0"
SECOND = "/dev/ttyACM1"
THIRD = "/dev/ttyUSB0"
BY_ID = "/dev/serial/by-id/example"
BY_PATH = "/dev/serial/by-path/example"


@pytest.fixture
def usb(monkeypatch):
    targets = {BY_ID: FIRST, BY_PATH: FIRST}
    resolve = Mock(side_effect=lambda p: targets.get(p, p))
    ports = Mock(return_value=[])
    monkeypatch.setattr(detect.UsbPortClassifier, "list_ports", ports)
    monkeypatch.setattr(detect, "os", SimpleNamespace(
        path=SimpleNamespace(realpath=resolve, normcase=lambda p: p),
    ))
    monkeypatch.setattr(detect, "glob", SimpleNamespace(glob=Mock(
        side_effect=lambda pattern: [SECOND, FIRST] if "ACM" in pattern else [THIRD],
    )))
    return SimpleNamespace(targets=targets, resolve=resolve, ports=ports)


def test_only_active_serial_owners_reserve_paths():
    config = AppConfig()
    config.capture.serial_port = BY_ID
    config.relay.serial_port = THIRD
    config.transmit.enabled = False
    assert not detect.reserved_serial_ports(config)
    config.capture.sources = ["serial"]
    config.relay.enabled = True
    assert detect.reserved_serial_ports(config) == {BY_ID, THIRD}
    config.transmit.enabled = True  # Native relay leaves the USB relay port free.
    config.capture.serial = [
        SerialDeviceConfig(serial_port=BY_PATH),
        SerialDeviceConfig(serial_port=" "),
        SerialDeviceConfig(serial_port=SECOND),
    ]
    assert detect.reserved_serial_ports(config) == {BY_PATH, SECOND}


def test_reserved_alias_and_gps_excluded_on_scan_and_direct_access(usb):
    usb.ports.return_value = [SimpleNamespace(device=THIRD, port_class=PortClass.GPS_KNOWN)]
    reserved = frozenset({BY_ID})
    assert detect.find_serial_candidates(reserved) == [SECOND]
    assert not detect.serial_port_available(BY_PATH, reserved)
    assert not detect.serial_port_available(FIRST, reserved)
    assert detect.serial_port_available(SECOND, reserved)
    usb.targets[BY_PATH] = THIRD
    assert not detect.serial_port_available(BY_PATH, reserved)
    usb.targets[BY_ID] = SECOND
    assert detect.serial_port_available(FIRST, reserved)
    assert not detect.serial_port_available(SECOND, reserved)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["gps", "reservation"])
async def test_change_during_first_probe_skips_newly_occupied_port(usb, owner):
    usb.targets[BY_ID] = "/dev/offline"

    async def try_port(port):
        if port == FIRST:
            if owner == "gps":
                usb.ports.return_value = [
                    SimpleNamespace(device=SECOND, port_class=PortClass.GPS_KNOWN)
                ]
            else:
                usb.targets[BY_ID] = SECOND
            return False
        return True

    probe = AsyncMock(side_effect=try_port)
    assert await detect.detect_meshcore_port(frozenset({BY_ID}), probe=probe) == THIRD
    assert probe.await_args_list == [call(FIRST), call(THIRD)]


@pytest.mark.asyncio
async def test_retry_only_probes_the_requested_candidates(usb, monkeypatch):
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(detect, "probe_meshcore_device", probe)
    assert await detect.detect_meshcore_port(candidates=[]) is None
    assert await detect.detect_meshcore_port(
        frozenset({BY_ID}), 57600, candidates=[BY_PATH, SECOND],
    ) == SECOND
    probe.assert_awaited_once_with(SECOND, 57600)
    detect.glob.glob.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["ports", "resolve"])
async def test_unverifiable_ownership_prevents_probe_and_direct_access(usb, failure):
    getattr(usb, failure).side_effect = OSError("USB enumeration failed")
    probe = AsyncMock()
    assert detect.find_serial_candidates() == []
    assert not detect.serial_port_available(BY_ID)
    assert await detect.detect_meshcore_port(candidates=[FIRST], probe=probe) is None
    probe.assert_not_awaited()
