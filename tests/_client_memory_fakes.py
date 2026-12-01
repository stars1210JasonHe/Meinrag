"""Offline fakes + app factory for the client-memory tests (no API key, no network)."""
from __future__ import annotations

import os
import tempfile
import zlib
from contextlib import asynccontextmanager
from pathlib import Path

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

EMBED_DIM = 4096
FAKE_MODEL = "fake-hash-v1"


def char_buckets(text: str, dim: int = EMBED_DIM) -> set[int]:
    return {zlib.crc32(ch.encode("utf-8")) % dim for ch in text if not ch.isspace()}


class HashEmbeddings(Embeddings):
    """Deterministic bag-of-characters embedding: one crc32 bucket per character.

    Two texts are similar exactly when they share characters, which makes "this
    query should rank that session first" checkable by construction.
    """

    def __init__(self, dim: int = EMBED_DIM, model: str = FAKE_MODEL):
        self.dim = dim
        self.model = model

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for ch in text:
            if not ch.isspace():
                v[zlib.crc32(ch.encode("utf-8")) % self.dim] += 1.0
        return v

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


class RecordingLLM(BaseChatModel):
    """Echoes its whole prompt back as the answer and records every prompt it sees.

    Echo means anything that reached the LLM's context reaches the response body,
    so an absence check on the response also covers the context. The record is a
    second instrument for routes whose response does not show their prompt
    (mindmap, health ping).
    """
    prompts: list = []

    @property
    def _llm_type(self):
        return "recording-echo"

    def _answer(self, messages):
        text = " ".join(getattr(m, "content", str(m)) for m in messages)
        self.prompts.append(text)
        if "valid JSON" in text or "query_type" in text.lower() or '"types"' in text:
            return '{"types": ["exploratory"], "label": null}'
        return "ECHO: " + text

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self._answer(messages)))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages)


def make_app(tmp_path: Path, *, client_memory_enabled: bool = True, db_engine=None, **overrides):
    """create_app() with a real main FAISS, a real per-client memory index, sqlite,
    HashEmbeddings and RecordingLLM. Returns (app, ctx); ctx is filled at startup
    with: llm, embeddings, vector_store, memory_index, session_factory, main_added.
    db_engine: use this async engine instead of a plain in-memory one.
    """
    from app.config import Settings
    from app.db.models import Base, UserModel
    from app.dependencies import get_db, get_embeddings, get_llm, get_summary_store
    from app.main import create_app
    from app.memory.index import MemoryIndexManager
    from app.vectorstore.faiss_store import FAISSStoreManager

    upload_dir, vs_dir, mem_dir = tmp_path / "uploads", tmp_path / "vs", tmp_path / "vectorstore_memory"
    upload_dir.mkdir(exist_ok=True)
    vs_dir.mkdir(exist_ok=True)
    engine = db_engine or create_async_engine("sqlite+aiosqlite://",
                                              connect_args={"check_same_thread": False},
                                              poolclass=StaticPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    emb = HashEmbeddings()
    llm = RecordingLLM(prompts=[])
    ctx: dict = {"engine": engine, "llm": llm, "embeddings": emb, "session_factory": session_factory,
                 "main_added": [], "mem_dir": mem_dir}

    kw = dict(
        _env_file=None,
        database_url="sqlite+aiosqlite://",
        upload_dir=upload_dir,
        vectorstore_dir=vs_dir,
        openai_api_key="sk-fake-not-used",
        openai_embedding_model=FAKE_MODEL,
        summary_enabled=False,
        classification_enabled=False,
        user_isolation="none",
        hybrid_search_enabled=True,
        rerank_enabled=False,
        query_expansion_enabled=False,
        visual_proximity_enabled=False,
        web_search_enabled=False,
        router_enabled=False,
        chunk_size=200,
        chunk_overlap=40,
        client_memory_enabled=client_memory_enabled,
        client_memory_vectorstore_dir=mem_dir,
        client_memory_index_cache_size=8,
        # Pre-token behaviour (X-User-Id owner check only), which these helpers were
        # written for. The setting's DEFAULT is True; tests/test_client_memory_tokens.py
        # turns it on and checks the default.
        client_memory_require_token=False,
    )
    kw.update(overrides)
    settings = Settings(**kw)
    ctx["settings"] = settings

    @asynccontextmanager
    async def _lifespan(app):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as s:
            s.add(UserModel(user_id="admin", display_name="Admin"))
            await s.commit()
        vs = FAISSStoreManager(vs_dir)
        vs.initialize(emb)
        orig_add = vs.add_documents

        def _spy(documents, doc_id):
            ctx["main_added"].extend(d.page_content for d in documents)
            return orig_add(documents, doc_id)
        vs.add_documents = _spy
        app.state.settings = settings
        app.state.db_engine = engine
        app.state.db_session_factory = session_factory
        app.state.vector_store = vs
        app.state.summary_store = None
        app.state.llm = llm
        app.state.embeddings = emb
        app.state.mapping_crypto = None
        app.state.anonymization_engine = None
        app.state.memory_index = (MemoryIndexManager(mem_dir, settings.client_memory_index_cache_size)
                                  if client_memory_enabled else None)
        ctx["vector_store"] = vs
        ctx["memory_index"] = app.state.memory_index
        yield
        await engine.dispose()

    async def _get_db():
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app = create_app()
    app.router.lifespan_context = _lifespan
    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_llm] = lambda: llm
    app.dependency_overrides[get_embeddings] = lambda: emb
    app.dependency_overrides[get_summary_store] = lambda: None
    return app, ctx


def upload_txt(client, filename: str, text: str, headers=None) -> str:
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write(text)
        path = f.name
    try:
        with open(path, "rb") as fh:
            r = client.post("/documents/upload?auto_suggest=false",
                            files={"file": (filename, fh, "text/plain")}, headers=headers or {})
        assert r.status_code == 200, f"upload failed: {r.status_code} {r.text}"
        return r.json()["doc_id"]
    finally:
        os.unlink(path)


def h(user: str | None) -> dict:
    return {"X-User-Id": user} if user else {}
