"""Client memory must be unreachable from every pre-existing route.

Method: plant a unique marker in client memory (session text, source, client name),
query every old route, assert the marker is absent -- then upload the SAME marker as
a normal document and assert the same probes DO see it (positive control). An
absence check whose instrument never saw the marker proves nothing.

Everything runs as the default user (no X-User-Id -> "admin") with
user_isolation="none": the production-like case where no user filter could be what
hides the marker.

Instruments, per route:
  response body  -- the LLM echoes its whole prompt, so retrieved context shows here
  LLM prompt log -- RecordingLLM.prompts, for routes whose response hides the prompt
  main-store spy -- every text passed to the main FAISSStoreManager.add_documents
  main BM25 cache-- app.rag.chain._bm25_cache, used by /query's hybrid arm
"""
from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db.models import ChatMessageModel, ChunkEdgeModel, DocumentModel
from app.rag import chain as chain_mod
from tests._client_memory_fakes import make_app, upload_txt

MARK = "QZXMEMMARK7731"
HOOK = "HOOKWORD"
QUERY = f"{HOOK} lease deposit"
REPO = Path(__file__).resolve().parent.parent

MEM_SESSION = (f"王女士：{HOOK} 租赁押金的事，我的押金编号是{MARK}。\n"
               f"律师：好的，{HOOK} 押金我们下次核对。\n")


@pytest.fixture
def app_ctx(tmp_path, monkeypatch):
    import app.services.multi_mindmap as mm
    monkeypatch.setattr(mm, "MULTI_MINDMAPS_CACHE_DIR", tmp_path / "mindmaps_multi")
    chain_mod.invalidate_bm25_cache()        # process-global: start and end clean
    app, ctx = make_app(tmp_path)
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c, ctx
    app.dependency_overrides.clear()
    chain_mod.invalidate_bm25_cache()


def _mem_client_with_marker(c) -> str:
    r = c.post("/memory/clients", json={"display_name": f"客户{MARK}"})
    assert r.status_code == 201
    cid = r.json()["client_id"]
    r = c.post(f"/memory/clients/{cid}/sessions", json={"text": MEM_SESSION, "source": MARK,
                                                               "source_type": "client_conversation"})
    assert r.status_code == 201, r.text
    # The marker IS in client memory (otherwise every absence below is trivial).
    hits = c.post(f"/memory/clients/{cid}/recall", json={"query": MARK}).json()["results"]
    assert any(MARK in x["text"] for x in hits)
    return cid


def _probe(c, doc_a: str, doc_b: str, chat_sid: str) -> dict[str, tuple[int, str]]:
    calls = {
        "search": lambda: c.post("/search", json={"query": QUERY}),
        "query": lambda: c.post("/query", json={"question": QUERY}),
        "query_session": lambda: c.post("/query", json={"question": QUERY, "session_id": chat_sid}),
        # Scoped: the only /query shape whose BM25 arm runs (retrieval.py:1858-1860).
        "query_scoped": lambda: c.post("/query", json={"question": QUERY, "doc_ids": [doc_a, doc_b]}),
        "query_stream": lambda: c.post("/query/stream", json={"question": QUERY}),
        "ask_ai": lambda: c.post("/query/ask-ai", json={"question": QUERY}),
        "ask_ai_stream": lambda: c.post("/query/ask-ai/stream", json={"question": QUERY}),
        "chunk_context": lambda: c.post("/query/chunk-context", json={
            "question": QUERY, "doc_id": doc_a, "chunk_index": 0}),
        "graph_documents": lambda: c.get("/graph/documents"),
        "graph_nodes": lambda: c.get(f"/graph/nodes?doc_id={doc_a}"),
        "graph_nodes_multi": lambda: c.get(f"/graph/nodes-multi?doc_ids={doc_a},{doc_b}"),
        "graph_neighbors": lambda: c.get(f"/graph/neighbors?doc_id={doc_a}&chunk_index=0"),
        "graph_mindmap_multi": lambda: c.get(f"/graph/mindmap-multi?doc_ids={doc_a},{doc_b}"),
        "documents": lambda: c.get("/documents"),
        "document_chunks": lambda: c.get(f"/documents/{doc_a}/chunks"),
        "sessions": lambda: c.get("/sessions"),
        "session_messages": lambda: c.get(f"/sessions/{chat_sid}/messages"),
        "health": lambda: c.get("/health"),
        "health_deep": lambda: c.get("/health/deep"),
    }
    out = {}
    for name, fn in calls.items():
        r = fn()
        out[name] = (r.status_code, r.text)
    return out


