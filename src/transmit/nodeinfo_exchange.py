"""Bounded, process-local tracking for user-initiated native RF NodeInfo."""

import hashlib
import time
from collections import OrderedDict

from src.models.packet import PacketType, Protocol


class NodeInfoExchanges:
    def __init__(self, clock=time.monotonic, timeout=90, capacity=128):
        self.clock, self.timeout, self.capacity = clock, timeout, capacity
        self.requests = OrderedDict()
        self.observed = OrderedDict()
        self.replies = OrderedDict()
        self.seen = OrderedDict()
        self.reply_ids = OrderedDict()
        self.last_send = float("-inf")

    def prune(self):
        now = self.clock()
        for entry in self.requests.values():
            if entry["status"] == "pending" and now >= entry["deadline"]:
                entry["status"] = "timeout"
        for collection in (
            self.requests,
            self.observed,
            self.replies,
            self.seen,
            self.reply_ids,
        ):
            while len(collection) > self.capacity:
                collection.popitem(last=False)
        for collection in (self.seen, self.reply_ids):
            for key, at in list(collection.items()):
                if now - at > 600:
                    del collection[key]
        for key, entry in list(self.requests.items()):
            if now - entry["started"] > 600:
                del self.requests[key]

    def begin(self, request_id, destination, channel_hash, key):
        self.prune()
        now = self.clock()
        if now - self.last_send < 5:
            raise ValueError("NodeInfo requests are limited to one every 5 seconds")
        if any(
            e["destination"] == destination and now - e["started"] < 60
            for e in self.requests.values()
        ):
            raise ValueError("Wait 60 seconds before requesting this node again")
        if len(self.requests) >= self.capacity:
            raise ValueError("NodeInfo request history is full; try again later")
        self.requests[request_id] = dict(
            request_id=request_id,
            destination=destination,
            channel_hash=channel_hash,
            key_digest=hashlib.sha256(key).digest(),
            started=now,
            deadline=now + self.timeout,
            status="pending",
            error="",
        )
        self.last_send = now

    def fail(self, request_id, error):
        self.requests[request_id].update(status="transmission_failed", error=error)

    def status(self, request_id):
        self.prune()
        entry = self.requests.get(request_id)
        if entry is None:
            return None
        return {k: entry[k] for k in ("request_id", "destination", "status", "error")}

    @staticmethod
    def native_nodeinfo(packet):
        return (
            packet.protocol == Protocol.MESHTASTIC
            and packet.decrypted
            and packet.packet_type == PacketType.NODEINFO
            and packet.capture_source == "concentrator"
            and not packet.via_mqtt
        )

    @staticmethod
    def valid_user(packet):
        data = packet.decoded_payload or {}
        identity = data.get("id")
        return bool(
            data.get("long_name") or data.get("short_name") or data.get("public_key")
        ) and (not identity or identity.lower().lstrip("!") == packet.source_id.lower())

    def observe(self, packet, our_id, crypto):
        """Return whether this packet may update metadata, before storage/key caching."""
        if not self.native_nodeinfo(packet):
            return True
        self.prune()
        data = packet.decoded_payload or {}
        if not self.valid_user(packet):
            return False
        source = packet.source_id.lower()
        identity = (source, packet.packet_id)
        if identity in self.seen:
            return False
        request_id = data.get("request_id")
        if request_id and packet.destination_id.lower() == f"{our_id:08x}":
            if type(request_id) is not int:
                return False
            entry = self.requests.get(f"{request_id:08x}")
            index = packet.matched_channel_index
            keys = crypto.get_all_keys()
            key = keys[index] if type(index) is int and 0 <= index < len(keys) else None
            if (
                entry is None
                or entry["status"] != "pending"
                or data.get("want_response")
                or source != entry["destination"]
                or key is None
                or entry["channel_hash"] != packet.channel_hash
                or entry["key_digest"] != hashlib.sha256(key).digest()
            ):
                return False
            entry["status"] = "response_received"
            self.seen[identity] = self.clock()
            # A newer observed announcement wins over this delayed exchange.
            if self.observed.get(source, float("-inf")) > entry["started"]:
                return False
        self.seen[identity] = self.clock()
        self.observed[source] = self.clock()
        self.observed.move_to_end(source)
        self.prune()
        return True

    def permit_reply(self, packet):
        self.prune()
        now = self.clock()
        source = packet.source_id.lower()
        identity = (source, packet.packet_id)
        if identity in self.reply_ids:
            return False
        if now - self.replies.get(source, float("-inf")) < 60:
            return False
        # Shared global budget also bounds requests from rotating source IDs.
        if now - self.last_send < 5:
            return False
        self.reply_ids[identity] = now
        self.replies[source] = now
        self.replies.move_to_end(source)
        self.last_send = now
        self.prune()
        return True
