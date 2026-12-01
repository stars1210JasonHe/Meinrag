"""Offline harness: the real ASGI app (auth middleware + FastMCP streamable HTTP) in a
Starlette TestClient, with the backend replaced by an httpx.MockTransport that records
every request. No network, no secrets."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
import pytest
from starlette.testclient import TestClient

from meinrag_memory_mcp.audit import AuditLog
from meinrag_memory_mcp.config import load_settings
from meinrag_memory_mcp.server import build_app

TOKEN = "TOKMARK_q7Zx-9_abcDEF"           # ASCII marker: GBK consoles must not mangle it
AUTH = f"Bearer {TOKEN}"
CID = "0123456789abcdef0123456789abcdef"
SID = "fedcba9876543210fedcba9876543210"
BACKEND = "http://backend.test:8000"


@dataclass
class FakeBackend:
    """routes: (METHOD, path) -> (status, json body) or a callable(request) -> Response."""
    routes: dict[tuple[str, str], Any] = field(default_factory=dict)
    calls: list[httpx.Request] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        spec = self.routes.get((request.method, request.url.path))
        if spec is None:
            return httpx.Response(404, json={"detail": "no fake route"})
        if callable(spec):
            return spec(request)
        status, body = spec
        if isinstance(body, (bytes, str)):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    def bodies(self) -> list[Any]:
        return [json.loads(c.content) if c.content else None for c in self.calls]


class Harness:
    def __init__(self, tmp_path, backend: FakeBackend):
        self.backend = backend
        self.audit_path = tmp_path / "audit.log"
        settings = load_settings({"MEINRAG_BACKEND_URL": BACKEND,
                                  "MEINRAG_AUDIT_LOG": str(self.audit_path)})
        self.audit = AuditLog(str(self.audit_path))
        self.app = build_app(settings, audit=self.audit,
                             transport=httpx.MockTransport(backend.handler))
        self.client = TestClient(self.app, raise_server_exceptions=True)
        self._id = 0

    def rpc(self, method: str, params: dict | None = None, *,
            headers: dict | list | None = None) -> httpx.Response:
        self._id += 1
        h = {"accept": "application/json, text/event-stream",
             "content-type": "application/json"}
        hdrs: Any
        if isinstance(headers, list):
            hdrs = list(h.items()) + headers
        else:
            h.update({"authorization": AUTH} if headers is None else headers)
            hdrs = h
        body = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        return self.client.post("/mcp", content=json.dumps(body), headers=hdrs)

    def call(self, tool: str, args: dict | None = None, **kw) -> dict:
        r = self.rpc("tools/call", {"name": tool, "arguments": args or {}}, **kw)
        assert r.status_code == 200, r.text
        return r.json()["result"]

    def audit_lines(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        return [json.loads(x) for x in self.audit_path.read_text(encoding="utf-8").splitlines()]

    def close(self):
        self.client.__exit__(None, None, None)
        self.audit.close()


@pytest.fixture
def fake() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def h(tmp_path, fake) -> Harness:
    harness = Harness(tmp_path, fake)
    harness.client.__enter__()          # runs the lifespan (MCP session manager)
    yield harness
    harness.close()


def text_of(result: dict) -> str:
    return "".join(c.get("text", "") for c in result.get("content", []))


def structured(result: dict) -> Any:
    assert not result.get("isError"), text_of(result)
    return result["structuredContent"]


Route = Callable[[httpx.Request], httpx.Response]