def _bm25_cache_texts() -> str:
    r = chain_mod._bm25_cache.get("retriever")
    return " ".join(d.page_content for d in getattr(r, "docs", []) or [])


def _db_scan(ctx) -> dict:
    async def run():
        async with ctx["session_factory"]() as db:
            msgs = (await db.execute(select(ChatMessageModel.content, ChatMessageModel.sources_json))).all()
            docs = (await db.execute(select(DocumentModel.filename, DocumentModel.summary))).all()
            edges = (await db.execute(select(func.count()).select_from(ChunkEdgeModel))).scalar_one()
        return {"chat": " ".join(f"{a} {b}" for a, b in msgs),
                "docs": " ".join(f"{a} {b}" for a, b in docs), "edges": edges, "n_msgs": len(msgs)}
    return asyncio.run(run())


# Routes whose content is reachable from the planted document, so the positive
# control MUST show the marker. The others carry no document text by design and get
# their own control below (ask_ai*: echo of a marked question; health*: chunk count;
# graph_nodes_multi / graph_mindmap_multi: the LLM prompt log / node labels).
CONTENT_ROUTES = ("search", "query", "query_session", "query_scoped", "query_stream", "chunk_context",
                  "graph_documents", "graph_nodes", "graph_neighbors", "documents",
                  "document_chunks", "session_messages")


def test_old_routes_never_see_client_memory_and_the_probes_can_see_a_document(app_ctx):
    c, ctx = app_ctx
    filler_a = upload_txt(c, "filler_a.txt", f"{HOOK} lease deposit general rules. Ordinary document. " * 8)
    filler_b = upload_txt(c, "filler_b.txt", f"{HOOK} another document about deposit refunds. " * 8)
    chunks_before = len(ctx["vector_store"].get_all_documents())
    edges_before = _db_scan(ctx)["edges"]

    # ── phase 1: marker only in client memory ──
    _mem_client_with_marker(c)
    ctx["llm"].prompts.clear()
    p1 = _probe(c, filler_a, filler_b, "chat-1")
    for name, (status, text) in p1.items():
        assert status < 500 or name == "graph_mindmap_multi", (name, status, text[:300])
        assert MARK not in text, f"client memory leaked into {name}"
    assert not any(MARK in p for p in ctx["llm"].prompts), "client memory reached an LLM prompt"
    assert ctx["llm"].prompts, "no LLM call was observed -- prompt log is not measuring"
    assert not any(MARK in t for t in ctx["main_added"])
    main_docs = ctx["vector_store"].get_all_documents()
    assert len(main_docs) == chunks_before and not any(MARK in d.page_content for d in main_docs)
    assert chain_mod._bm25_cache["retriever"] is not None, "BM25 arm never ran -- check is vacuous"
    assert MARK not in _bm25_cache_texts() and HOOK in _bm25_cache_texts()
    db1 = _db_scan(ctx)
    assert MARK not in db1["chat"] and MARK not in db1["docs"] and db1["edges"] == edges_before
    assert f'"chunk_count":{chunks_before}' in p1["health_deep"][1].replace(" ", "")

    # ── phase 2 (positive control): the SAME marker as a normal document ──
    doc_m = upload_txt(c, f"doc_{MARK}.txt", f"{HOOK} lease deposit, deposit number {MARK}. Ordinary document. " * 3)
    ctx["llm"].prompts.clear()
    p2 = _probe(c, doc_m, filler_a, "chat-2")
    missing = [n for n in CONTENT_ROUTES if MARK not in p2[n][1]]
    assert missing == [], f"positive control failed: these probes could not see a document marker: {missing}"
    assert any(MARK in p for p in ctx["llm"].prompts)
    assert any(MARK in t for t in ctx["main_added"])
    assert MARK in _db_scan(ctx)["chat"]
    deep = p2["health_deep"][1].replace(" ", "")
    assert f'"chunk_count":{len(ctx["vector_store"].get_all_documents())}' in deep
    assert len(ctx["vector_store"].get_all_documents()) > chunks_before


