"""Meshradar cloud uplink settings for the Configuration panel."""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.audit import AuditLogWriter
from src.api.audit.dependencies import get_audit_writer
from src.api.auth.dependencies import require_admin
from src.api.auth.jwt_session import SessionClaims
from src.config import AppConfig, save_section_to_yaml

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/config", tags=["config"])

_config: AppConfig | None = None


def init_routes(config: AppConfig) -> None:
    global _config
    _config = config


def reset_routes() -> None:
    global _config
    _config = None


def build_upstream_status(upstream) -> dict:
    """Dashboard shape for Meshradar uplink tuning.

    ``upstream.enabled`` is intentionally omitted: disabling cloud uplink
    stays a ``local.yaml`` / wizard concern, not a dashboard toggle.
    """
    token = (upstream.auth_token or "").strip()
    # Config is visible to viewers. Keep custom paths and query parameters
    # out of both the read response and the save confirmation.
    try:
        parsed = urlsplit(upstream.url)
        redacted = (
            not parsed.hostname or parsed.username is not None
            or parsed.path not in ("", "/") or bool(parsed.query or parsed.fragment)
        )
    except (TypeError, ValueError):
        redacted = True
    return {
        "url": "" if redacted else upstream.url,
        **({"url_redacted": True} if redacted else {}),
        "reconnect_interval_seconds": upstream.reconnect_interval_seconds,
        "buffer_max_size": upstream.buffer_max_size,
        "auth_token_set": bool(token),
    }


class UpstreamUpdate(BaseModel):
    url: str | None = None
    reconnect_interval_seconds: int | None = Field(None, ge=1, le=3600)
    buffer_max_size: int | None = Field(None, ge=100, le=100_000)
    auth_token: str | None = None
    auth_token_unchanged: bool = True


@router.put("/upstream")
async def update_upstream(
    req: UpstreamUpdate,
    _claims: SessionClaims = Depends(require_admin),
    audit: AuditLogWriter = Depends(get_audit_writer),
):
    """Persist Meshradar uplink settings. Requires service restart."""
    if _config is None:
        raise HTTPException(503, "Config not loaded")

    current = _config.upstream
    url = current.url if req.url is None else req.url.strip()
    try:
        target = urlsplit(url)
        if (target.scheme != "wss" or not target.hostname or target.username is not None
                or target.fragment or target.port == 0):
            raise ValueError
    except ValueError as exc:
        raise HTTPException(400, "Use a secure wss:// address without login details") from exc
    try:
        prior = urlsplit(current.url)
        changed_origin = (prior.scheme, prior.hostname, prior.port or 443) != (
            target.scheme, target.hostname, target.port or 443
        )
    except (TypeError, ValueError):
        # Repairing a malformed saved URL also requires an explicit key.
        changed_origin = True
    if changed_origin and current.auth_token and (
        req.auth_token_unchanged or req.auth_token is None
    ):
        raise HTTPException(400, "Enter the key for the new server before switching")

    updates = {"url": url}
    if req.reconnect_interval_seconds is not None:
        updates["reconnect_interval_seconds"] = req.reconnect_interval_seconds
    if req.buffer_max_size is not None:
        updates["buffer_max_size"] = req.buffer_max_size

    if not req.auth_token_unchanged and req.auth_token is not None:
        token = req.auth_token.strip()
        if not token:
            raise HTTPException(400, "An API key is required for Meshpoint activation")
        updates["auth_token"] = token

    with audit.timed_action(
        user=_claims.subject,
        action="config.upstream_update",
        params={"transport": url.split(":", 1)[0]},
    ):
        try:
            save_section_to_yaml("upstream", updates)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        upstream = _config.upstream
        for name, value in updates.items():
            setattr(upstream, name, value)

    logger.info("Upstream config updated, restart required")

    return {
        "saved": True,
        "restart_required": True,
        "upstream": build_upstream_status(upstream),
    }
