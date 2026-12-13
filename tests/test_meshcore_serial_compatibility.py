"""Serial compatibility from dashboard settings through companion startup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from pydantic import ValidationError

from src.api.routes import system_config_routes as routes
from src.api.routes.config_enrichment import enrich_config_payload
from src.capture.meshcore_serial import create_serial_connection
from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
from src.config import load_config


@pytest.mark.parametrize("bad", ["default", "library", True, 1, ["library_default"]])
def test_invalid_mode_never_enables_override(tmp_path, bad, caplog):
    with pytest.raises(ValidationError):
        routes.MeshcoreUsbUpdate(serial_compatibility=bad)
    path = tmp_path / "local.yaml"
    path.write_text(yaml.safe_dump({"capture": {"meshcore_usb": {"serial_compatibility": bad}}}))
    assert load_config(str(path)).capture.meshcore_usb.serial_compatibility == "automatic"
    assert "serial_compatibility" in caplog.text


def test_library_default_uses_plain_constructor_without_port_detection():
    constructor = MagicMock()
    with patch.dict("sys.modules", {"meshcore.serial_cx": SimpleNamespace(SerialConnection=constructor)}), \
            patch("serial.tools.list_ports.comports") as scan:
        connection = create_serial_connection("dummy", 57600, compatibility="library_default")
    constructor.assert_called_once_with("dummy", 57600)
    assert connection is constructor.return_value
    scan.assert_not_called()


@pytest.mark.asyncio
async def test_save_restart_reconnect_and_return_to_automatic(tmp_path, monkeypatch):
    from src import main
    from src.api import server

    path = tmp_path / "local.yaml"
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    original = dict(serial_port="dummy", baud_rate=57600, auto_detect=False, companion_boot_time=10)
    path.write_text(yaml.safe_dump({"capture": {"meshcore_usb": original}}))
    cfg = load_config()
    assert cfg.capture.meshcore_usb.serial_compatibility == "automatic"
    for mode in ("library_default", "automatic"):
        monkeypatch.setattr(routes, "_config", cfg)
        result = await routes.update_meshcore_usb(
            routes.MeshcoreUsbUpdate(serial_compatibility=mode), MagicMock(), MagicMock(),
        )
        assert result == {"saved": True, "restart_required": True}
        assert yaml.safe_load(path.read_text())["capture"]["meshcore_usb"] == {
            **original, "serial_compatibility": mode,
        }
        cfg = load_config()
        assert enrich_config_payload(cfg, {})["capture"]["meshcore_usb"]["serial_compatibility"] == mode
        for entry in (main, server):
            coordinator = MagicMock()
            entry._add_meshcore_usb_source(coordinator, cfg)
            source = coordinator.capture_coordinator.add_source.call_args.args[0]
            port = await source._resolve_port()
            assert port == "dummy"
            with patch("src.capture.meshcore_serial.create_serial_connection") as factory, \
                    patch.dict("sys.modules", {"meshcore": MagicMock()}) as modules:
                modules["meshcore"].MeshCore.return_value.connect = AsyncMock(side_effect=OSError)
                await source._connect(port)
                await source._connect(port)
            assert factory.call_count == 2
            for call in factory.call_args_list:
                assert call.args == ("dummy", 57600)
                assert call.kwargs == {"compatibility": mode}


@pytest.mark.asyncio
async def test_auto_detect_usb_form_survives_restart(tmp_path, monkeypatch):
    path = tmp_path / "local.yaml"
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    path.write_text("capture:\n  sources: [meshcore_usb]\n", encoding="utf-8")
    monkeypatch.setattr(routes, "_config", load_config())
    result = await routes.update_meshcore_usb(
        routes.MeshcoreUsbUpdate(
            enable_source=True, auto_detect=True, serial_port="", baud_rate=115200,
            serial_compatibility="library_default", companion_boot_time=17.5,
        ),
        MagicMock(), MagicMock(),
    )
    assert result["restart_required"]
    capture = enrich_config_payload(load_config(), {})["capture"]
    assert "meshcore_usb" in capture["sources"]
    usb = capture["meshcore_usb"]
    assert usb["auto_detect"] is True
    assert not usb["serial_port"]
    assert usb["serial_compatibility"] == "library_default"
    assert usb["companion_boot_time"] == 17.5


@pytest.mark.asyncio
async def test_tcp_ignores_saved_serial_mode():
    source = MeshcoreUsbCaptureSource(connection_type="tcp", serial_compatibility="library_default")
    tcp = MagicMock()
    with patch.dict("sys.modules", {"meshcore": MagicMock(), "meshcore.tcp_cx": tcp}), \
            patch("src.capture.meshcore_serial.create_serial_connection") as serial:
        tcp.TCPConnection.side_effect = OSError
        await source._connect(await source._resolve_port())
    tcp.TCPConnection.assert_called_once_with("127.0.0.1", 5000)
    serial.assert_not_called()
