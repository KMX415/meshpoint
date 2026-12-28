"""Admission for original MeshCore companion RX_LOG_DATA records (schema 3).

The signature covers the identity, time and advert contents. The received route,
relay path and serial envelope are observations, not authenticated sender intent.
"""

import struct
import unicodedata

from Crypto.Signature.eddsa import import_public_key
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


_ED25519_ORDER = 2**252 + 27742317777372353535851937790883648493


def _valid_point(encoded: bytes) -> bool:
    """Require a canonical, nonidentity Ed25519 key in the prime-order subgroup."""
    key = import_public_key(encoded)
    point = key.pointQ
    # Check both coordinates. Some backends treat both x=0 points as infinity.
    return (
        key.export_key(format="raw") == encoded
        and point.xy != (0, 1)
        and (point * _ED25519_ORDER).xy == (0, 1)
    )


def _body(record: bytes) -> bytes:
    if not isinstance(record, bytes) or not 106 <= len(record) <= 176:
        return b""
    if record[0] != 0x88 or record[3] != 0x11:  # RX log, v0 unscoped flood ADVERT
        return b""
    width, count = 1 + (record[4] >> 6), record[4] & 63
    if width > 3 or width * count > 64:
        return b""
    body = record[5 + width * count:]
    return body if 101 <= len(body) <= 132 else b""


def candidate_after(record: bytes, started: int) -> bool:
    """Cheap session fence only. Always verify the candidate before queueing."""
    body = _body(record)
    return bool(body) and int.from_bytes(body[32:36], "little") > started


def _valid_app(app: bytes) -> bool:
    flags, rest = app[0], app[1:]
    if flags & 0x60 or (flags & 15) not in (1, 2, 3, 4):
        return False
    if flags & 0x10:
        if len(rest) < 8:
            return False
        lat, lon = struct.unpack_from("<ii", rest)
        if abs(lat) > 90_000_000 or abs(lon) > 180_000_000 or lat == lon == 0:
            return False
        rest = rest[8:]
    if bool(flags & 0x80) != bool(rest):
        return False
    if not rest:
        return bool(flags & 0x10)
    try:
        name = rest.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if "&" in name:
        # Admit plain names like "R&D" even when the sender withdraws GPS.
        # The server hides the label. Never escape or rewrite signed bytes.
        return any(ch.isalnum() for ch in name) and all(
            ch.isalnum() or ch in " &" for ch in name
        )
    return bool(name.strip()) and not any(
        ch in "<>" or unicodedata.category(ch).startswith("C") for ch in name
    )


def eligible_log(raw_log_bytes: bytes, now_int_seconds: int) -> bool:
    """Check the exact record at capture and immediately before transmission."""
    body = _body(raw_log_bytes)
    if not body or type(now_int_seconds) is not int:
        return False
    key, emitted, signature = struct.unpack_from("<32sI64s", body)
    if not 0 <= now_int_seconds - emitted < 60 or not _valid_app(body[100:]):
        return False
    try:
        if not _valid_point(key):
            return False
        Ed25519PublicKey.from_public_bytes(key).verify(signature, body[:36] + body[100:])
    except (InvalidSignature, ValueError, UnsupportedAlgorithm):
        return False
    return True
