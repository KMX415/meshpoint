"""Meshtastic radio header fields shared by originated and forwarded packets."""


def transmitter_marker(node_id: int) -> int:
    """Match firmware NodeDB.getLastByteOfNodeNum, which reserves zero."""
    return (node_id & 0xFF) or 0xFF
