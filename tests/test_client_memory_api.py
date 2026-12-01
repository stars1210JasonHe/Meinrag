"""/memory API: owner check, offsets, recall sanity, delete, feature gate, scope seam.

The owner-check tests below are NOT isolation evidence. X-User-Id is caller-supplied
and falls back to "admin" when absent, and production callers all arrive as one
user, so in a real deployment the owner check may never fire. The isolation
boundary is the token layer (design §4); these tests only show the check is wired.
"""
from __future__ import annotations

import asyncio
import itertools
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db.models import MemoryChunkModel, MemoryClientModel, MemorySessionModel
from tests._client_memory_fakes import char_buckets, h, make_app

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def api(tmp_path):
    app, ctx = make_app(tmp_path)
    with TestClient(app, raise_server_exceptions=True) as c:
        yield c, ctx, app
    app.dependency_overrides.clear()


def _create(c, user, name):
    r = c.post("/memory/clients", json={"display_name": name}, headers=h(user))
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def _ingest(c, user, cid, text, source_type="client_conversation", **kw):
    r = c.post(f"/memory/clients/{cid}/sessions",
               json={"text": text, "source_type": source_type, **kw}, headers=h(user))
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


def _recall(c, user, cid, q, k=5):
    return c.post(f"/memory/clients/{cid}/recall", json={"query": q, "k": k}, headers=h(user))


def _db(ctx, coro_fn):
    async def run():
        async with ctx["session_factory"]() as db:
            return await coro_fn(db)
    return asyncio.run(run())


# ─── owner check ─────────────────────────────────────────────────────────────
class TestOwnerCheck:
    def test_owner_check_every_ordered_pair(self, api):
        c, ctx, _ = api
        owners = {"alice": [], "bob": []}
        marker, session = {}, {}
        for user, n in itertools.product(owners, range(2)):
            m = f"MK{user.upper()}{n}Q"
            cid = _create(c, user, f"客户{m}")
            sid = _ingest(c, user, cid, f"客户：{m} 我们谈谈房子。\n律师：好的，{user}{n}。\n", source=m)
            owners[user].append(cid)
            marker[cid], session[cid] = m, sid
        owner_of = {cid: u for u, cids in owners.items() for cid in cids}
        users = ["alice", "bob", None]          # None = no header -> falls back to "admin"

        nonexistent = "f" * 32
        ref = c.get(f"/memory/clients/{nonexistent}", headers=h("alice"))
        assert ref.status_code == 404

        seen: dict[tuple, str] = {}
        for user, cid in itertools.product(users, owner_of):
            q = marker[cid]
            calls = {
                "get": c.get(f"/memory/clients/{cid}", headers=h(user)),
                "sessions": c.get(f"/memory/clients/{cid}/sessions", headers=h(user)),
                "session": c.get(f"/memory/clients/{cid}/sessions/{session[cid]}", headers=h(user)),
                "recall": _recall(c, user, cid, q),
                "full_text": c.get(f"/memory/clients/{cid}/full_text", headers=h(user)),
                "list": c.get("/memory/clients", headers=h(user)),
            }
            seen[(user, cid)] = " ".join(r.text for r in calls.values())
            if owner_of[cid] == user:
                # POSITIVE CONTROL: the owner finds the marker through recall.
                assert calls["recall"].status_code == 200
                assert any(marker[cid] in r["text"] for r in calls["recall"].json()["results"])
                assert marker[cid] in calls["session"].json()["text"]
                assert marker[cid] in calls["full_text"].json()["text"]
            else:
                for name in ("get", "sessions", "session", "recall", "full_text"):
                    assert calls[name].status_code == 404, (user, cid, name)
                    assert calls[name].json() == ref.json(), "404 body differs: existence oracle"
                w = c.post(f"/memory/clients/{cid}/sessions", json={"source_type": "client_conversation", "text": "x：注入\ny：注入"},
                           headers=h(user))
                assert w.status_code == 404
                assert c.delete(f"/memory/clients/{cid}", headers=h(user)).status_code == 404

        # A marker appears only in its owner's responses about its own client.
        for (user, cid), text in seen.items():
            for other, m in marker.items():
                if other == cid and owner_of[cid] == user:
                    assert m in text
                elif not (owner_of[other] == user and other != cid):
                    assert m not in text, (user, cid, m)
                else:
                    # Same owner, other client: only the client LIST may name it
                    # (display_name); recall and session reads must not.
                    stripped = text.replace(c.get("/memory/clients", headers=h(user)).text, "")
                    assert m not in stripped, (user, cid, m)
        # Nothing was written by the refused POSTs.
        assert _db(ctx, lambda db: _count_texts(db, "注入")) == 0

    def test_owner_check_ignores_user_isolation_none(self, api):
        c, ctx, _ = api
        assert ctx["settings"].user_isolation == "none"     # the most permissive setting
        cid = _create(c, "alice", "客户")
        assert c.get(f"/memory/clients/{cid}", headers=h("bob")).status_code == 404
        assert c.get(f"/memory/clients/{cid}", headers=h("alice")).status_code == 200