def test_controls_for_routes_without_document_text(app_ctx):
    """ask-ai routes and multi-doc graph routes: show their instruments can see a marker."""
    c, ctx = app_ctx
    doc_m = upload_txt(c, f"doc_{MARK}.txt", f"{HOOK} deposit number {MARK}. " * 3)
    other = upload_txt(c, "other.txt", f"{HOOK} ordinary. " * 3)
    for path in ("/query/ask-ai", "/query/ask-ai/stream"):
        r = c.post(path, json={"question": f"{QUERY} {MARK}"})
        assert MARK in r.text, path                    # the echo reaches the response body
    ctx["llm"].prompts.clear()
    c.get(f"/graph/mindmap-multi?doc_ids={doc_m},{other}")
    assert any(MARK in p for p in ctx["llm"].prompts), "mindmap-multi prompt log blind to doc text"
    r = c.get(f"/graph/nodes-multi?doc_ids={doc_m},{other}")
    assert r.status_code == 200 and MARK in r.text


# Uploaded documents are ASCII on purpose: DocumentProcessor's TextLoader opens .txt
# with the platform default encoding, which is GBK on a Chinese-locale Windows box
# (UnicodeDecodeError, observed 2026-12-01). Pre-existing, unrelated to client memory;
# the production container's default is UTF-8.

# ─── the process-global BM25 cache (review item P1-2), both orders ────────────────
# OBSERVED: retrieve_and_rank runs its BM25 arm only for a SCOPED query (doc_ids set,
# retrieval.py:1858-1860). An unscoped /query never reads or fills the cache, so each
# order is checked twice: unscoped (as specified) and scoped (where the arm runs, so the
# cache is really exercised -- asserted, not assumed).
def _query_text(c, doc_ids=None) -> str:
    body = {"question": QUERY}
    if doc_ids is not None:
        body["doc_ids"] = doc_ids
    r = c.post("/query", json=body)
    assert r.status_code == 200, r.text
    return r.text


def _filler(c) -> list[str]:
    return [upload_txt(c, "filler.txt", f"{HOOK} lease deposit general rules FILLERONLY. " * 8),
            upload_txt(c, "filler2.txt", f"{HOOK} deposit refunds FILLERONLY. " * 8)]


def test_recall_then_query(app_ctx):
    c, ctx = app_ctx
    docs = _filler(c)
    cid = _mem_client_with_marker(c)                    # recall runs first
    assert c.post(f"/memory/clients/{cid}/recall", json={"query": QUERY}).status_code == 200
    assert MARK not in _query_text(c)                   # legal /query, doc_ids=None
    assert chain_mod._bm25_cache["retriever"] is None   # unscoped: arm did not run
    assert MARK not in _query_text(c, docs)             # scoped: arm runs
    assert "FILLERONLY" in _bm25_cache_texts()          # ...and the cache was really built
    assert MARK not in _bm25_cache_texts()


def test_query_then_recall_then_query(app_ctx):
    c, ctx = app_ctx
    docs = _filler(c)
    assert MARK not in _query_text(c)
    assert MARK not in _query_text(c, docs)             # builds the main BM25 cache first
    assert "FILLERONLY" in _bm25_cache_texts()
    cid = _mem_client_with_marker(c)
    r = c.post(f"/memory/clients/{cid}/recall", json={"query": f"{QUERY} FILLERONLY", "k": 50})
    assert r.status_code == 200
    # recall never reads the main corpus (the response echoes the query, so check results)
    assert not any("FILLERONLY" in x["text"] for x in r.json()["results"])
    assert any(MARK in x["text"] for x in r.json()["results"])
    assert MARK not in _query_text(c)
    assert MARK not in _query_text(c, docs)
    assert MARK not in _bm25_cache_texts()


