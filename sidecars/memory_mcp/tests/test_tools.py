"""Each tool hits the right method, path and JSON body, and returns the backend JSON."""
import json

import pytest

from conftest import CID, SID, structured, text_of

CLIENT = {"client_id": CID, "display_name": "Zhang San", "status": "active",
          "created_at": "2026-12-01T00:00:00Z"}

# (tool, args, method, path, expected JSON body or None, backend status, backend body,
#  expected structured output)
CASES = [
    ("memory_list_clients", {}, "GET", "/memory/clients", None, 200, [CLIENT],
     {"clients": [CLIENT]}),
    ("memory_create_client", {"display_name": "Zhang San"}, "POST", "/memory/clients",
     {"display_name": "Zhang San"}, 201, CLIENT, CLIENT),
    ("memory_add_session",
     {"client_id": CID, "text": "hello", "source_type": "lawyer_message"},
     "POST", f"/memory/clients/{CID}/sessions",
     {"text": "hello", "source_type": "lawyer_message"}, 201, {"session_id": SID},
     {"session_id": SID}),
    ("memory_add_session",
     {"client_id": CID, "text": "hi", "source_type": "client_conversation",
      "occurred_at": "2026-12-01T10:00:00+08:00", "source": "wechat"},
     "POST", f"/memory/clients/{CID}/sessions",
     {"text": "hi", "source_type": "client_conversation",
      "occurred_at": "2026-12-01T10:00:00+08:00", "source": "wechat"}, 201,
     {"session_id": SID}, {"session_id": SID}),
    ("memory_list_sessions", {"client_id": CID}, "GET", f"/memory/clients/{CID}/sessions",
     None, 200, [{"session_id": SID}], {"sessions": [{"session_id": SID}]}),
    ("memory_get_session", {"client_id": CID, "session_id": SID}, "GET",
     f"/memory/clients/{CID}/sessions/{SID}", None, 200, {"session_id": SID, "text": "t"},
     {"session_id": SID, "text": "t"}),
    ("memory_full_text", {"client_id": CID}, "GET", f"/memory/clients/{CID}/full_text",
     None, 200, {"client_id": CID, "text": "abc"}, {"client_id": CID, "text": "abc"}),
    ("memory_recall", {"client_id": CID, "query": "q"}, "POST",
     f"/memory/clients/{CID}/recall", {"query": "q", "k": 5}, 200,
     {"client_id": CID, "results": []}, {"client_id": CID, "results": []}),
    ("memory_recall", {"client_id": CID, "query": "q", "k": 12}, "POST",
     f"/memory/clients/{CID}/recall", {"query": "q", "k": 12}, 200,
     {"client_id": CID, "results": []}, {"client_id": CID, "results": []}),
]


@pytest.mark.parametrize("tool,args,method,path,body,status,resp,out", CASES,
                         ids=[f"{c[0]}-{i}" for i, c in enumerate(CASES)])
def test_tool_hits_route(h, fake, tool, args, method, path, body, status, resp, out):
    fake.routes[(method, path)] = (status, resp)
    assert structured(h.call(tool, args)) == out
    assert len(fake.calls) == 1
    req = fake.calls[0]
    assert (req.method, req.url.path) == (method, path)
    assert str(req.url).startswith("http://backend.test:8000/memory/")
    assert (json.loads(req.content) if req.content else None) == body


def test_delete_with_matching_name_gets_then_deletes(h, fake):
    fake.routes[("GET", f"/memory/clients/{CID}")] = (200, CLIENT)
    fake.routes[("DELETE", f"/memory/clients/{CID}")] = (
        200, {"client_id": CID, "deleted": {"sessions": 2}, "remaining": {}})
    out = structured(h.call("memory_delete_client",
                            {"client_id": CID, "confirm_display_name": "Zhang San"}))
    assert out["client_id"] == CID
    assert [(c.method, c.url.path) for c in fake.calls] == [
        ("GET", f"/memory/clients/{CID}"), ("DELETE", f"/memory/clients/{CID}")]


