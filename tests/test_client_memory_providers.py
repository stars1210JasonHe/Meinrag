"""Client memory: own embedding provider, rerank setting, source_type, full_text,
and no outbound call besides the embedding call."""
from __future__ import annotations

import socket
import sys
import types
import typing
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.db.models import MEMORY_SOURCE_TYPES
from tests._client_memory_fakes import HashEmbeddings, h, make_app


def _client(c, user="alice"):
    r = c.post("/memory/clients", json={"display_name": "客户"}, headers=h(user))
    assert r.status_code == 201
    return r.json()["client_id"]


def _post_session(c, cid, text, user="alice", **kw):
    body = {"text": text, "source_type": "client_conversation", **kw}
    return c.post(f"/memory/clients/{cid}/sessions", json=body, headers=h(user))


@pytest.fixture
def api(tmp_path):
    app, ctx = make_app(tmp_path)
    with TestClient(app) as c:
        yield c, ctx, app
    app.dependency_overrides.clear()


# ─── embedding provider ──────────────────────────────────────────────────────
class _StubST:
    """Stands in for sentence_transformers.SentenceTransformer (not installed here)."""
    created: list = []

    def __init__(self, name, local_files_only=False):
        self.name, self.local_files_only = name, local_files_only
        _StubST.created.append(self)
        self.encoded = 0

    def encode(self, texts, normalize_embeddings=False):
        self.encoded += len(texts)
        return np.asarray(HashEmbeddings().embed_documents(list(texts)), dtype="float32")


@pytest.fixture
def stub_st(monkeypatch):
    mod = types.ModuleType("sentence_transformers")
    mod.SentenceTransformer = _StubST
    _StubST.created = []
    monkeypatch.setitem(sys.modules, "sentence_transformers", mod)
    return _StubST


def _count_calls(monkeypatch, emb):
    n = {"docs": 0, "query": 0}
    orig_d, orig_q = emb.embed_documents, emb.embed_query

    def d(texts):
        n["docs"] += 1
        return orig_d(texts)

    def q(text):
        n["query"] += 1
        return orig_q(text)
    monkeypatch.setattr(emb, "embed_documents", d)
    monkeypatch.setattr(emb, "embed_query", q)
    return n


def test_local_provider_embeds_client_words_without_the_app_embeddings(tmp_path, monkeypatch, stub_st):
    app, ctx = make_app(tmp_path, client_memory_embedding_provider="local",
                        client_memory_embedding_model="stub-st-model")
    main_calls = _count_calls(monkeypatch, ctx["embeddings"])
    with TestClient(app) as c:
        cid = _client(c)
        assert _post_session(c, cid, "王女士：LOCALMK 我不同意方案B。\n律师：好。\n").status_code == 201
        res = c.post(f"/memory/clients/{cid}/recall", json={"query": "LOCALMK"}, headers=h("alice"))
        assert res.status_code == 200 and any("LOCALMK" in x["text"] for x in res.json()["results"])

        assert main_calls == {"docs": 0, "query": 0}, "client words went through the app's embeddings"
        assert len(stub_st.created) == 1 and stub_st.created[0].name == "stub-st-model"
        assert stub_st.created[0].local_files_only is True
        assert stub_st.created[0].encoded >= 3          # chunks + query
        meta = (ctx["mem_dir"] / cid / "index" / "meta.json").read_text(encoding="utf-8")
        assert '"embedding_provider": "local"' in meta and '"embedding_model": "stub-st-model"' in meta

        # Switching provider makes the existing index refuse, with the reason.
        ctx["settings"].client_memory_embedding_provider = "openai"
        r = c.post(f"/memory/clients/{cid}/recall", json={"query": "LOCALMK"}, headers=h("alice"))
        assert r.status_code == 409 and "local" in r.text and "openai" in r.text
        # ...and an ingest under the wrong provider is refused BEFORE the embedding call.
        r = _post_session(c, cid, "客户：新内容。\n律师：好。\n")
        assert r.status_code == 409
        assert main_calls["docs"] == 0, "paid for an embedding the index would refuse"
    app.dependency_overrides.clear()


def test_control_openai_provider_does_use_the_app_embeddings(api, monkeypatch):
    c, ctx, _ = api
    main_calls = _count_calls(monkeypatch, ctx["embeddings"])
    cid = _client(c)
    assert _post_session(c, cid, "客户：内容。\n律师：好。\n").status_code == 201
    assert main_calls["docs"] == 1
    meta = (ctx["mem_dir"] / cid / "index" / "meta.json").read_text(encoding="utf-8")
    assert '"embedding_provider": "openai"' in meta


