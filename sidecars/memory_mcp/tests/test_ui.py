"""Read-only viewer at /ui: auth pass-through, the 401 path, security headers, XSS-safe
rendering, read-only surface, audit format, and no token/text/query in any log. The
existing /mcp tests are unchanged and must still pass (they are the proof that /mcp did
not change); test_mcp_* below adds a couple of direct checks."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from importlib import resources
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette

from conftest import AUTH, CID, SID, TOKEN
from meinrag_memory_mcp.audit import AuditLog
from meinrag_memory_mcp.backend import Backend
from meinrag_memory_mcp.config import load_settings
from meinrag_memory_mcp.ui import CSP, build_ui_routes, is_public

STATIC = resources.files("meinrag_memory_mcp").joinpath("static")
APP_JS = STATIC.joinpath("app.js").read_text(encoding="utf-8")
INDEX = STATIC.joinpath("index.html").read_text(encoding="utf-8")
CSS = STATIC.joinpath("app.css").read_text(encoding="utf-8")
DOM_CHECK = Path(__file__).with_name("ui_dom_check.js")

XSS = '<script>alert(1)</script><img src=x onerror="alert(2)">'
TEXT_MARK = "TEXTMARK_ui_session_7731"
QUERY_MARK = "QUERYMARK_ui_recall_4420"
NAME_MARK = "NAMEMARK_ui_display_6618"
API_PATHS = [("GET", "/ui/api/clients", None),
             ("GET", f"/ui/api/clients/{CID}/sessions", None),
             ("GET", f"/ui/api/clients/{CID}/sessions/{SID}", None),
             ("POST", f"/ui/api/clients/{CID}/recall", {"query": "q", "k": 5})]


def _routes(fake, name=NAME_MARK, text=TEXT_MARK):
    client = {"client_id": CID, "display_name": name, "status": "active",
              "created_at": "2026-12-01T10:00:00"}
    fake.routes.update({
        ("GET", "/memory/clients"): (200, [client]),
        ("GET", f"/memory/clients/{CID}"): (200, client),
        ("GET", f"/memory/clients/{CID}/sessions"): (200, [
            {"session_id": SID, "occurred_at": "2026-12-01T09:00:00", "source": name,
             "source_type": "client_conversation", "char_count": len(text), "chunk_count": 1}]),
        ("GET", f"/memory/clients/{CID}/sessions/{SID}"): (200, {
            "session_id": SID, "occurred_at": "2026-12-01T09:00:00", "source": name,
            "source_type": "client_conversation", "char_count": len(text), "text": text}),
        ("POST", f"/memory/clients/{CID}/recall"): (200, {
            "client_id": CID, "query": "echo", "results": [
                {"chunk_id": "c1", "session_id": SID, "chunk_index": 0, "start_char": 0,
                 "end_char": len(text), "text": text, "source": name,
                 "source_type": "client_conversation", "occurred_at": "2026-12-01T09:00:00",
                 "score": 0.5}]}),
    })


def _get(h, method, path, body=None, headers=None):
    hdrs = {"authorization": AUTH} if headers is None else headers
    if method == "GET":
        return h.client.get(path, headers=hdrs)
    return h.client.post(path, content=json.dumps(body), headers={
        **hdrs, "content-type": "application/json"})


# ── static shell ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path,ctype", [("/ui", "text/html"), ("/ui/", "text/html"),
                                        ("/ui/app.js", "text/javascript"),
                                        ("/ui/app.css", "text/css")])
def test_static_served_without_token_with_security_headers(h, fake, path, ctype):
    r = h.client.get(path)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(ctype)
    assert r.headers["content-security-policy"] == CSP
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-frame-options"] == "DENY"
    assert fake.calls == []
    assert h.audit_lines() == []


def test_csp_is_strict():
    d = dict(p.strip().split(" ", 1) for p in CSP.split(";"))
    assert d["default-src"] == "'none'"
    for k in ("script-src", "style-src", "connect-src", "img-src"):
        assert d[k] == "'self'", k
    assert "unsafe" not in CSP and "*" not in CSP and "http" not in CSP
    assert d["frame-ancestors"] == "'none'"


def test_page_needs_nothing_inline_or_external():
    # every <script> has a same-origin src and no body; no inline style/handlers
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", INDEX, re.S | re.I)
    assert scripts and all('src="/ui/' in a and not body.strip() for a, body in scripts)
    assert not re.search(r"<style\b|\sstyle=|\son[a-z]+=", INDEX, re.I)
    for blob in (INDEX, APP_JS, CSS):
        assert not re.search(r"https?://|//cdn|@import|url\(", blob, re.I)


def test_only_exact_static_paths_are_public():
    assert is_public({"method": "GET", "path": "/ui"})
    assert is_public({"method": "HEAD", "path": "/ui/app.js"})
    for path in ("/ui/api/clients", "/ui/api", "/ui/x", "/uix", "/mcp", "/ui/app.js/"):
        assert not is_public({"method": "GET", "path": path}), path
    assert not is_public({"method": "POST", "path": "/ui"})


# ── auth ────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method,path,body", API_PATHS)
@pytest.mark.parametrize("headers", [{}, {"authorization": f"Basic {TOKEN}"},
                                     {"authorization": "Bearer "}])
def test_api_without_bearer_is_401_by_middleware_and_no_backend_call(h, fake, method, path,
                                                                     body, headers):
    _routes(fake)
    r = _get(h, method, path, body, headers=headers)
    assert r.status_code == 401
    assert r.headers.get("www-authenticate") == "Bearer"      # the middleware's 401
    assert fake.calls == []
    assert [(a["tool"], a["status"]) for a in h.audit_lines()] == [("-", "sidecar_401")]


def test_api_duplicate_authorization_header_refused(h, fake):
    _routes(fake)
    r = h.client.get("/ui/api/clients", headers=[("authorization", AUTH),
                                                 ("authorization", AUTH)])
    assert r.status_code == 401 and fake.calls == []


@pytest.mark.parametrize("method,path,body", API_PATHS)
def test_authorization_forwarded_byte_for_byte(h, fake, method, path, body):
    _routes(fake)
    raw = b"bEaReR  " + TOKEN.encode() + "é".encode("utf-8")   # odd case, space, non-ASCII
    r = _get(h, method, path, body, headers={"authorization": raw})
    assert r.status_code == 200, r.text
    assert fake.calls
    for c in fake.calls:
        assert [v for k, v in c.headers.raw if k.lower() == b"authorization"] == [raw]
        assert c.url.path.startswith("/memory/")


def test_handler_guard_without_middleware_refuses(tmp_path, fake):
    """Defence in depth: the routes alone (no middleware) never call the backend
    without an auth tuple on the scope."""
    from starlette.testclient import TestClient
    settings = load_settings({"MEINRAG_BACKEND_URL": "http://backend.test:8000",
                              "MEINRAG_AUDIT_LOG": str(tmp_path / "a.log")})
    audit = AuditLog(str(tmp_path / "a.log"))
    app = Starlette(routes=build_ui_routes(
        Backend(settings, transport=httpx.MockTransport(fake.handler)), audit))
    _routes(fake)
    with TestClient(app) as c:
        for method, path, body in API_PATHS:
            r = (c.get(path, headers={"authorization": AUTH}) if method == "GET" else
                 c.post(path, json=body, headers={"authorization": AUTH}))
            assert r.status_code == 401, path
    assert fake.calls == []
    audit.close()


def test_backend_401_is_passed_on_as_401(h, fake):
    fake.routes[("GET", "/memory/clients")] = (401, {"detail": "bad token " + TEXT_MARK})
    r = h.client.get("/ui/api/clients", headers={"authorization": AUTH})
    assert r.status_code == 401
    assert TEXT_MARK not in r.text                          # fixed message, no body echo


# ── data routes ─────────────────────────────────────────────────────────────────

def test_routes_return_backend_data_as_json(h, fake):
    _routes(fake, name=XSS, text=XSS)
    r = h.client.get("/ui/api/clients", headers={"authorization": AUTH})
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.json()["clients"][0]["display_name"] == XSS
    r = h.client.get(f"/ui/api/clients/{CID}/sessions", headers={"authorization": AUTH})
    assert r.json()["client"]["display_name"] == XSS
    assert r.json()["sessions"][0]["session_id"] == SID
    r = h.client.get(f"/ui/api/clients/{CID}/sessions/{SID}", headers={"authorization": AUTH})
    assert r.json()["text"] == XSS
    assert r.headers["content-type"].startswith("application/json")


@pytest.mark.parametrize("k", [5, 10, 30])
def test_recall_posts_query_and_k(h, fake, k):
    _routes(fake)
    r = _get(h, "POST", f"/ui/api/clients/{CID}/recall", {"query": QUERY_MARK, "k": k})
    assert r.status_code == 200
    assert r.json()["results"][0]["start_char"] == 0
    assert fake.bodies() == [{"query": QUERY_MARK, "k": k}]


@pytest.mark.parametrize("body", [{"query": "", "k": 5}, {"query": "q", "k": 0},
                                  {"query": "q", "k": 51}, {"query": "q", "k": "5"},
                                  {"query": "q", "k": True}, {"k": 5}, ["q"]])
def test_recall_bad_input_rejected_without_backend_call(h, fake, body):
    _routes(fake)
    r = _get(h, "POST", f"/ui/api/clients/{CID}/recall", body)
    assert r.status_code in (400, 422) and fake.calls == []


def test_recall_rejects_non_json_and_oversize(h, fake):
    _routes(fake)
    hdr = {"authorization": AUTH}
    assert h.client.post(f"/ui/api/clients/{CID}/recall", content=b"{nope",
                         headers=hdr).status_code == 400
    big = json.dumps({"query": "x" * 20000, "k": 5})
    assert h.client.post(f"/ui/api/clients/{CID}/recall", content=big,
                         headers=hdr).status_code == 413
    assert fake.calls == []


@pytest.mark.parametrize("path", [f"/ui/api/clients/{'x' * 65}/sessions",
                                  f"/ui/api/clients/{CID}/sessions/a.b",
                                  "/ui/api/clients/%2E%2E/sessions"])
def test_bad_ids_rejected_without_backend_call(h, fake, path):
    _routes(fake)
    r = h.client.get(path, headers={"authorization": AUTH})
    assert r.status_code in (400, 404) and fake.calls == []


@pytest.mark.parametrize("status,expect", [(404, 404), (503, 502), (500, 502)])
def test_backend_errors_mapped_to_fixed_messages(h, fake, status, expect):
    fake.routes[("GET", f"/memory/clients/{CID}/sessions/{SID}")] = (
        status, {"detail": TEXT_MARK})
    r = h.client.get(f"/ui/api/clients/{CID}/sessions/{SID}", headers={"authorization": AUTH})
    assert r.status_code == expect and TEXT_MARK not in r.text
    assert set(r.json()) == {"error"}


@pytest.mark.parametrize("method,path", [("POST", "/ui/api/clients"),
                                         ("DELETE", f"/ui/api/clients/{CID}"),
                                         ("POST", f"/ui/api/clients/{CID}/sessions"),
                                         ("DELETE", f"/ui/api/clients/{CID}/sessions/{SID}"),
                                         ("PUT", f"/ui/api/clients/{CID}/sessions/{SID}"),
                                         ("GET", f"/ui/api/clients/{CID}/recall")])
def test_read_only_no_write_routes(h, fake, method, path):
    _routes(fake)
    r = h.client.request(method, path, headers={"authorization": AUTH})
    assert r.status_code in (404, 405)
    assert fake.calls == []


def test_only_get_and_recall_post_reach_backend(h, fake):
    _routes(fake)
    for method, path, body in API_PATHS:
        _get(h, method, path, body)
    assert {(c.method, c.url.path) for c in fake.calls} <= {
        ("GET", "/memory/clients"), ("GET", f"/memory/clients/{CID}"),
        ("GET", f"/memory/clients/{CID}/sessions"),
        ("GET", f"/memory/clients/{CID}/sessions/{SID}"),
        ("POST", f"/memory/clients/{CID}/recall")}


# ── audit + leaks ───────────────────────────────────────────────────────────────

def test_audit_lines_same_format_as_mcp_tools(h, fake):
    _routes(fake)
    for method, path, body in API_PATHS:
        _get(h, method, path, body)
    h.call("memory_list_clients")
    lines = h.audit_lines()
    assert [a["tool"] for a in lines] == ["ui_list_clients", "ui_list_sessions",
                                          "ui_get_session", "ui_recall", "memory_list_clients"]
    assert len({tuple(a) for a in lines}) == 1                 # identical field list
    ui = lines[:4]
    assert [a["client_id"] for a in ui] == [None, CID, CID, CID]
    assert all(a["status"] == 200 for a in ui)
    assert ui[3]["chars_in"] == 1 and all(a["chars_out"] > 0 for a in ui)
    assert len({a["token_fp"] for a in lines}) == 1 and lines[0]["token_fp"] != "-"


def _exercise(h, fake):
    _routes(fake)
    for method, path, body in API_PATHS:
        b = {"query": QUERY_MARK, "k": 5} if body else None
        _get(h, method, path, b)
    _get(h, "GET", "/ui/api/clients", headers={"authorization": f"Basic {TOKEN}"})
    _get(h, "GET", f"/ui/api/clients/{CID}/sessions/bad.id")   # ids are not text; URL is the caller's
    fake.routes[("GET", "/memory/clients")] = (500, {"detail": TEXT_MARK + TOKEN})
    _get(h, "GET", "/ui/api/clients")


MARKS = (TOKEN, TEXT_MARK, QUERY_MARK, NAME_MARK)


@pytest.fixture
def all_logs():
    import logging
    records: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record):
            records.append(self.format(record))

    root = logging.getLogger()
    grab, old = Grab(level=logging.DEBUG), root.level
    root.addHandler(grab)
    root.setLevel(logging.DEBUG)
    yield records
    root.removeHandler(grab)
    root.setLevel(old)


def test_no_marker_in_audit_logs_or_console(h, fake, all_logs, capfd):
    _exercise(h, fake)
    out, err = capfd.readouterr()
    audit = h.audit_path.read_text(encoding="utf-8")
    # 4 ok + 401 + 500; a bad id is refused before any call and not audited (as for MCP)
    assert len(h.audit_lines()) == 6
    assert all_logs, "log capture saw nothing -- instrument is blind"
    blob = audit + "\n".join(all_logs) + out + err
    for m in MARKS:
        assert m not in blob, m


def test_leak_check_positive_control(h, fake, all_logs, capfd):
    """Same capture, a deliberately leaking audit/logger/print: every marker is seen."""
    import logging
    _exercise(h, fake)
    h.audit.write(tool=TEXT_MARK, client_id=NAME_MARK, status=QUERY_MARK, chars_in=0,
                  chars_out=0, duration_ms=0.0, token_fp=TOKEN)
    logging.getLogger("httpx").info("ctl %s", TOKEN)
    print(QUERY_MARK)
    out, err = capfd.readouterr()
    blob = h.audit_path.read_text(encoding="utf-8") + "\n".join(all_logs) + out + err
    for m in MARKS:
        assert m in blob, m


# ── client-side code (escaping, token storage) ─────────────────────────────────

_DANGEROUS = r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\s*\(|new\s+Function|DOMParser|createContextualFragment|srcdoc"


def _code_only(js: str) -> str:
    return re.sub(r"/\*.*?\*/|//[^\n]*", "", js, flags=re.S)


def test_js_has_no_html_sinks():
    assert not re.search(_DANGEROUS, _code_only(APP_JS))
    assert "textContent" in APP_JS


def test_js_static_check_positive_control():
    mutated = APP_JS.replace("e.textContent = String(text)", "e.innerHTML = String(text)")
    assert mutated != APP_JS
    assert re.search(_DANGEROUS, _code_only(mutated))


def test_token_only_in_session_storage():
    code = _code_only(APP_JS)
    assert "sessionStorage" in code
    for bad in ("localStorage", "document.cookie", "indexedDB", "location.hash",
                "location.search", "history.pushState", "history.replaceState"):
        assert bad not in code, bad
    # sent only as a header on same-origin relative /ui/api paths
    assert re.findall(r"fetch\(", code) == ["fetch("]
    assert "'Authorization': 'Bearer ' + token()" in code
    assert all(p.startswith("/ui/api/") for p in re.findall(r"call\('([^']+)'", code))
    assert "credentials: 'omit'" in code


def test_ui_labels_and_k_choices():
    for zh in ("客户", "律师", "助手", "备注"):
        assert zh in APP_JS
    for st in ("client_conversation", "lawyer_message", "assistant_reply", "manual_note"):
        assert st in APP_JS
    assert re.findall(r'<option value="(\d+)"', INDEX) == ["5", "10", "30"]
    assert 'lang="zh-CN"' in INDEX and "prefers-color-scheme: dark" in CSS
    assert 'name="viewport"' in INDEX


NODE = shutil.which("node")


def _dom_check(js_path: Path):
    return subprocess.run([NODE, str(DOM_CHECK), str(js_path)], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=60)


@pytest.mark.skipif(NODE is None and not os.environ.get("CI"), reason="node not installed")
def test_rendering_escapes_xss_payloads_in_a_dom(tmp_path):
    js = tmp_path / "app.js"
    js.write_text(APP_JS, encoding="utf-8")
    p = _dom_check(js)
    assert p.returncode == 0, p.stdout + p.stderr
    assert json.loads(p.stdout)["fails"] == []


@pytest.mark.skipif(NODE is None and not os.environ.get("CI"), reason="node not installed")
def test_dom_check_positive_control_catches_innerhtml(tmp_path):
    js = tmp_path / "app.js"
    js.write_text(APP_JS.replace("e.textContent = String(text)", "e.innerHTML = String(text)"),
                  encoding="utf-8")
    p = _dom_check(js)
    assert p.returncode != 0 and "forbidden" in (p.stdout + p.stderr)


# ── /mcp unchanged ──────────────────────────────────────────────────────────────

def test_mcp_still_requires_bearer(h, fake):
    r = h.rpc("tools/list", headers={})
    assert r.status_code == 401 and fake.calls == []


def test_mcp_tool_list_unchanged(h):
    r = h.rpc("tools/list")
    names = sorted(t["name"] for t in r.json()["result"]["tools"])
    assert names == sorted(["memory_list_clients", "memory_create_client",
                            "memory_add_session", "memory_list_sessions",
                            "memory_get_session", "memory_full_text", "memory_recall",
                            "memory_delete_client"])
