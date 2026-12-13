from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from src.models.node import Node
from src.storage.database import DatabaseManager

logger = logging.getLogger(__name__)

# Rows created from corrupted RX (no decoded NodeInfo). Matches COMMON-ERRORS
# manual cleanup minus the 7-day guard (dashboard wipe is explicit user intent).
PHANTOM_ROW_PREDICATE = """
    packet_count = 0
    AND (long_name IS NULL OR TRIM(long_name) = '')
    AND (short_name IS NULL OR TRIM(short_name) = '')
"""


class NodeRepository:
    """CRUD operations for mesh nodes."""

    # Hide pre-upgrade echoes before sorting, limiting or aggregating.
    # Keep history intact in case the operator changes radio identity.
    _REMOTE = "(n.protocol != 'meshtastic' OR lower(ltrim(n.node_id, '!0')) IS NOT ltrim(?, '0'))"

    def __init__(self, db: DatabaseManager, local_id: Callable[[], str | None] | None = None):
        self._db = db
        self._local_id = local_id

    def _excluded_id(self) -> str | None:
        return self._local_id() if self._local_id else None

    async def get_distribution(self, field: str) -> dict[str, int]:
        if field not in ("role", "hardware_model"):
            raise ValueError("Unsupported node distribution")
        rows = await self._db.fetch_all(
            f"SELECT {field}, COUNT(*) as cnt FROM nodes n WHERE {self._REMOTE} "
            f"AND {field} IS NOT NULL GROUP BY {field}", (self._excluded_id(),)
        )
        return {r[field]: r["cnt"] for r in rows}

    async def upsert(self, node: Node) -> None:
        await self._db.execute(
            """
            INSERT INTO nodes (
                node_id, long_name, short_name, hardware_model,
                firmware_version, protocol, role, public_key, latitude, longitude,
                altitude, last_heard, first_seen, packet_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
                long_name = CASE
                    WHEN excluded.long_name IS NULL OR excluded.long_name = ''
                        THEN nodes.long_name
                    WHEN excluded.protocol = 'meshtastic'
                        THEN excluded.long_name
                    WHEN nodes.long_name IS NULL OR nodes.long_name = ''
                        THEN excluded.long_name
                    WHEN nodes.protocol = 'meshcore'
                         AND LOWER(nodes.long_name) = LOWER(nodes.node_id)
                        THEN excluded.long_name
                    ELSE nodes.long_name
                END,
                short_name = COALESCE(excluded.short_name, nodes.short_name),
                hardware_model = COALESCE(excluded.hardware_model, nodes.hardware_model),
                firmware_version = COALESCE(excluded.firmware_version, nodes.firmware_version),
                role = COALESCE(excluded.role, nodes.role),
                public_key = COALESCE(excluded.public_key, nodes.public_key),
                latitude = COALESCE(excluded.latitude, nodes.latitude),
                longitude = COALESCE(excluded.longitude, nodes.longitude),
                altitude = COALESCE(excluded.altitude, nodes.altitude),
                last_heard = excluded.last_heard,
                packet_count = nodes.packet_count + 1
            """,
            (
                node.node_id, node.long_name, node.short_name,
                node.hardware_model, node.firmware_version, node.protocol,
                node.role, node.public_key, node.latitude, node.longitude, node.altitude,
                node.last_heard.isoformat(), node.first_seen.isoformat(),
                node.packet_count,
            ),
        )
        await self._db.commit()

    async def get_by_id(self, node_id: str) -> Optional[Node]:
        row = await self._db.fetch_one(
            "SELECT * FROM nodes WHERE node_id = ?", (node_id,)
        )
        if not row:
            return None
        return self._row_to_node(row)

    async def enrich_meshcore_contact(
        self, public_key: str, name: str | None,
        position: tuple[float, float] | None,
    ) -> Optional[Node]:
        """Update a heard node's contact metadata without inventing reception.

        Return the saved node only when metadata changed. In particular, do
        not advance last_heard or packet_count when refreshing a contact roster.
        """
        # Use the adapter's exact 12-character ID, never a shorter LIKE prefix.
        # Credit: javastraat/meshpoint 52e1f56 (contact prefix isolation).
        node_id = public_key.lower().lstrip("!")[:12]
        row = await self._db.fetch_one(
            "SELECT * FROM nodes WHERE protocol = 'meshcore' "
            "AND LOWER(LTRIM(node_id, '!')) = ?", (node_id,),
        )
        if row is None:
            return None
        short_name = row["short_name"]
        replace_short = not short_name or short_name.lower().lstrip("!") == node_id[:4]
        new_short = name[:4] if name and replace_short else short_name
        lat, lon = position if position else (row["latitude"], row["longitude"])
        if (name or row["long_name"], new_short, lat, lon) == (
            row["long_name"], short_name, row["latitude"], row["longitude"],
        ):
            return None
        cursor = await self._db.execute(
            """
            UPDATE nodes
            SET long_name = COALESCE(?, long_name),
                short_name = CASE
                    WHEN ? IS NOT NULL AND (
                        short_name IS NULL OR short_name = ''
                        OR LOWER(LTRIM(short_name, '!')) = ?
                    ) THEN ? ELSE short_name END,
                latitude = COALESCE(?, latitude),
                longitude = COALESCE(?, longitude)
            WHERE node_id = ? AND protocol = 'meshcore'
            RETURNING *
            """,
            (name, name, node_id[:4], name[:4] if name else None,
             position[0] if position else None, position[1] if position else None,
             row["node_id"]),
        )
        saved = await cursor.fetchone()
        await cursor.close()
        await self._db.commit()
        return self._row_to_node(dict(saved)) if saved else None

    async def get_all(self, limit: int = 500) -> list[Node]:
        rows = await self._db.fetch_all(
            f"SELECT * FROM nodes n WHERE {self._REMOTE} ORDER BY last_heard DESC LIMIT ?",
            (self._excluded_id(), limit),
        )
        return [self._row_to_node(r) for r in rows]

    async def get_count(self) -> int:
        row = await self._db.fetch_one(
            f"SELECT COUNT(*) as cnt FROM nodes n WHERE {self._REMOTE}", (self._excluded_id(),)
        )
        return row["cnt"] if row else 0

    async def get_active_count(
        self, hours: int = 24, protocol: str | None = None
    ) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        query = f"SELECT COUNT(*) as cnt FROM nodes n WHERE {self._REMOTE} AND last_heard >= ?"
        params: tuple = (self._excluded_id(), cutoff)
        if protocol:
            query += " AND protocol = ?"
            params += (protocol,)
        row = await self._db.fetch_one(query, params)
        return row["cnt"] if row else 0

    async def get_with_position(self) -> list[Node]:
        rows = await self._db.fetch_all(
            f"SELECT * FROM nodes n WHERE {self._REMOTE} "
            "AND latitude IS NOT NULL AND longitude IS NOT NULL", (self._excluded_id(),)
        )
        return [self._row_to_node(r) for r in rows]

    async def get_latest_capture_source(self, source_id: str) -> Optional[str]:
        """Capture source that most recently heard a packet from *source_id*.

        Used to route outbound replies through the same radio that can
        reach the contact. Credit: javastraat/meshpoint ``f6b2bcd``.
        """
        row = await self._db.fetch_one(
            "SELECT capture_source FROM packets WHERE source_id = ? "
            "ORDER BY timestamp DESC LIMIT 1",
            (source_id,),
        )
        return row["capture_source"] if row else None

    async def get_all_with_signal(self, limit: int = 500) -> list[dict]:
        """Return nodes with latest signal and telemetry from joined tables."""
        rows = await self._db.fetch_all(
            f"""
            SELECT n.*,
                   p.rssi AS latest_rssi,
                   p.snr AS latest_snr,
                   p.hop_limit AS latest_hop_limit,
                   p.hop_start AS latest_hop_start,
                   p.capture_source AS latest_capture_source,
                   p.spreading_factor AS latest_spreading_factor,
                   p.bandwidth_khz AS latest_bandwidth_khz,
                   t.battery_level AS latest_battery,
                   t.voltage AS latest_voltage,
                   t.temperature AS latest_temperature,
                   t.humidity AS latest_humidity,
                   t.channel_utilization AS latest_channel_util,
                   t.air_util_tx AS latest_air_util
            FROM nodes n
            LEFT JOIN (
                SELECT source_id,
                       rssi, snr, hop_limit, hop_start, capture_source,
                       spreading_factor, bandwidth_khz,
                       ROW_NUMBER() OVER (PARTITION BY source_id ORDER BY timestamp DESC) AS rn
                FROM packets
            ) p ON p.source_id = n.node_id AND p.rn = 1
            LEFT JOIN (
                SELECT node_id,
                       battery_level, voltage, temperature, humidity,
                       channel_utilization, air_util_tx,
                       ROW_NUMBER() OVER (PARTITION BY node_id ORDER BY timestamp DESC) AS rn
                FROM telemetry
            ) t ON t.node_id = n.node_id AND t.rn = 1
            WHERE {self._REMOTE}
            ORDER BY n.last_heard DESC
            LIMIT ?
            """,
            (self._excluded_id(), limit),
        )
        return [self._enrich_row(row) for row in rows]

    @staticmethod
    def _enrich_row(row: dict) -> dict:
        """Build an enriched node dict from a joined query row."""
        node = NodeRepository._row_to_node(row)
        d = node.to_dict()
        d["latest_rssi"] = row.get("latest_rssi")
        d["latest_snr"] = row.get("latest_snr")
        d["latest_capture_source"] = row.get("latest_capture_source")
        d["latest_spreading_factor"] = row.get("latest_spreading_factor")
        d["latest_bandwidth_khz"] = row.get("latest_bandwidth_khz")
        d["latest_battery"] = row.get("latest_battery")
        d["latest_voltage"] = row.get("latest_voltage")
        d["latest_temperature"] = row.get("latest_temperature")
        d["latest_humidity"] = row.get("latest_humidity")
        d["latest_channel_util"] = row.get("latest_channel_util")
        d["latest_air_util"] = row.get("latest_air_util")
        hop_start = row.get("latest_hop_start", 0) or 0
        hop_limit = row.get("latest_hop_limit", 0) or 0
        d["latest_hops"] = max(0, hop_start - hop_limit)
        return d

    async def increment_packet_count(self, node_id: str) -> None:
        await self._db.execute(
            "UPDATE nodes SET packet_count = packet_count + 1, last_heard = ? WHERE node_id = ?",
            (datetime.now(timezone.utc).isoformat(), node_id),
        )
        await self._db.commit()

    async def count_phantom_rows(self) -> int:
        """Count node rows with no packets and no identifying names."""
        row = await self._db.fetch_one(
            f"SELECT COUNT(*) AS cnt FROM nodes WHERE {PHANTOM_ROW_PREDICATE}"
        )
        return int(row["cnt"]) if row else 0

    async def delete_phantom_rows(self) -> int:
        """Delete phantom node rows; returns number of rows removed."""
        result = await self._db.execute(
            f"DELETE FROM nodes WHERE {PHANTOM_ROW_PREDICATE}"
        )
        await self._db.commit()
        return int(getattr(result, "rowcount", 0) or 0)

    @staticmethod
    def _row_to_node(row: dict) -> Node:
        return Node(
            node_id=row["node_id"],
            long_name=row.get("long_name"),
            short_name=row.get("short_name"),
            hardware_model=row.get("hardware_model"),
            firmware_version=row.get("firmware_version"),
            protocol=row.get("protocol", "meshtastic"),
            role=row.get("role"),
            public_key=row.get("public_key"),
            latitude=row.get("latitude"),
            longitude=row.get("longitude"),
            altitude=row.get("altitude"),
            last_heard=datetime.fromisoformat(row["last_heard"]),
            first_seen=datetime.fromisoformat(row["first_seen"]),
            packet_count=row.get("packet_count", 0),
        )
