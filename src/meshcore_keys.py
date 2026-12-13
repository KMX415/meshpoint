"""MeshCore saved key compatibility and companion representation."""

from __future__ import annotations

import hashlib
import re

ZERO_SECRET = bytes(16)


def meshcore_channel_secret(key_hex: object) -> bytes | None:
    """Decode exactly 16 bytes, including the two historical zero forms."""
    if not isinstance(key_hex, str):
        return None
    key = key_hex.strip()
    if key_hex == "" or key == "0" * 64:
        return ZERO_SECRET
    if not re.fullmatch(r"[0-9a-fA-F]{32}", key):
        return None
    return bytes.fromhex(key)


def companion_secret(name: str, key_hex: object) -> bytes | None:
    """MeshCore set_channel derives # channels from the name even with an explicit key."""
    secret = meshcore_channel_secret(key_hex)
    if secret is None or not isinstance(name, str) or not name.strip():
        return None
    if name.startswith("#"):
        derived = hashlib.sha256(name.encode("utf-8")).digest()[:16]
        # Never silently replace a private key with a name-derived secret.
        return derived if secret in (ZERO_SECRET, derived) else None
    return secret