def test_local_provider_without_the_package_is_a_clear_503_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)   # import raises
    app, ctx = make_app(tmp_path, client_memory_embedding_provider="local",
                        client_memory_embedding_model="stub-st-model")
    with TestClient(app) as c:
        cid = _client(c)
        r = _post_session(c, cid, "客户：内容。\n律师：好。\n")
        assert r.status_code == 503 and "sentence-transformers" in r.text
        assert c.get(f"/memory/clients/{cid}/sessions", headers=h("alice")).json() == []
        assert not (ctx["mem_dir"] / cid).exists()
    app.dependency_overrides.clear()


def test_default_path_never_imports_sentence_transformers(api, monkeypatch):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    c, _, _ = api
    cid = _client(c)
    assert _post_session(c, cid, "客户：内容。\n律师：好。\n").status_code == 201


def test_provider_settings_are_validated():
    from app.config import Settings
    with pytest.raises(ValueError, match="CLIENT_MEMORY_EMBEDDING_MODEL"):
        Settings(_env_file=None, client_memory_embedding_provider="local")
    with pytest.raises(ValueError):
        Settings(_env_file=None, client_memory_embedding_provider="cohere")
    assert Settings(_env_file=None).client_memory_embedding_provider == "openai"


# ─── rerank ──────────────────────────────────────────────────────────────────
def test_rerank_provider_only_none_is_accepted():
    from app.config import Settings
    for bad in ("cohere", "openrouter", "flashrank", ""):
        with pytest.raises(ValueError, match="CLIENT_MEMORY_RERANK_PROVIDER"):
            Settings(_env_file=None, client_memory_rerank_provider=bad)
    s = Settings(_env_file=None, rerank_provider_override="cohere", rerank_enabled=True)
    assert s.client_memory_rerank_provider == "none"      # app-wide rerank does not leak in


def test_rerank_seam_is_identity_and_refuses_unknown_providers():
    from app.memory.service import rerank
    hits = [{"chunk_id": "a"}, {"chunk_id": "b"}]
    assert rerank("q", hits) == hits
    with pytest.raises(NotImplementedError):
        rerank("q", hits, "cohere")


# ─── source_type ─────────────────────────────────────────────────────────────
def test_source_type_schema_matches_the_db_constraint():
    from app.memory.schemas import SourceType
    assert tuple(typing.get_args(SourceType)) == MEMORY_SOURCE_TYPES


def test_source_type_is_required_validated_and_returned(api):
    c, _, _ = api
    cid = _client(c)
    r = c.post(f"/memory/clients/{cid}/sessions", json={"text": "客户：内容。\n律师：好。"},
               headers=h("alice"))
    assert r.status_code == 422                            # missing
    r = _post_session(c, cid, "客户：内容。\n律师：好。", source_type="client")
    assert r.status_code == 422                            # not in the enum
    assert c.get(f"/memory/clients/{cid}/sessions", headers=h("alice")).json() == []
    for st in MEMORY_SOURCE_TYPES:
        r = _post_session(c, cid, f"甲：{st} STMK。\n乙：好。", source_type=st)
        assert r.status_code == 201 and r.json()["source_type"] == st
    res = c.post(f"/memory/clients/{cid}/recall", json={"query": "STMK", "k": 50},
                 headers=h("alice")).json()["results"]
    assert {x["source_type"] for x in res} == set(MEMORY_SOURCE_TYPES)
    for x in res:
        if "STMK" in x["text"]:
            assert x["source_type"] in x["text"]           # each chunk carries its own session's type


async def test_service_rejects_bad_source_type_before_any_write(tmp_path):
    from app.memory import service as svc
    with pytest.raises(svc.InvalidSourceType):
        await svc.ingest_session(None, None, None, client_id="x", user_id="u", text="t",
                                 source_type="client_statement", occurred_at=None, source=None,
                                 chunk_size=100, chunk_overlap=10)