async def _count_texts(db, needle):
    return (await db.execute(select(func.count()).select_from(MemorySessionModel)
                             .where(MemorySessionModel.text.contains(needle)))).scalar_one()


# ─── scope seam ──────────────────────────────────────────────────────────────
def test_routes_take_the_client_from_resolve_client_scope(api):
    """A token layer will pin the client by replacing resolve_client_scope. Prove every
    per-client route reads the client from it, not from the path."""
    from app.dependencies import ClientScope, resolve_client_scope
    c, ctx, app = api
    pinned = _create(c, "alice", "pinned")
    _ingest(c, "alice", pinned, "客户：PINNEDMK 这是被绑定的客户。\n律师：好。\n")
    other = _create(c, "bob", "other")
    _ingest(c, "bob", other, "客户：OTHERMK 别的客户。\n律师：好。\n")

    app.dependency_overrides[resolve_client_scope] = lambda: ClientScope(pinned, "alice")
    try:
        r = _recall(c, "bob", other, "OTHERMK PINNEDMK")
        assert r.status_code == 200
        texts = " ".join(x["text"] for x in r.json()["results"])
        assert "PINNEDMK" in texts and "OTHERMK" not in texts
        assert c.get(f"/memory/clients/{other}", headers=h("bob")).json()["client_id"] == pinned
        sessions = c.get(f"/memory/clients/{other}/sessions", headers=h("bob")).json()
        assert len(sessions) == 1
        assert "PINNEDMK" in c.get(f"/memory/clients/{other}/sessions/{sessions[0]['session_id']}",
                                   headers=h("bob")).json()["text"]
    finally:
        app.dependency_overrides.pop(resolve_client_scope)


# ─── offsets + recall sanity ─────────────────────────────────────────────────
SESSION_X = ("2026-11-03 会谈\n"
             "律师：王女士，今天谈静安区那套房子的方案B。\n"
             "王女士：方案B我不同意，租金涨得太多了，而且" + "物业费也不清楚。" * 30 + "\n"
             "律师：那我们下周再看方案A。\n")
SESSION_Y = "Plain notes without speaker turns. The client asked about probate deadlines. " * 12


def test_every_chunk_is_an_exact_slice_of_its_session(api):
    c, ctx, _ = api
    cid = _create(c, "alice", "客户")
    sx = _ingest(c, "alice", cid, SESSION_X, source="meeting-1")
    sy = _ingest(c, "alice", cid, SESSION_Y, source="notes", source_type="manual_note")
    originals = {sx: SESSION_X, sy: SESSION_Y}
    for sid, text in originals.items():
        detail = c.get(f"/memory/clients/{cid}/sessions/{sid}", headers=h("alice")).json()
        assert detail["text"] == text                       # verbatim, untrimmed
        assert detail["char_count"] == len(text)

    rows = _db(ctx, lambda db: _all_chunks(db, cid))
    assert len(rows) > 6
    for r in rows:
        assert r.text == originals[r.session_id][r.start_char:r.end_char]
    assert {r.speaker for r in rows if r.session_id == sx} >= {"律师", "王女士"}
    assert {r.speaker for r in rows if r.session_id == sy} == {None}

    res = _recall(c, "alice", cid, "方案B 租金 probate", k=50).json()["results"]
    assert res
    for r in res:
        assert r["text"] == originals[r["session_id"]][r["start_char"]:r["end_char"]]
        assert r["occurred_at"] and r["source"] in ("meeting-1", "notes")
        assert r["source_type"] == {sx: "client_conversation", sy: "manual_note"}[r["session_id"]]


async def _all_chunks(db, cid):
    return (await db.execute(select(MemoryChunkModel).where(MemoryChunkModel.client_id == cid))).scalars().all()


def test_recall_ranks_the_matching_session_first_and_control_matches_nothing(api):
    c, ctx, _ = api
    cid = _create(c, "alice", "客户")
    sx = _ingest(c, "alice", cid, SESSION_X)
    sy = _ingest(c, "alice", cid, SESSION_Y)
    for q, want in (("静安区方案B租金", sx), ("probate deadlines", sy)):
        res = _recall(c, "alice", cid, q).json()["results"]
        assert res and res[0]["session_id"] == want, (q, res[:1])

    # CONTROL: characters whose hash buckets appear nowhere in the corpus.
    corpus = char_buckets(SESSION_X + SESSION_Y)
    q = "".join(ch for ch in "ЖЮЯЩЭФЦШ" if not (char_buckets(ch) & corpus))[:3]
    assert len(q) == 3 and not (char_buckets(q) & corpus)    # precondition holds
    r = _recall(c, "alice", cid, q)
    assert r.status_code == 200 and r.json()["results"] == []


