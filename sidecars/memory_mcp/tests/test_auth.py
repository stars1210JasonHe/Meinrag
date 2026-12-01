"""Pass-through auth: the exact header reaches the backend; no header -> 401 here and
the backend is never called."""
import pytest

from conftest import AUTH, CID, structured
from meinrag_memory_mcp.server import parse_bearer


@pytest.mark.parametrize("value", [
    AUTH,
    "bearer TOKMARK_lower-scheme",        # scheme casing must survive (no re-building)
    "Bearer  TOKMARK_two-spaces",          # spacing must survive
    "BEARER TOKMARK.with~odd+chars/=",
])
def test_authorization_header_forwarded_byte_exact(h, fake, value):
    fake.routes[("GET", "/memory/clients")] = (200, [])
    structured(h.call("memory_list_clients", headers={"authorization": value}))
    assert len(fake.calls) == 1
    raw = [v for k, v in fake.calls[0].headers.raw if k.lower() == b"authorization"]
    assert raw == [value.encode("ascii")]


def test_only_authorization_forwarded_no_user_id(h, fake):
    fake.routes[("GET", "/memory/clients")] = (200, [])
    h.call("memory_list_clients", headers={"authorization": AUTH, "x-user-id": "admin",
                                           "cookie": "c=1", "x-forwarded-for": "1.2.3.4"})
    sent = {k.lower() for k, _ in fake.calls[0].headers.raw}
    assert b"x-user-id" not in sent and b"cookie" not in sent
    assert b"x-forwarded-for" not in sent


@pytest.mark.parametrize("headers", [
    {},                                         # no header at all
    {"authorization": ""},
    {"authorization": "Bearer"},
    {"authorization": "Bearer "},
    {"authorization": "Bearer    "},
    {"authorization": "Basic dXNlcjpwYXNz"},
    {"authorization": "TOKMARK_bare_token"},
    {"authorization": "Bearertoken"},
])
def test_missing_or_non_bearer_is_401_without_backend_call(h, fake, headers):
    fake.routes[("GET", "/memory/clients")] = (200, [])
    r = h.rpc("tools/call", {"name": "memory_list_clients", "arguments": {}},
              headers=headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert fake.calls == []
    assert [x["status"] for x in h.audit_lines()] == ["sidecar_401"]


def test_two_authorization_headers_rejected(h, fake):
    fake.routes[("GET", "/memory/clients")] = (200, [])
    r = h.rpc("tools/call", {"name": "memory_list_clients", "arguments": {}},
              headers=[("authorization", AUTH), ("authorization", "Bearer other")])
    assert r.status_code == 401
    assert fake.calls == []


def test_tools_list_also_needs_bearer(h, fake):
    assert h.rpc("tools/list", headers={}).status_code == 401


def test_positive_control_same_request_with_header_reaches_backend(h, fake):
    # Control for the 401 tests: the identical call WITH a header does call the backend,
    # so "0 calls" above is the middleware, not a broken route table.
    fake.routes[("GET", f"/memory/clients/{CID}/sessions")] = (200, [])
    structured(h.call("memory_list_sessions", {"client_id": CID}))
    assert len(fake.calls) == 1


def test_parse_bearer_unit():
    assert parse_bearer([(b"authorization", b"Bearer x")]) == (b"Bearer x", b"x")
    assert parse_bearer([(b"Authorization", b"bearer y")]) == (b"bearer y", b"y")
    assert parse_bearer([]) is None
    assert parse_bearer([(b"authorization", b"Bearer x")] * 2) is None


def test_tool_refuses_without_middleware_stash(tmp_path, fake):
    # Defence in depth: even if the middleware were not mounted, a tool with no
    # validated header refuses and makes no backend call.
    import httpx
    from starlette.testclient import TestClient

    from meinrag_memory_mcp.audit import AuditLog
    from meinrag_memory_mcp.config import load_settings
    from meinrag_memory_mcp.server import build_server

    s = load_settings({"MEINRAG_BACKEND_URL": "http://backend.test:8000"})
    audit = AuditLog(str(tmp_path / "a.log"))
    app = build_server(s, audit=audit,
                       transport=httpx.MockTransport(fake.handler)).streamable_http_app()
    fake.routes[("GET", "/memory/clients")] = (200, [])
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "memory_list_clients", "arguments": {}}}
    with TestClient(app) as c:
        r = c.post("/mcp", json=body, headers={
            "accept": "application/json, text/event-stream", "authorization": AUTH})
    audit.close()
    assert r.json()["result"]["isError"] is True
    assert fake.calls == []