@pytest.mark.parametrize("given", ["Zhang Si", "zhang san", "Zhang San ", "", "Zhang"])
def test_delete_name_mismatch_makes_no_delete_call(h, fake, given):
    fake.routes[("GET", f"/memory/clients/{CID}")] = (200, CLIENT)
    fake.routes[("DELETE", f"/memory/clients/{CID}")] = (200, {"client_id": CID})
    res = h.call("memory_delete_client", {"client_id": CID, "confirm_display_name": given})
    assert res["isError"] is True
    assert "nothing was deleted" in text_of(res)
    assert "Zhang" not in text_of(res)                      # neither name echoed
    assert [c.method for c in fake.calls] == ["GET"]
    assert h.audit_lines()[-1]["status"] == "confirm_mismatch"


def test_delete_when_client_lookup_fails_makes_no_delete_call(h, fake):
    fake.routes[("GET", f"/memory/clients/{CID}")] = (404, {"detail": "Client not found"})
    fake.routes[("DELETE", f"/memory/clients/{CID}")] = (200, {"client_id": CID})
    res = h.call("memory_delete_client", {"client_id": CID, "confirm_display_name": "x"})
    assert res["isError"] is True
    assert [c.method for c in fake.calls] == ["GET"]


def test_delete_when_stored_name_missing_makes_no_delete_call(h, fake):
    fake.routes[("GET", f"/memory/clients/{CID}")] = (200, {"client_id": CID})
    fake.routes[("DELETE", f"/memory/clients/{CID}")] = (200, {"client_id": CID})
    res = h.call("memory_delete_client", {"client_id": CID, "confirm_display_name": ""})
    assert res["isError"] is True
    assert [c.method for c in fake.calls] == ["GET"]


@pytest.mark.parametrize("bad", ["../documents", "..", "a/b", "a%2Fb", "x?y=1", "",
                                 "a" * 65, "abc def", "a.b"])
@pytest.mark.parametrize("tool,extra", [
    ("memory_list_sessions", {}),
    ("memory_full_text", {}),
    ("memory_recall", {"query": "q"}),
    ("memory_add_session", {"text": "t", "source_type": "manual_note"}),
    ("memory_delete_client", {"confirm_display_name": "x"}),
])
def test_bad_client_id_never_reaches_backend(h, fake, tool, extra, bad):
    res = h.call(tool, {"client_id": bad, **extra})
    assert res["isError"] is True
    assert fake.calls == []


def test_bad_session_id_never_reaches_backend(h, fake):
    res = h.call("memory_get_session", {"client_id": CID, "session_id": "../../search"})
    assert res["isError"] is True
    assert fake.calls == []


def test_source_type_has_no_default_and_is_enumerated(h, fake):
    tools = {t["name"]: t for t in h.rpc("tools/list").json()["result"]["tools"]}
    schema = tools["memory_add_session"]["inputSchema"]
    assert "source_type" in schema["required"]
    st = schema["properties"]["source_type"]
    assert "default" not in st
    assert set(st["enum"]) == {"client_conversation", "lawyer_message", "assistant_reply",
                               "manual_note"}
    desc = tools["memory_add_session"]["description"]
    for word in ("client_conversation", "lawyer_message", "assistant_reply", "manual_note",
                 "honestly", "如实"):
        assert word in desc
    res = h.call("memory_add_session", {"client_id": CID, "text": "t"})
    assert res["isError"] is True and fake.calls == []
    res = h.call("memory_add_session", {"client_id": CID, "text": "t", "source_type": "x"})
    assert res["isError"] is True and fake.calls == []


def test_full_text_is_named_the_default_path(h):
    r = h.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                             "clientInfo": {"name": "t", "version": "0"}})
    instructions = r.json()["result"]["instructions"]
    assert "memory_full_text" in instructions and "FIRST" in instructions
    tools = {t["name"]: t for t in h.rpc("tools/list").json()["result"]["tools"]}
    assert "DEFAULT" in tools["memory_full_text"]["description"]
    assert "too large" in tools["memory_recall"]["description"]


def test_recall_k_bounds_checked_before_backend(h, fake):
    for k in (0, 51):
        res = h.call("memory_recall", {"client_id": CID, "query": "q", "k": k})
        assert res["isError"] is True
    assert fake.calls == []