def test_recall_on_client_without_sessions_is_empty(api):
    c, _, _ = api
    cid = _create(c, "alice", "空客户")
    r = _recall(c, "alice", cid, "anything")
    assert r.status_code == 200 and r.json()["results"] == []


def test_session_size_limit_and_empty_text(api):
    c, ctx, _ = api
    cid = _create(c, "alice", "客户")
    limit = ctx["settings"].client_memory_max_session_chars
    r = c.post(f"/memory/clients/{cid}/sessions", json={"source_type": "client_conversation", "text": "字" * (limit + 1)}, headers=h("alice"))
    assert r.status_code == 422 and "CLIENT_MEMORY_MAX_SESSION_CHARS" in r.text
    r = c.post(f"/memory/clients/{cid}/sessions", json={"source_type": "client_conversation", "text": "  \n "}, headers=h("alice"))
    assert r.status_code == 422


def test_embedding_model_change_answers_409_with_reason(api):
    c, ctx, _ = api
    cid = _create(c, "alice", "客户")
    _ingest(c, "alice", cid, "客户：内容。\n律师：好。\n")
    ctx["embeddings"].model = "another-model"
    try:
        r = _recall(c, "alice", cid, "内容")
        assert r.status_code == 409 and "another-model" in r.text and "rebuilt" in r.text
    finally:
        ctx["embeddings"].model = "fake-hash-v1"
    assert _recall(c, "alice", cid, "内容").status_code == 200      # control


# ─── delete via API ──────────────────────────────────────────────────────────
def test_delete_via_api(api):
    c, ctx, _ = api
    a = _create(c, "alice", "王女士")
    b = _create(c, "alice", "李先生")
    sa = _ingest(c, "alice", a, "王女士：DELMARKA 方案B不行。\n律师：好。\n")
    _ingest(c, "alice", b, "李先生：DELMARKB 静安区。\n律师：好。\n")
    assert _recall(c, "alice", a, "DELMARKA").json()["results"]      # loads A into the cache
    idx = ctx["memory_index"]

    async def counts(db):
        out = {}
        for m in (MemorySessionModel, MemoryChunkModel):
            out[m.__tablename__] = (await db.execute(
                select(func.count()).select_from(m).where(m.client_id == a))).scalar_one()
        row = (await db.execute(select(MemoryClientModel).where(MemoryClientModel.client_id == a))).scalar_one()
        out["status"], out["name"] = row.status, row.display_name
        return out

    before = _db(ctx, counts)
    assert before["memory_sessions"] == 1 and before["memory_chunks"] >= 2      # CONTROL
    assert (ctx["mem_dir"] / a).is_dir() and a in idx.cached_client_ids()

    r = c.delete(f"/memory/clients/{a}", headers=h("alice"))
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] is True and not any(r.json()["remaining"].values())

    after = _db(ctx, counts)
    assert after == {"memory_sessions": 0, "memory_chunks": 0, "status": "deleted", "name": ""}
    assert not (ctx["mem_dir"] / a).exists() and a not in idx.cached_client_ids()
    for resp in (c.get(f"/memory/clients/{a}", headers=h("alice")),
                 c.get(f"/memory/clients/{a}/sessions/{sa}", headers=h("alice")),
                 _recall(c, "alice", a, "DELMARKA"),
                 c.post(f"/memory/clients/{a}/sessions", json={"source_type": "client_conversation", "text": "复活"}, headers=h("alice")),
                 c.delete(f"/memory/clients/{a}", headers=h("alice"))):
        assert resp.status_code == 404
    assert a not in c.get("/memory/clients", headers=h("alice")).text
    assert any("DELMARKB" in x["text"] for x in _recall(c, "alice", b, "DELMARKB").json()["results"])