# ─── full_text ───────────────────────────────────────────────────────────────
def test_full_text_orders_by_occurred_at_with_exact_session_bounds(api):
    c, _, _ = api
    cid = _client(c)
    t0 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
    texts = {
        "third": ("律师：第三次会谈，方案A。\n王女士：可以。", t0 + timedelta(days=20), "lawyer_message"),
        "first": ("王女士：第一次会谈，我不同意方案B。\n律师：好。", t0, "client_conversation"),
        "second": ("备注：客户来电，询问期限。", t0 + timedelta(days=7), "manual_note"),
    }
    for key in ("third", "first", "second"):                # ingest out of order
        text, when, st = texts[key]
        assert _post_session(c, cid, text, occurred_at=when.isoformat(), source=key,
                             source_type=st).status_code == 201
    r = c.get(f"/memory/clients/{cid}/full_text", headers=h("alice"))
    assert r.status_code == 200
    d = r.json()
    assert d["session_count"] == 3
    assert [s["source"] for s in d["sessions"]] == ["first", "second", "third"]
    assert d["total_chars"] == len(d["text"])
    assert d["verbatim_chars"] == sum(len(v[0]) for v in texts.values())
    for s in d["sessions"]:
        assert d["text"][s["start_char"]:s["end_char"]] == texts[s["source"]][0]
        assert s["source_type"] == texts[s["source"]][2]
    assert d["text"].count("=== session ") == 3
    assert "| client_conversation |" in d["text"] and "| manual_note |" in d["text"]


def test_full_text_empty_client_and_deleting_client(api):
    c, ctx, _ = api
    cid = _client(c)
    d = c.get(f"/memory/clients/{cid}/full_text", headers=h("alice")).json()
    assert d["session_count"] == 0 and d["text"] == "" and d["total_chars"] == 0
    _post_session(c, cid, "客户：内容。\n律师：好。")
    import asyncio
    from sqlalchemy import update
    from app.db.models import MemoryClientModel

    async def mark():
        async with ctx["session_factory"]() as db:
            await db.execute(update(MemoryClientModel).where(MemoryClientModel.client_id == cid)
                             .values(status="deleting"))
            await db.commit()
    asyncio.run(mark())
    assert c.get(f"/memory/clients/{cid}/full_text", headers=h("alice")).status_code == 409
    assert c.get(f"/memory/clients/{cid}/full_text", headers=h("bob")).status_code == 404


# ─── no outbound call besides embedding ──────────────────────────────────────
_LOCAL = {"127.0.0.1", "::1", "localhost", "", None}


@pytest.fixture
def outbound_guard(monkeypatch):
    """Records and refuses every DNS lookup / connect to a non-loopback host."""
    attempts: list = []
    real_gai, real_connect, real_connect_ex = (
        socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex)

    def gai(host, *a, **k):
        if host not in _LOCAL:
            attempts.append(("dns", host))
            raise OSError(f"outbound blocked by test: {host}")
        return real_gai(host, *a, **k)

    def _host(address):
        return address[0] if isinstance(address, tuple) else address

    def connect(self, address):
        if _host(address) not in _LOCAL:
            attempts.append(("connect", _host(address)))
            raise OSError(f"outbound blocked by test: {address}")
        return real_connect(self, address)

    def connect_ex(self, address):
        if _host(address) not in _LOCAL:
            attempts.append(("connect_ex", _host(address)))
            raise OSError(f"outbound blocked by test: {address}")
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", gai)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    return attempts


def test_control_the_guard_sees_a_real_http_client(outbound_guard):
    from langchain_openai import OpenAIEmbeddings
    emb = OpenAIEmbeddings(api_key="sk-fake-not-used", max_retries=0, timeout=5)
    with pytest.raises(Exception):
        emb.embed_query("x")
    assert outbound_guard, "the guard did not see the OpenAI client's connection attempt"


def test_memory_routes_make_no_outbound_call(api, outbound_guard):
    """With fake (in-process) embeddings, every /memory route runs with zero DNS/connect
    attempts -- so in production the embedding call is the only outbound one."""
    c, _, _ = api
    cid = _client(c)
    sid = _post_session(c, cid, "王女士：内容。\n律师：好。\n").json()["session_id"]
    for r in (c.get("/memory/clients", headers=h("alice")),
              c.get(f"/memory/clients/{cid}", headers=h("alice")),
              c.get(f"/memory/clients/{cid}/sessions", headers=h("alice")),
              c.get(f"/memory/clients/{cid}/sessions/{sid}", headers=h("alice")),
              c.get(f"/memory/clients/{cid}/full_text", headers=h("alice")),
              c.post(f"/memory/clients/{cid}/recall", json={"query": "内容"}, headers=h("alice")),
              c.delete(f"/memory/clients/{cid}", headers=h("alice"))):
        assert r.status_code == 200, r.text
    assert outbound_guard == []
