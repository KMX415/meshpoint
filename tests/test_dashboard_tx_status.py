from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.api.routes import messages
from src.transmit.meshcore_tx_client import MeshCoreTxClient
from src.transmit.meshtasticd_tx_client import MeshtasticdTxClient
from src.transmit.tx_service import TxService


@pytest.mark.asyncio
@pytest.mark.parametrize("mt,mc", [(False, True), (True, False), (False, False), (True, True)])
async def test_dashboard_tx_status_independent(monkeypatch, mt, mc):
    companion = MeshCoreTxClient()
    companion._owned_connected = True
    companion._owned_mc = object()
    companion.tx_enabled_provider = lambda: mc
    companion.get_radio_info = AsyncMock()
    service = object.__new__(TxService)
    service._meshcore_tx = companion
    service._meshtasticd_tx = None
    service._source_node_id = 1
    service._wrapper = service._crypto = service._node_repo = object()
    service._config = SimpleNamespace(enabled=mt)
    service._serial_sources = [SimpleNamespace(connected=True)]
    monkeypatch.setattr(messages, "_tx_service", service)
    monkeypatch.setattr(messages, "_meshcore_tx", companion)
    status = await messages.get_status(include_name=False)
    assert status["meshcore"]["connected"] is True
    assert status["meshcore"]["enabled"] is mc
    companion.get_radio_info.assert_not_called()
    for key in ("enabled", "traceroute_enabled", "nodeinfo_exchange_enabled", "serial_dm"):
        assert status["meshtastic"][key] is mt
    service._wrapper = None
    status = await messages.get_status(include_name=False)
    assert not status["meshtastic"]["enabled"]
    assert status["meshtastic"]["serial_dm"] is mt


@pytest.mark.asyncio
async def test_bridge_connected_does_not_imply_radio_tx():
    bridge = MeshtasticdTxClient()
    source = SimpleNamespace(is_running=True, request_read_radio_state=Mock())
    bridge.set_source(source)
    for enabled in (True, False):
        source.request_read_radio_state.return_value = (True, {"tx_enabled": enabled})
        assert await bridge.radio_tx_enabled() is enabled
    source.request_read_radio_state.return_value = (False, "offline")
    assert not await bridge.radio_tx_enabled()
    source.request_read_radio_state.side_effect = TimeoutError
    assert not await bridge.radio_tx_enabled()
