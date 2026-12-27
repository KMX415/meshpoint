"""REST API endpoints for mesh messaging.

Provides send, conversation list, conversation history, channel
messages, contacts, and TX status endpoints for the local dashboard.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from src.api.auth.dependencies import require_admin
from src.api.auth.jwt_session import SessionClaims
from src.api.message_name_resolver import MessageNameResolver
from src.config import AppConfig
from src.decode.crypto_service import CryptoService
from src.storage.message_repository import (
    BROADCAST_NODE_MC,
    BROADCAST_NODE_MT,
    MessageRepository,
)
from src.storage.packet_repository import PacketRepository
from src.transmit.meshcore_tx_client import MeshCoreTxClient
from src.transmit.tx_service import PRESET_DISPLAY_NAMES, TxService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/messages", tags=["messages"])

_tx_service: TxService | None = None
_message_repo: MessageRepository | None = None
_node_repo = None
_meshcore_tx: MeshCoreTxClient | None = None
_config: AppConfig | None = None
_name_resolver: MessageNameResolver | None = None


def init_routes(
    tx_service: TxService | None,
    message_repo: MessageRepository,
    node_repo,
    meshcore_tx: MeshCoreTxClient | None = None,
    config: AppConfig | None = None,
    packet_repo: PacketRepository | None = None,
) -> None:
    global _tx_service, _message_repo, _node_repo, _meshcore_tx, _config, _name_resolver
    _tx_service = tx_service
    _message_repo = message_repo
    _node_repo = node_repo
    _meshcore_tx = meshcore_tx
    _config = config
    _name_resolver = MessageNameResolver(node_repo, meshcore_tx, packet_repo)


class SendRequest(BaseModel):
    text: str
    destination: str = "broadcast"
    protocol: str = "meshtastic"
    channel: int = 0
    want_ack: bool = False
    # Keyed replies: echo the remote's on-air hash byte (see matched_channel_index).
    echo_hash: Optional[int] = None


@router.post("/send")
async def send_message(
    req: SendRequest,
    _claims: SessionClaims = Depends(require_admin),
):
    if _tx_service is None:
        raise HTTPException(503, "Transmit service not available")
    if _message_repo is None:
        raise HTTPException(503, "Message storage not available")

    if not req.text.strip():
        raise HTTPException(400, "Message text cannot be empty")
    if len(req.text) > 228:
        raise HTTPException(400, "Message too long (max 228 bytes)")

    result = await _tx_service.send_text(
        text=req.text,
        destination=req.destination,
        protocol=req.protocol,
        channel=req.channel,
        want_ack=req.want_ack,
        echo_hash=req.echo_hash,
    )

    node_id = _resolve_node_id(
        req.destination, req.protocol, req.channel, req.echo_hash,
    )
    node_name = await _resolve_display_name(node_id, req.protocol)

    row_id = None
    feedback = {"heard_repeats": result.heard_repeats, "status": result.status}
    if result.success:
        row_id = await _message_repo.save_sent(
            text=req.text,
            node_id=node_id,
            node_name=node_name,
            protocol=req.protocol,
            channel=req.channel,
            packet_id=result.packet_id,
            status=result.status,
            heard_repeats=result.heard_repeats,
        )
        if req.protocol == "meshcore" and _meshcore_tx and _meshcore_tx.repeat_tracker:
            current = await _meshcore_tx.repeat_tracker.bind(result.packet_id, row_id, node_id)
            if current is not None:
                feedback = current

    return {
        "success": result.success,
        "packet_id": result.packet_id,
        "protocol": result.protocol,
        "timestamp": result.timestamp,
        "airtime_ms": result.airtime_ms,
        "error": result.error,
        "id": row_id,
        **feedback,
    }



@router.post("/nodeinfo/{destination}")
async def request_nodeinfo(destination: str, channel: int = 0, hop_limit: Optional[int] = None,
                           _claims: SessionClaims = Depends(require_admin)):
    if _tx_service is None:
        raise HTTPException(503, "Transmit service not available")
    result = await _tx_service.request_nodeinfo(destination, channel, hop_limit)
    return {"success": result.success, "request_id": result.packet_id,
            "status": "rejected" if not result.success and result.status == "sent" else result.status,
            "error": result.error}


@router.get("/nodeinfo/status/{request_id}")
async def nodeinfo_exchange_status(request_id: str,
                                  _claims: SessionClaims = Depends(require_admin)):
    if _tx_service is None:
        raise HTTPException(503, "Transmit service not available")
    result = _tx_service.nodeinfo_exchanges.status(request_id.lower())
    if result is None:
        raise HTTPException(404, "NodeInfo request unknown or expired")
    return result


@router.post("/traceroute/{destination}")
async def send_traceroute(destination: str, channel: int = 0, hop_limit: Optional[int] = None,
                          _claims: SessionClaims = Depends(require_admin)):
    if _tx_service is None:
        raise HTTPException(503, "Transmit service not available")
    result = await _tx_service.send_traceroute(destination, channel=channel, hop_limit=hop_limit)
    return {"success": result.success, "packet_id": result.packet_id,
            "error": result.error, "airtime_ms": result.airtime_ms,
            "source_id": f"{_tx_service.source_node_id:08x}",
            "channel_hash": _tx_service._resolve_channel(channel)[0] if result.success else None}

@router.post("/advert")
async def send_meshcore_advert(
    flood: bool = False,
    _claims: SessionClaims = Depends(require_admin),
):
    """Broadcast a MeshCore advertisement from the USB companion.

    Independent of /send so it bypasses the empty-text validation
    and routes to the dedicated MeshCore advert path instead of
    the text-message TX pipeline.
    """
    if _meshcore_tx is None or not _meshcore_tx.connected:
        raise HTTPException(503, "MeshCore companion not connected")
    result = await _meshcore_tx.send_advert(flood=flood)
    if not result.success:
        logger.warning("Dashboard MeshCore advert failed: %s", result.error)
    return {
        "success": result.success,
        "error": result.error,
        "event_type": getattr(result, "event_type", None),
    }


@router.get("/conversations")
async def get_conversations(include_overheard: bool = False):
    if _message_repo is None:
        raise HTTPException(503, "Message storage not available")
    conversations = await _message_repo.get_conversations(include_overheard)
    return await _enrich_conversations([c.to_dict() for c in conversations])


@router.get("/conversation/{node_id:path}")
async def get_conversation(
    node_id: str, limit: int = 50, before: Optional[str] = None
):
    if _message_repo is None:
        raise HTTPException(503, "Message storage not available")
    messages = await _message_repo.get_conversation(node_id, limit, before)
    return await _enrich_messages([m.to_dict() for m in messages])


@router.post("/conversation/{node_id:path}/read")
async def mark_conversation_read(
    node_id: str, _claims: SessionClaims = Depends(require_admin),
    through_id: Optional[int] = Query(None, ge=1),
):
    if _message_repo is None:
        raise HTTPException(503, "Message storage not available")
    if through_id is None:
        await _message_repo.mark_read(node_id)
    else:
        await _message_repo.mark_read(node_id, through_id)
    return {"status": "ok"}


@router.delete("/conversation/{node_id:path}")
async def delete_conversation(
    node_id: str,
    _claims: SessionClaims = Depends(require_admin),
):
    if _message_repo is None:
        raise HTTPException(503, "Message storage not available")
    deleted = await _message_repo.delete_conversation(node_id)
    return {"status": "ok", "deleted": deleted}


@router.delete("/all")
async def delete_all_messages(
    _claims: SessionClaims = Depends(require_admin),
):
    if _message_repo is None:
        raise HTTPException(503, "Message storage not available")
    deleted = await _message_repo.delete_all_messages()
    return {"status": "ok", "deleted": deleted}


@router.get("/channels")
async def get_channels():
    default_name = "LongFast"
    if _config:
        default_name = _config.meshtastic.primary_channel_name
        if not default_name:
            sf = _config.radio.spreading_factor
            bw = int(_config.radio.bandwidth_khz)
            default_name = PRESET_DISPLAY_NAMES.get((sf, bw), "Custom")

    channels = [
        {
            "protocol": "meshtastic",
            "channel": 0,
            "name": default_name,
            "node_id": f"{BROADCAST_NODE_MT}:0",
        }
    ]

    if _config:
        for i, (name, key_b64) in enumerate(
            _config.meshtastic.channel_keys.items(), start=1
        ):
            # Skip after numbering so the selector and replies keep the same slots.
            if not _is_meshtastic_channel_available(name, key_b64):
                continue
            channels.append({
                "protocol": "meshtastic",
                "channel": i,
                "name": name,
                "node_id": f"{BROADCAST_NODE_MT}:{i}",
            })

    if _meshcore_tx and _meshcore_tx.connected:
        channels.append({
            "protocol": "meshcore",
            "channel": 0,
            "name": "Public",
            "node_id": f"{BROADCAST_NODE_MC}:0",
        })
        if _config:
            for i, (name, _key) in enumerate(
                _config.meshcore.channel_keys.items(), start=1
            ):
                channels.append({
                    "protocol": "meshcore",
                    "channel": i,
                    "name": name,
                    "node_id": f"{BROADCAST_NODE_MC}:{i}",
                })

    from src.radio.pimesh_runtime import provisioned

    if _config is not None and provisioned(_config):
        channels = [ch for ch in channels if ch['protocol'] != 'meshtastic']
        if _config.device.radio_protocol == 'meshtastic':
            from src.api.routes.config_routes import _pimesh_meshtastic_bridge

            source = _pimesh_meshtastic_bridge()
            if source is not None:
                ok, rows = await asyncio.to_thread(source.request_read_channels)
                if not ok:
                    raise HTTPException(503, 'Radio channels unavailable')
                channels = [{
                    'protocol': 'meshtastic', 'channel': row['index'],
                    'name': row['name'], 'node_id': f"{BROADCAST_NODE_MT}:{row['index']}",
                } for row in rows if row.get('enabled')]

    return channels


@router.get("/contacts")
async def get_contacts():
    """Return messaging contacts from the local node roster only.

    Does not call live MeshCore ``get_contacts``: that command shares
    the companion serial bus with channel TX and was wedging sends
    whenever the contact picker or enrichment path refreshed.
    """
    contacts = []

    _synthetic = {"rf_log", "raw", "mc:channel", "unknown", ""}
    if _node_repo:
        all_nodes = await _node_repo.get_all()
        for node in all_nodes:
            n = node if isinstance(node, dict) else node.to_dict()
            nid = n.get("node_id", "")
            if nid in _synthetic or nid.startswith("mc:"):
                continue
            contacts.append({
                "node_id": nid,
                "name": n.get("long_name") or n.get("short_name") or nid,
                "protocol": n.get("protocol", "meshtastic"),
                "last_heard": n.get("last_heard", ""),
            })

    return contacts


@router.get("/status")
async def get_status(include_name: bool = True):
    mt_status = {"enabled": False, "node_id": "", "traceroute_enabled": False}
    mc_status = {"enabled": False, "connected": False, "companion_name": ""}

    if _tx_service:
        mt_status["enabled"] = await _tx_service.dashboard_meshtastic_enabled()
        mt_status["serial_dm"] = _tx_service.serial_dm_enabled
        mt_status["traceroute_enabled"] = _tx_service.traceroute_enabled
        mt_status["nodeinfo_exchange_enabled"] = _tx_service.nodeinfo_exchange_enabled
        mt_status["node_id"] = f"!{_tx_service.source_node_id:08x}"
        mc_status["enabled"] = bool(
            _tx_service.meshcore_enabled and _meshcore_tx and _meshcore_tx.tx_enabled_provider()
        )

    if _meshcore_tx and _meshcore_tx.connected:
        mc_status["connected"] = True
        radio = await _meshcore_tx.get_radio_info() if include_name else None
        if radio:
            mc_status["companion_name"] = radio.name

    return {"meshtastic": mt_status, "meshcore": mc_status}


def _is_meshtastic_channel_available(name: str, key_b64: str) -> bool:
    """Use loaded Meshtastic keys, or the same strict decoder on receive-only gateways."""
    crypto = getattr(_tx_service, "_crypto", None)
    if crypto is not None:
        return crypto.get_channel_key(name) is not None
    try:
        CryptoService.decode_channel_psk(key_b64)
        return True
    except ValueError:
        return False


def _is_hex_only(s: str) -> bool:
    try:
        int(s, 16)
        return len(s) >= 6
    except ValueError:
        return False


def _resolve_node_id(
    destination: str,
    protocol: str,
    channel: int,
    echo_hash: Optional[int] = None,
) -> str:
    dest_lower = destination.lower()
    if dest_lower in ("broadcast", "all", "0", "ffffffff", "ffff"):
        if echo_hash is not None:
            return f"broadcast:{protocol}:keyed:{channel}:0x{echo_hash:02x}"
        return f"broadcast:{protocol}:{channel}"
    return destination


async def _resolve_display_name(
    node_id: str, protocol: str = "", fallback: str = ""
) -> str:
    if _name_resolver is None:
        return fallback
    return await _name_resolver.resolve(node_id, protocol, fallback)


async def _enrich_conversations(conversations: list[dict]) -> list[dict]:
    if _name_resolver is None:
        return conversations
    return [
        await _name_resolver.apply_to_conversation_dict(convo)
        for convo in conversations
    ]


async def _enrich_messages(messages: list[dict]) -> list[dict]:
    if _name_resolver is None or not messages:
        return messages
    return [
        await _name_resolver.apply_to_message_dict(msg)
        for msg in messages
    ]


@router.get("/{message_id}/heard-paths")
async def get_heard_paths(message_id: int):
    if _message_repo is None:
        raise HTTPException(503, "Message storage not available")
    result = await _message_repo.get_heard_paths(message_id)
    if result is None:
        raise HTTPException(404, "Sent MeshCore message not found")
    return result
