"""Settings from the environment. This sidecar holds NO secret: callers bring their own
client-memory bearer token, which is passed through to the backend unchanged."""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    backend_base_url: str    # MEINRAG_BACKEND_URL
    bind_host: str           # MEINRAG_MCP_HOST
    bind_port: int           # MEINRAG_MCP_PORT
    request_timeout: float   # MEINRAG_REQUEST_TIMEOUT (seconds)
    audit_log_path: str      # MEINRAG_AUDIT_LOG

    def url(self, path: str) -> str:
        return self.backend_base_url.rstrip("/") + path


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name}={raw!r} is not an integer") from exc


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name}={raw!r} is not a number") from exc


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    url = (env.get("MEINRAG_BACKEND_URL") or "http://backend:8000").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"MEINRAG_BACKEND_URL must start with http:// or https://, got {url!r}")
    port = _int(env, "MEINRAG_MCP_PORT", 8770)
    if not 1 <= port <= 65535:
        raise ValueError(f"MEINRAG_MCP_PORT out of range: {port}")
    timeout = _float(env, "MEINRAG_REQUEST_TIMEOUT", 60.0)
    if timeout <= 0:
        raise ValueError(f"MEINRAG_REQUEST_TIMEOUT must be > 0, got {timeout}")
    return Settings(
        backend_base_url=url,
        bind_host=(env.get("MEINRAG_MCP_HOST") or "0.0.0.0").strip(),
        bind_port=port,
        request_timeout=timeout,
        audit_log_path=(env.get("MEINRAG_AUDIT_LOG") or "/data/meinrag_mcp_memory_audit.log").strip(),
    )