def test_deleting_client_answers_409_and_delete_resumes(api):
    c, ctx, _ = api
    a = _create(c, "alice", "客户")
    _ingest(c, "alice", a, "客户：内容。\n律师：好。\n")

    async def mark(db):
        row = (await db.execute(select(MemoryClientModel).where(MemoryClientModel.client_id == a))).scalar_one()
        row.status = "deleting"
        await db.commit()
    _db(ctx, mark)                                          # an interrupted delete
    assert c.get(f"/memory/clients/{a}", headers=h("alice")).json()["status"] == "deleting"
    assert _recall(c, "alice", a, "内容").status_code == 409
    assert c.get(f"/memory/clients/{a}/sessions", headers=h("alice")).status_code == 409
    assert c.post(f"/memory/clients/{a}/sessions", json={"source_type": "client_conversation", "text": "客户：新\n律师：好"},
                  headers=h("alice")).status_code == 409
    assert _recall(c, "bob", a, "内容").status_code == 404    # non-owner still sees nothing
    r = c.delete(f"/memory/clients/{a}", headers=h("alice"))
    assert r.status_code == 200 and not any(r.json()["remaining"].values())


# ─── feature gate ────────────────────────────────────────────────────────────
def _every_route(c, user="alice", cid="0" * 32):
    return {
        "create": c.post("/memory/clients", json={"display_name": "x"}, headers=h(user)),
        "list": c.get("/memory/clients", headers=h(user)),
        "get": c.get(f"/memory/clients/{cid}", headers=h(user)),
        "add_session": c.post(f"/memory/clients/{cid}/sessions", json={"source_type": "client_conversation", "text": "a：b\nc：d"}, headers=h(user)),
        "sessions": c.get(f"/memory/clients/{cid}/sessions", headers=h(user)),
        "session": c.get(f"/memory/clients/{cid}/sessions/{'1' * 32}", headers=h(user)),
        "recall": c.post(f"/memory/clients/{cid}/recall", json={"query": "q"}, headers=h(user)),
        "full_text": c.get(f"/memory/clients/{cid}/full_text", headers=h(user)),
        "delete": c.delete(f"/memory/clients/{cid}", headers=h(user)),
    }


def test_disabled_every_route_404_and_nothing_written(tmp_path):
    app, ctx = make_app(tmp_path, client_memory_enabled=False)
    with TestClient(app) as c:
        for name, r in _every_route(c).items():
            assert r.status_code == 404, name
            assert r.json() == {"detail": "Not Found"}, name
        assert _db(ctx, lambda db: _count_rows(db)) == 0
        assert not (ctx["mem_dir"]).exists()
    app.dependency_overrides.clear()


async def _count_rows(db):
    return (await db.execute(select(func.count()).select_from(MemoryClientModel))).scalar_one()


def test_control_enabled_same_requests_are_served(api):
    c, _, _ = api
    statuses = {k: r.status_code for k, r in _every_route(c).items()}
    assert statuses["create"] == 201 and statuses["list"] == 200
    # the remaining calls hit an unknown client: owner-check 404 with ITS body, not the gate's
    assert c.get(f"/memory/clients/{'0' * 32}", headers=h("alice")).json() == {"detail": "Client not found"}


def test_real_lifespan_builds_memory_index_only_when_enabled(monkeypatch, tmp_path):
    from app.main import create_app
    for enabled in (True, False):
        base = tmp_path / str(enabled)
        monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
        monkeypatch.setenv("UPLOAD_DIR", str(base / "uploads"))
        monkeypatch.setenv("VECTORSTORE_DIR", str(base / "vs"))
        monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-not-used")
        monkeypatch.setenv("CLIENT_MEMORY_ENABLED", "true" if enabled else "false")
        app = create_app()
        with TestClient(app):
            idx = app.state.memory_index
            if enabled:
                assert idx is not None and idx.root == base / "vectorstore_memory"
                assert idx.root.is_dir()
                assert app.state.vector_store is not idx and app.state.summary_store is not idx
            else:
                assert idx is None and not (base / "vectorstore_memory").exists()


def test_config_refuses_memory_dir_overlapping_main_index(tmp_path):
    from app.config import Settings
    vs = tmp_path / "vs"
    for bad in (vs, vs / "inner", tmp_path / "vectorstore_summary", tmp_path):
        with pytest.raises(ValueError, match="overlaps"):
            Settings(_env_file=None, vectorstore_dir=vs, client_memory_vectorstore_dir=bad)
    ok = Settings(_env_file=None, vectorstore_dir=vs)
    assert ok.client_memory_vectorstore_dir == tmp_path / "vectorstore_memory"


# ─── exposure: nginx ─────────────────────────────────────────────────────────
def test_frontend_nginx_does_not_proxy_memory_routes():
    conf = (REPO / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    patterns = re.findall(r"location\s+~\*?\s+(\S+)\s*\{", conf)
    assert patterns, "no regex locations parsed -- the check below would be vacuous"
    # CONTROL: the parsed patterns do match an existing proxied route.
    assert any(re.search(p, "/query") for p in patterns)
    for path in ("/memory", "/memory/clients", "/memory/clients/abc/recall"):
        assert not any(re.search(p, path) for p in patterns), path
    assert "memory" not in conf
