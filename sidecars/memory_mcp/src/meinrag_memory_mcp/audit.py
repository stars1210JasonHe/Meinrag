"""One JSON line per call: who (token fingerprint), what (tool, client_id), outcome
(backend status), size (char counts) and duration.

NEVER written here: the token, any session text, query, display_name or backend body.
The fingerprint is sha256(token)[:8] -- the first 8 hex digits of the hash the backend
stores in memory_tokens.token_hash, so an audit line can be matched to a token row
without the token ever being written down.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler


def token_fingerprint(token: bytes | str | None) -> str:
    if not token:
        return "-"
    raw = token.encode("utf-8") if isinstance(token, str) else token
    return hashlib.sha256(raw).hexdigest()[:8]


class AuditLog:
    """A private (unregistered, non-propagating) logger with its own file handler, so
    audit lines never reach the root logger / stdout, and two instances (tests) never
    share handlers. Opening the file at construction makes an unwritable path a
    startup failure instead of silently missing audit lines."""

    FIELDS = ("ts", "tool", "client_id", "status", "chars_in", "chars_out", "duration_ms",
              "token_fp")

    def __init__(self, path: str) -> None:
        self.path = path
        self._logger = logging.Logger("meinrag_memory_mcp.audit", level=logging.INFO)
        self._logger.propagate = False
        handler = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=5,
                                      encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger.addHandler(handler)
        self._handler = handler

    def write(self, *, tool: str, client_id: str | None, status: int | str,
              chars_in: int, chars_out: int, duration_ms: float, token_fp: str) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "tool": tool,
            "client_id": client_id,
            "status": status,
            "chars_in": chars_in,
            "chars_out": chars_out,
            "duration_ms": round(duration_ms, 1),
            "token_fp": token_fp,
        }
        self._logger.info(json.dumps(record, ensure_ascii=False))

    def close(self) -> None:
        self._handler.close()