def test_control_a_contaminated_bm25_cache_would_be_seen_by_query(app_ctx):
    """Simulates the failure predicted in review -- client chunks in the global BM25 cache
    under a key /query will look up -- and checks /query then shows the marker, so the
    two tests above can see contamination if it ever happens."""
    from langchain_community.retrievers import BM25Retriever
    from langchain_core.documents import Document
    c, ctx = app_ctx
    docs = _filler(c)
    assert MARK not in _query_text(c, docs)
    poisoned = [Document(page_content=MEM_SESSION, metadata={
        # chunk_index unused by any real chunk: a key that collides with a vector hit is
        # merged into it and keeps the vector doc's text (retrieval.py _rrf_merge_bm25).
        "doc_id": docs[0], "chunk_index": 999, "source_file": "memory"})]
    chain_mod._bm25_cache["retriever"] = BM25Retriever.from_documents(
        poisoned, k=10, preprocess_func=chain_mod.cjk_aware_preprocess)
    chain_mod._bm25_cache["doc_ids_key"] = (chain_mod.BM25_TOKENIZER_VERSION, tuple(sorted(docs)))
    assert MARK in _query_text(c, docs)


# ─── static: nothing outside the module can reach it ─────────────────────────
ALLOWED_IMPORTERS = {"app/main.py", "app/routers/memory.py"}


def _imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
            mods.update(f"{node.module}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
    return mods


def test_only_the_memory_router_and_main_import_the_memory_package():
    importers = set()
    for py in (REPO / "app").rglob("*.py"):
        rel = py.relative_to(REPO).as_posix()
        if rel.startswith("app/memory/"):
            continue
        if any(m == "app.memory" or m.startswith("app.memory.") or m == "app.routers.memory"
               for m in _imports_of(py)):
            importers.add(rel)
    # CONTROL: the scanner does find the legitimate importers.
    assert ALLOWED_IMPORTERS <= importers, importers
    assert importers == ALLOWED_IMPORTERS, f"unexpected importers of client memory: {importers - ALLOWED_IMPORTERS}"


def test_memory_tables_and_index_are_referenced_only_inside_the_module():
    needles = ("MemoryClientModel", "MemorySessionModel", "MemoryChunkModel", "memory_index",
               "MemoryTokenModel", "MemoryTokenClientModel",
               # P2
               "MemoryFactModel", "MemoryEntityModel", "MemoryFactEntityModel", "MemoryLinkModel",
               "MemoryExtractionRunModel")
    allowed = {"app/db/models.py", "app/main.py", "app/dependencies.py", "app/routers/memory.py"}
    offenders, seen = {}, set()
    for py in (REPO / "app").rglob("*.py"):
        rel = py.relative_to(REPO).as_posix()
        text = py.read_text(encoding="utf-8")
        hit = [n for n in needles if re.search(rf"\b{n}\b", text)]
        if hit:
            seen.add(rel)
            if not rel.startswith("app/memory/") and rel not in allowed:
                offenders[rel] = hit
    assert "app/memory/service.py" in seen and "app/db/models.py" in seen   # control
    assert offenders == {}



def test_memory_package_never_reaches_the_app_reranker_or_retrieval_pipeline():
    """The app reranker follows RERANK_PROVIDER(_OVERRIDE), a hosted service in
    production; retrieve_and_rank has the process-global BM25 cache, query expansion
    and web search. Client memory must reach none of them."""
    forbidden_modules = ("app.services.retrieval", "app.services.web_search")
    forbidden_names = ("_get_reranker", "_rerank_results", "retrieve_and_rank",
                       "_build_hybrid_retriever", "_bm25_cache")
    files = sorted((REPO / "app" / "memory").glob("*.py")) + [REPO / "app" / "routers" / "memory.py"]
    assert len(files) >= 6
    for py in files:
        mods = _imports_of(py)
        assert not any(m.startswith(forbidden_modules) for m in mods), (py.name, mods)
        assert not any(m.endswith(forbidden_names) for m in mods), (py.name, mods)
        code = py.read_text(encoding="utf-8")
        for name in forbidden_names:
            assert not re.search(rf"\b{name}\s*\(", code), (py.name, name)
    # CONTROL: the same scanner flags the module that does use them.
    chain_imports = _imports_of(REPO / "app" / "services" / "retrieval.py")
    assert any(m.endswith("_bm25_cache") for m in chain_imports)
