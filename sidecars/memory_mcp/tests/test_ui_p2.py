"""Viewer P2 (0.3.0): read-only proxies for facts / timeline / open-items / graph and
recall-c, plus the page's new views. Same properties as the P1 viewer (test_ui.py, which
is unchanged): Bearer-presence 401 with no backend call, Authorization forwarded byte for
byte, ids checked before any backend call, one audit line per call with no content, fixed
error messages, no write route (POST .../extract above all), and XSS-safe rendering."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from importlib import resources
from pathlib import Path

import pytest

import meinrag_memory_mcp
from conftest import AUTH, CID, SID, TOKEN
from meinrag_memory_mcp.audit import AuditLog
from meinrag_memory_mcp.backend import Backend
from meinrag_memory_mcp.config import load_settings
from meinrag_memory_mcp.ui import PUBLIC_PATHS, build_ui_routes, is_public

STATIC = resources.files("meinrag_memory_mcp").joinpath("static")
APP_JS = STATIC.joinpath("app.js").read_text(encoding="utf-8")
INDEX = STATIC.joinpath("index.html").read_text(encoding="utf-8")
DOM_CHECK = Path(__file__).with_name("ui_dom_check_p2.js")
PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"

FACT_MARK = "FACTMARK_p2_text_5512"
QUOTE_MARK = "QUOTEMARK_p2_quote_8830"
ENTITY_MARK = "ENTITYMARK_p2_name_2291"
REASON_MARK = "REASONMARK_p2_why_6604"
QUERY_MARK = "QUERYMARK_p2_recallc_1177"
MARKS = (TOKEN, FACT_MARK, QUOTE_MARK, ENTITY_MARK, REASON_MARK, QUERY_MARK)

GETS = [("facts", "ui_facts"), ("timeline", "ui_timeline"), ("open-items", "ui_open_items"),
        ("graph", "ui_graph")]
NEW_API = [("GET", f"/ui/api/clients/{CID}/{leaf}", None) for leaf, _ in GETS] + [
    ("POST", f"/ui/api/clients/{CID}/recall-c", {"query": "q", "k": 5})]
BAD_IDS = ["x" * 65, "a.b", "%2E%2E", "..%2Fsessions", "a%20b", "a%2Fb"]


def _fact(fid="f1"):
    return {"fact_id": fid, "session_id": SID, "fact_type": "client_statement",
            "text": FACT_MARK, "speaker": ENTITY_MARK, "speaker_role": "client",
            "source_type": "client_conversation", "stated_at": "2026-12-01T09:00:00",
            "event_date": None, "due_date": None, "status": "active", "subject": ENTITY_MARK,
            "exclusive": False, "quote": QUOTE_MARK, "quote_start": 0,
            "quote_end": len(QUOTE_MARK), "supersedes": [], "superseded_by": [],
            "entities": [ENTITY_MARK],
            "extractor": {"provider": "p", "model": "m", "version": "1"}}


def _routes(fake):
    base = f"/memory/clients/{CID}"
    fake.routes.update({
        ("GET", f"{base}/facts"): (200, {"client_id": CID, "dropped_at_read": 0,
                                         "facts": [_fact()]}),
        ("GET", f"{base}/timeline"): (200, {"client_id": CID, "dropped_at_read": 0, "items": [
            {**_fact(), "time": "2026-12-01", "time_basis": "stated_at"}]}),
        ("GET", f"{base}/open-items"): (200, {"client_id": CID, "dropped_at_read": 0,
                                              "items": [_fact()]}),
        ("GET", f"{base}/graph"): (200, {
            "client_id": CID, "sessions_extracted": 1, "dropped_by_quote_check": 0,
            "dropped_by_reason": {}, "dropped_at_read": 0,
            "nodes": [{"id": "fact:f1", "kind": "fact", "label": FACT_MARK, "session_id": SID,
                       "quote": QUOTE_MARK, "quote_start": 0, "quote_end": 3},
                      {"id": "entity:e1", "kind": "entity", "label": ENTITY_MARK,
                       "session_id": SID, "quote": ENTITY_MARK, "quote_start": 0,
                       "quote_end": 3, "aliases": [ENTITY_MARK]}],
            "edges": [{"source": "fact:f1", "target": "fact:f0", "kind": "supersedes",
                       "reason": REASON_MARK}]}),
        ("POST", f"{base}/recall-c"): (200, {
            "client_id": CID, "query": QUERY_MARK, "k": 5, "max_fact_passages": 3,
            "added_via_facts": 0, "dropped_at_read": 0, "fact_hits": [], "results": [
                {"chunk_id": "c1", "session_id": SID, "chunk_index": 0, "start_char": 0,
                 "end_char": 3, "speaker": None, "text": QUOTE_MARK, "occurred_at":
                 "2026-12-01T09:00:00", "source": None, "source_type": "client_conversation",
                 "via": "fact", "fact_ids": ["f1"], "score": None, "vector_rank": None,
                 "vector_score": None, "bm25_rank": None, "bm25_score": None}]}),
    })


def _req(h, method, path, body=None, headers=None):
    hdrs = {"authorization": AUTH} if headers is None else headers
    if method == "GET":
        return h.client.get(path, headers=hdrs)
    return h.client.post(path, content=json.dumps(body), headers={
        **hdrs, "content-type": "application/json"})


# ── surface: exactly these routes, nothing public, no extract ──────────────────────

def _route_table():
    settings = load_settings({"MEINRAG_BACKEND_URL": "http://backend.test:8000"})
    routes = build_ui_routes(Backend(settings), audit=None)  # handlers are never called
    return {(r.path, m) for r in routes for m in r.methods}


def test_route_table_is_exactly_the_read_only_set():
    expected_api = {
        ("/ui/api/clients", "GET"), ("/ui/api/clients/{client_id}/sessions", "GET"),
        ("/ui/api/clients/{client_id}/sessions/{session_id}", "GET"),
        ("/ui/api/clients/{client_id}/recall", "POST"),
        ("/ui/api/clients/{client_id}/facts", "GET"),
        ("/ui/api/clients/{client_id}/timeline", "GET"),
        ("/ui/api/clients/{client_id}/open-items", "GET"),
        ("/ui/api/clients/{client_id}/graph", "GET"),
        ("/ui/api/clients/{client_id}/recall-c", "POST")}
    table = _route_table()
    api = {(p, m) for p, m in table if p.startswith("/ui/api") and m != "HEAD"}
    assert api == expected_api
    assert not any("extract" in p for p, _ in table)
    static = {p for p, _ in table if not p.startswith("/ui/api")}
    assert static == set(PUBLIC_PATHS)


def test_public_paths_unchanged_and_new_routes_not_public():
    assert PUBLIC_PATHS == frozenset({"/ui", "/ui/", "/ui/app.js", "/ui/app.css"})
    for method, path, _ in NEW_API:
        for m in (method, "GET", "HEAD"):
            assert not is_public({"method": m, "path": path}), (m, path)


@pytest.mark.parametrize("method", ["POST", "GET", "PUT", "PATCH", "DELETE"])
def test_extract_not_reachable(h, fake, method):
    fake.routes[("POST", f"/memory/clients/{CID}/extract")] = (200, {"kept": 1})
    r = h.client.request(method, f"/ui/api/clients/{CID}/extract",
                         headers={"authorization": AUTH, "content-type": "application/json"},
                         content=b"{}")
    assert r.status_code in (404, 405)
    assert fake.calls == []


@pytest.mark.parametrize("method,path", [
    ("POST", f"/ui/api/clients/{CID}/facts"), ("DELETE", f"/ui/api/clients/{CID}/facts"),
    ("PUT", f"/ui/api/clients/{CID}/graph"), ("POST", f"/ui/api/clients/{CID}/timeline"),
    ("POST", f"/ui/api/clients/{CID}/open-items"), ("GET", f"/ui/api/clients/{CID}/recall-c"),
    ("DELETE", f"/ui/api/clients/{CID}/recall-c")])
def test_new_routes_have_no_write_methods(h, fake, method, path):
    _routes(fake)
    r = h.client.request(method, path, headers={"authorization": AUTH})
    assert r.status_code in (404, 405) and fake.calls == []


def test_page_code_never_mentions_extract():
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", APP_JS, flags=re.S)
    assert "extract" not in code.lower()
    assert "extract" not in INDEX.lower()


# ── auth ────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method,path,body", NEW_API)
@pytest.mark.parametrize("headers", [{}, {"authorization": f"Basic {TOKEN}"},
                                     {"authorization": "Bearer "}])
def test_no_bearer_is_401_by_middleware_no_backend_call(h, fake, method, path, body, headers):
    _routes(fake)
    r = _req(h, method, path, body, headers=headers)
    assert r.status_code == 401
    assert r.headers.get("www-authenticate") == "Bearer"
    assert fake.calls == []
    assert [(a["tool"], a["status"]) for a in h.audit_lines()] == [("-", "sidecar_401")]


@pytest.mark.parametrize("method,path,body", NEW_API)
def test_token_forwarded_unchanged(h, fake, method, path, body):
    _routes(fake)
    raw = b"bEaReR  " + TOKEN.encode() + "é".encode("utf-8")
    r = _req(h, method, path, body, headers={"authorization": raw})
    assert r.status_code == 200, r.text
    assert len(fake.calls) == 1
    c = fake.calls[0]
    assert [v for k, v in c.headers.raw if k.lower() == b"authorization"] == [raw]
    assert c.url.path == path.replace("/ui/api/", "/memory/")
    assert c.method == method


def test_handler_guard_without_middleware_refuses(tmp_path, fake):
    import httpx
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    settings = load_settings({"MEINRAG_BACKEND_URL": "http://backend.test:8000",
                              "MEINRAG_AUDIT_LOG": str(tmp_path / "a.log")})
    audit = AuditLog(str(tmp_path / "a.log"))
    app = Starlette(routes=build_ui_routes(
        Backend(settings, transport=httpx.MockTransport(fake.handler)), audit))
    _routes(fake)
    with TestClient(app) as c:
        for method, path, body in NEW_API:
            r = (c.get(path, headers={"authorization": AUTH}) if method == "GET" else
                 c.post(path, json=body, headers={"authorization": AUTH}))
            assert r.status_code == 401, path
    assert fake.calls == []
    audit.close()


# ── ids ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("leaf", [leaf for leaf, _ in GETS] + ["recall-c"])
@pytest.mark.parametrize("bad", BAD_IDS)
def test_invalid_id_refused_before_backend_call(h, fake, leaf, bad):
    _routes(fake)
    path = f"/ui/api/clients/{bad}/{leaf}"
    r = (h.client.get(path, headers={"authorization": AUTH}) if leaf != "recall-c" else
         h.client.post(path, json={"query": "q", "k": 5}, headers={"authorization": AUTH}))
    assert r.status_code in (400, 404, 405)
    assert fake.calls == []
    assert h.audit_lines() == []


@pytest.mark.parametrize("method,path,body", NEW_API)
def test_foreign_client_is_backend_404_with_fixed_message(h, fake, method, path, body):
    """The sidecar holds no grant list (the token is the boundary, enforced by the
    backend). A well-formed id of a client outside the token's grant reaches exactly one
    backend path for that id, and its 404 comes back as the fixed message only."""
    other = "f" * 32
    p = path.replace(CID, other)
    fake.routes[(method, p.replace("/ui/api/", "/memory/"))] = (404, {"detail": FACT_MARK})
    r = _req(h, method, p, body)
    assert r.status_code == 404
    assert set(r.json()) == {"error"} and FACT_MARK not in r.text
    assert [(c.method, c.url.path) for c in fake.calls] == [(method, p.replace("/ui/api/", "/memory/"))]


# ── data, errors ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("leaf,_tool", GETS)
def test_get_returns_backend_json(h, fake, leaf, _tool):
    _routes(fake)
    r = h.client.get(f"/ui/api/clients/{CID}/{leaf}", headers={"authorization": AUTH})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert r.json() == fake.routes[("GET", f"/memory/clients/{CID}/{leaf}")][1]
    assert fake.calls[0].url.query == b""                 # nothing forwarded but the path


def test_get_does_not_forward_query_params(h, fake):
    _routes(fake)
    h.client.get(f"/ui/api/clients/{CID}/facts?status=open&x=1", headers={"authorization": AUTH})
    assert [c.url.query for c in fake.calls] == [b""]


@pytest.mark.parametrize("body,sent", [({"query": QUERY_MARK, "k": 5}, {"query": QUERY_MARK, "k": 5}),
                                       ({"query": QUERY_MARK, "k": 30}, {"query": QUERY_MARK, "k": 30}),
                                       ({"query": QUERY_MARK}, {"query": QUERY_MARK})])
def test_recall_c_posts_query_and_optional_k(h, fake, body, sent):
    _routes(fake)
    r = _req(h, "POST", f"/ui/api/clients/{CID}/recall-c", body)
    assert r.status_code == 200
    assert r.json()["results"][0]["via"] == "fact"
    assert fake.bodies() == [sent]


@pytest.mark.parametrize("body", [{"query": "", "k": 5}, {"query": "  "}, {"query": "q", "k": 0},
                                  {"query": "q", "k": 51}, {"query": "q", "k": "5"},
                                  {"query": "q", "k": True}, {"k": 5}, ["q"], "q", 5])
def test_recall_c_bad_input_rejected_without_backend_call(h, fake, body):
    _routes(fake)
    r = _req(h, "POST", f"/ui/api/clients/{CID}/recall-c", body)
    assert r.status_code in (400, 422) and fake.calls == []


def test_recall_c_rejects_non_json_and_oversize(h, fake):
    _routes(fake)
    hdr = {"authorization": AUTH}
    assert h.client.post(f"/ui/api/clients/{CID}/recall-c", content=b"{nope",
                         headers=hdr).status_code == 400
    big = json.dumps({"query": "x" * 20000, "k": 5})
    assert h.client.post(f"/ui/api/clients/{CID}/recall-c", content=big,
                         headers=hdr).status_code == 413
    assert fake.calls == []


@pytest.mark.parametrize("method,path,body", NEW_API)
@pytest.mark.parametrize("status,expect", [(404, 404), (409, 409), (422, 422), (500, 502),
                                           (503, 502)])
def test_backend_errors_mapped_to_fixed_messages(h, fake, method, path, body, status, expect):
    fake.routes[(method, path.replace("/ui/api/", "/memory/"))] = (status, {"detail": FACT_MARK})
    r = _req(h, method, path, body)
    assert r.status_code == expect
    assert set(r.json()) == {"error"} and FACT_MARK not in r.text


# ── audit ───────────────────────────────────────────────────────────────────────

def test_one_audit_line_per_call_same_format(h, fake):
    _routes(fake)
    for method, path, body in NEW_API:
        _req(h, method, path, {"query": QUERY_MARK, "k": 5} if body else None)
    h.call("memory_list_clients")
    lines = h.audit_lines()
    assert [a["tool"] for a in lines] == [t for _, t in GETS] + ["ui_recall_c",
                                                                  "memory_list_clients"]
    assert len({tuple(a) for a in lines}) == 1
    ui = lines[:5]
    assert all(a["client_id"] == CID and a["status"] == 200 for a in ui)
    assert [a["chars_in"] for a in ui] == [0, 0, 0, 0, len(QUERY_MARK)]
    assert all(a["chars_out"] > 0 for a in ui)
    assert len({a["token_fp"] for a in lines}) == 1 and lines[0]["token_fp"] != "-"


def _exercise(h, fake):
    _routes(fake)
    for method, path, body in NEW_API:
        _req(h, method, path, {"query": QUERY_MARK, "k": 5} if body else None)
    _req(h, "POST", f"/ui/api/clients/{CID}/recall-c", {"query": QUERY_MARK})
    _req(h, "GET", f"/ui/api/clients/{CID}/graph", headers={"authorization": f"Basic {TOKEN}"})
    fake.routes[("GET", f"/memory/clients/{CID}/facts")] = (500, {"detail": FACT_MARK + TOKEN})
    _req(h, "GET", f"/ui/api/clients/{CID}/facts")
    fake.routes[("POST", f"/memory/clients/{CID}/recall-c")] = (404, {"detail": QUOTE_MARK})
    _req(h, "POST", f"/ui/api/clients/{CID}/recall-c", {"query": QUERY_MARK, "k": 5})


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


def test_no_content_in_audit_logs_or_console(h, fake, all_logs, capfd):
    _exercise(h, fake)
    out, err = capfd.readouterr()
    audit = h.audit_path.read_text(encoding="utf-8")
    assert len(h.audit_lines()) == 9          # 5 ok + recall-c without k + 401 + 500 + 404
    assert all_logs, "log capture saw nothing -- instrument is blind"
    blob = audit + "\n".join(all_logs) + out + err
    for m in MARKS:
        assert m not in blob, m


def test_no_content_positive_control(h, fake, all_logs, capfd):
    import logging
    _exercise(h, fake)
    h.audit.write(tool=FACT_MARK + QUOTE_MARK, client_id=ENTITY_MARK, status=REASON_MARK,
                  chars_in=0, chars_out=0, duration_ms=0.0, token_fp=TOKEN)
    logging.getLogger("httpx").info("ctl %s", QUERY_MARK)
    out, err = capfd.readouterr()
    blob = h.audit_path.read_text(encoding="utf-8") + "\n".join(all_logs) + out + err
    for m in MARKS:
        assert m in blob, m


# ── page ────────────────────────────────────────────────────────────────────────

def _code_only(js: str) -> str:
    return re.sub(r"/\*.*?\*/|//[^\n]*", "", js, flags=re.S)


def test_page_has_p2_tabs_and_mode_switch():
    for tab, zh in (("facts", "事实"), ("ftimeline", "时间线"), ("open", "待办"),
                    ("graph", "关系图"), ("sessions", "会谈")):
        assert re.search(rf'id="tabbtn-{tab}"[^>]*>{zh}<', INDEX), tab
        assert f'id="tab-{tab}"' in INDEX
    assert re.findall(r'<select id="mode"[^>]*>(.*?)</select>', INDEX, re.S)
    assert re.findall(r'<option value="(recall[^"]*)"', INDEX) == ["recall", "recall-c"]
    assert '<svg id="graph-svg"' in INDEX and "xmlns" not in INDEX
    assert "尚未抽取事实" in APP_JS


def test_page_calls_only_read_routes():
    code = _code_only(APP_JS)
    paths = re.findall(r"call\('([^']+)'", code)
    assert all(p.startswith("/ui/api/") for p in paths)
    leaves = set(re.findall(r"\+ '/([a-z-]+)'", code))
    assert leaves == {"sessions", "recall", "recall-c", "facts", "timeline",
                      "open-items", "graph"}, leaves


def test_svg_built_without_html_or_external_namespace():
    code = _code_only(APP_JS)
    assert "createElementNS(ns," in code and "svg.namespaceURI" in code
    assert not re.search(r"https?:|xmlns|setAttribute\(\s*'on|setAttribute\(\s*'(?:href|style)|xlink", code)
    assert not re.search(r"\.style\b", code)


def test_version_is_0_3_0():
    assert meinrag_memory_mcp.__version__ == "0.3.0"
    assert tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"] == "0.3.0"


NODE = shutil.which("node")


def _dom_check(js_path: Path):
    return subprocess.run([NODE, str(DOM_CHECK), str(js_path)], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=60)


@pytest.mark.skipif(NODE is None and not os.environ.get("CI"), reason="node not installed")
def test_p2_views_escape_xss_layout_and_highlight_in_a_dom(tmp_path):
    js = tmp_path / "app.js"
    js.write_text(APP_JS, encoding="utf-8")
    p = _dom_check(js)
    assert p.returncode == 0, p.stdout + p.stderr
    out = json.loads(p.stdout)
    assert out["fails"] == []
    assert set(out["layouts"]) == {"0+0", "1+0", "0+1", "100+0", "0+100", "70+30", "60+30"}


@pytest.mark.parametrize("old,new", [
    ("b.appendChild(el(doc, 'span', 'fact-text', f.text));",
     "var ft = el(doc, 'span', 'fact-text'); ft.innerHTML = f.text; b.appendChild(ft);"),
    ("t.textContent = clip(n.label, G.LABEL_CHARS);", "t.innerHTML = clip(n.label, G.LABEL_CHARS);"),
])
@pytest.mark.skipif(NODE is None and not os.environ.get("CI"), reason="node not installed")
def test_p2_dom_check_positive_control(tmp_path, old, new):
    assert APP_JS.count(old) == 1
    js = tmp_path / "app.js"
    js.write_text(APP_JS.replace(old, new), encoding="utf-8")
    p = _dom_check(js)
    assert p.returncode != 0 and "forbidden" in (p.stdout + p.stderr)
