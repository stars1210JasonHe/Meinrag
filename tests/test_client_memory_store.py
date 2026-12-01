"""Client memory store + service: BM25, model binding, LRU, crash-recovery scope,
delete (with before/after counters) and a deterministic delete-vs-write race."""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import numpy as np
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, MemoryChunkModel, MemoryClientModel, MemorySessionModel, UserModel
from app.memory import service as svc
from app.memory.embeddings import MemoryEmbedder
from app.memory.index import BM25, EmbeddingModelMismatch, MemoryIndexManager, normalise_vectors
from app.rag.chain import cjk_aware_preprocess
from tests._client_memory_fakes import FAKE_MODEL, HashEmbeddings

CHUNK = dict(chunk_size=200, chunk_overlap=40)


# ─── BM25 ────────────────────────────────────────────────────────────────────
class TestBM25:
    @pytest.mark.parametrize("docs", [
        ["王女士：我不同意方案B"],                              # 1 chunk
        ["王女士：方案B不行", "律师：方案B可以再谈"],           # term in every chunk
        ["王女士：方案B不行", "律师：下次再约"],                # term in 1 of 2
    ])
    def test_matching_chunk_scores_positive_on_tiny_corpora(self, docs):
        # rank_bm25.BM25Okapi scores these -0.549 / negative / 0.0 (measured 2026-12-01).
        bm = BM25([cjk_aware_preprocess(d) for d in docs])
        scores = bm.scores(cjk_aware_preprocess("方案B"))
        for d, s in zip(docs, scores):
            if "方案B" in d:
                assert s > 0
            else:
                assert s == 0

    def test_ranks_match_above_non_match(self):
        docs = ["王女士：方案B不行", "律师：下次再约", "王女士：好的"]
        s = BM25([cjk_aware_preprocess(d) for d in docs]).scores(cjk_aware_preprocess("方案B"))
        assert s[0] > s[1] and s[0] > s[2]


# ─── index manager ───────────────────────────────────────────────────────────
def _cid(n: int) -> str:
    return f"{n:032x}"


def _index_with(mgr: MemoryIndexManager, cid: str, texts: list[str], model: str = FAKE_MODEL,
                provider: str = "openai"):
    emb = HashEmbeddings(model=model)
    vecs = normalise_vectors(emb.embed_documents(texts))
    rows = [{"chunk_id": f"c{i}", "session_id": "s", "text": t} for i, t in enumerate(texts)]
    base = mgr.load(cid, provider, model) or mgr.new_index(provider, model, vecs.shape[1])
    mgr.publish(cid, base.with_added(rows, vecs))


class TestIndexManager:
    def test_model_mismatch_on_load_raises_clear_error(self, tmp_path):
        mgr = MemoryIndexManager(tmp_path, cache_size=4)
        _index_with(mgr, _cid(1), ["租金太高"], model="model-a")
        fresh = MemoryIndexManager(tmp_path, cache_size=4)     # empty cache -> disk
        assert fresh.load(_cid(1), "openai", "model-a") is not None   # control: same pair loads
        fresh2 = MemoryIndexManager(tmp_path, cache_size=4)
        with pytest.raises(EmbeddingModelMismatch, match="model-a.*model-b"):
            fresh2.load(_cid(1), "openai", "model-b")
        with pytest.raises(EmbeddingModelMismatch):            # cached path checks too
            fresh.load(_cid(1), "openai", "model-b")
        with pytest.raises(EmbeddingModelMismatch, match="openai.*local"):   # provider alone
            MemoryIndexManager(tmp_path, cache_size=4).load(_cid(1), "local", "model-a")
        meta = (tmp_path / _cid(1) / "index" / "meta.json").read_text(encoding="utf-8")
        assert '"embedding_provider": "openai"' in meta and '"embedding_model": "model-a"' in meta

    def test_reload_from_disk_gives_same_rows_and_search(self, tmp_path):
        mgr = MemoryIndexManager(tmp_path, cache_size=4)
        _index_with(mgr, _cid(2), ["方案B租金", "hello lease", "静安区房子"])
        ci = MemoryIndexManager(tmp_path, cache_size=4).load(_cid(2), "openai", FAKE_MODEL)
        assert [r["text"] for r in ci.rows] == ["方案B租金", "hello lease", "静安区房子"]
        q = normalise_vectors([HashEmbeddings().embed_query("静安区")])[0]
        assert ci.vector_search(np.asarray(q), 1)[0][0]["text"] == "静安区房子"

    def test_rejects_non_id_paths(self, tmp_path):
        mgr = MemoryIndexManager(tmp_path, cache_size=4)
        for bad in ("../x", "ABC", "", _cid(1) + "/.."):
            with pytest.raises(Exception):
                mgr.client_dir(bad)

    def test_lru_evicts_oldest(self, tmp_path):
        mgr = MemoryIndexManager(tmp_path, cache_size=2)
        for n in (1, 2, 3):
            _index_with(mgr, _cid(n), [f"文本{n}"])
        assert mgr.cached_client_ids() == [_cid(2), _cid(3)]
        assert mgr.load(_cid(1), "openai", FAKE_MODEL) is not None   # evicted -> reloads from disk

    async def test_lru_never_evicts_a_client_whose_write_lock_is_held(self, tmp_path):
        mgr = MemoryIndexManager(tmp_path, cache_size=1)
        _index_with(mgr, _cid(1), ["一"])
        async with mgr.lock(_cid(1)):
            _index_with(mgr, _cid(2), ["二"])
            assert _cid(1) in mgr.cached_client_ids()          # held: kept over the limit
        _index_with(mgr, _cid(3), ["三"])
        assert mgr.cached_client_ids() == [_cid(3)]            # control: evicted once released


# ─── crash-recovery scope (Fermat P3-2) ──────────────────────────────────────
def _plant_prev(parent: Path, marker: str, files=("index.faiss", "chunks.json", "meta.json")):
    d = parent / ".prev-999-orphan"
    d.mkdir(parents=True)
    for f in files:
        (d / f).write_text(marker, encoding="utf-8")
    old = time.time() - 120
    os.utime(d, (old, old))
    return d


class TestRecoveryScope:
    def test_orphan_in_client_a_dir_is_not_adopted_by_client_b(self, tmp_path):
        mgr = MemoryIndexManager(tmp_path, cache_size=4)
        a, b = _cid(0xA), _cid(0xB)
        orphan = _plant_prev(mgr.client_dir(a), "CLIENT_A_MARKER")
        mgr.client_dir(b).mkdir(parents=True)
        assert mgr.load(b, "openai", FAKE_MODEL) is None
        assert not (mgr.client_dir(b) / "index").exists()
        assert orphan.exists()

    def test_control_recovery_is_live_for_the_clients_own_dir(self, tmp_path):
        # Proves the check above could see an adoption: a COMPLETE .prev- of a real
        # index in B's OWN dir is adopted.
        mgr = MemoryIndexManager(tmp_path, cache_size=4)
        b = _cid(0xB)
        _index_with(mgr, b, ["B的内容"])
        live = mgr.client_dir(b) / "index"
        os.replace(live, mgr.client_dir(b) / ".prev-1-crash")
        fresh = MemoryIndexManager(tmp_path, cache_size=4)
        ci = fresh.load(b, "openai", FAKE_MODEL)
        assert ci is not None and ci.rows[0]["text"] == "B的内容"

    def test_control_shared_parent_layout_does_adopt(self, tmp_path):
        # Fermat's control on the MAIN store class: FAISSStoreManager persists to
        # <arg>/faiss and recovers from <arg>/.prev-*, so two clients whose persist
        # dirs sit flat under one parent adopt each other's orphan. This is why the
        # memory index does not use it that way.
        from app.vectorstore.faiss_store import FAISSStoreManager
        root = tmp_path / "shared"
        a = FAISSStoreManager(root); a._persist_dir = root / "A"
        b = FAISSStoreManager(root); b._persist_dir = root / "B"
        _plant_prev(a._persist_dir.parent, "CLIENT_A_MARKER", files=("index.faiss", "index.pkl"))
        b._recover_interrupted_publish()
        assert (b._persist_dir / "index.faiss").read_text(encoding="utf-8") == "CLIENT_A_MARKER"


# ─── service: delete + race ──────────────────────────────────────────────────
@pytest_asyncio.fixture
async def env(tmp_path):
    """File-backed sqlite (separate connections, like production) + a real index."""
    url = "sqlite+aiosqlite:///" + (tmp_path / "m.db").as_posix()
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        s.add_all([UserModel(user_id="alice", display_name="Alice"),
                   UserModel(user_id="bob", display_name="Bob")])
        await s.commit()
    index = MemoryIndexManager(tmp_path / "mem", cache_size=8)
    yield factory, index
    await engine.dispose()


async def _new_client(factory, user="alice", name="客户"):
    async with factory() as db:
        c = await svc.create_client(db, user, name)
        await db.commit()
        return c.client_id


async def _ingest(factory, index, cid, text, user="alice", emb=None, **kw):
    async with factory() as db:
        return await svc.ingest_session(
            db, index, MemoryEmbedder(emb or HashEmbeddings(), "openai", FAKE_MODEL),
            client_id=cid, user_id=user, text=text, source_type="client_conversation",
            occurred_at=None, source=None, **CHUNK, **kw)


async def _recall(factory, index, cid, q, k=5):
    async with factory() as db:
        return await svc.recall(db, index, MemoryEmbedder(HashEmbeddings(), "openai", FAKE_MODEL),
                                client_id=cid, query=q, k=k, fetch_k=50, rrf_k=60)


async def _counts(factory, index, cid) -> dict:
    """Independent counter (own SQL, own filesystem check) -- not svc.remaining()."""
    async with factory() as db:
        n = {}
        for m in (MemorySessionModel, MemoryChunkModel):
            n[m.__tablename__] = (await db.execute(
                select(func.count()).select_from(m).where(m.client_id == cid))).scalar_one()
        row = (await db.execute(select(MemoryClientModel).where(
            MemoryClientModel.client_id == cid))).scalar_one_or_none()
    n["client_status"] = row.status if row else None
    n["client_name"] = row.display_name if row else None
    n["dir"] = (index.root / cid).exists()
    n["cached"] = cid in index.cached_client_ids()
    return n


class TestDelete:
    async def test_delete_counters_positive_before_zero_after_others_untouched(self, env):
        factory, index = env
        a = await _new_client(factory, name="王女士")
        b = await _new_client(factory, name="李先生")
        await _ingest(factory, index, a, "王女士：MARKAAA 我不同意方案B。\n律师：好的。\n")
        await _ingest(factory, index, b, "李先生：MARKBBB 房子在静安区。\n律师：明白。\n")
        assert any("MARKAAA" in h["text"] for h in await _recall(factory, index, a, "MARKAAA"))

        before = await _counts(factory, index, a)
        # CONTROL: the same counters see the data before the delete.
        assert before["memory_sessions"] > 0 and before["memory_chunks"] > 0
        assert before["dir"] and before["cached"] and before["client_status"] == "active"

        async with factory() as db:
            rem = await svc.delete_client(db, index, a, "alice")
        assert svc.all_zero(rem), rem

        after = await _counts(factory, index, a)
        assert after == {"memory_sessions": 0, "memory_chunks": 0, "client_status": "deleted",
                         "client_name": svc.DELETED_NAME, "dir": False, "cached": False}
        # other client untouched
        assert any("MARKBBB" in h["text"] for h in await _recall(factory, index, b, "MARKBBB"))
        assert (await _counts(factory, index, b))["memory_chunks"] > 0

    async def test_deleted_client_rejects_everything(self, env):
        factory, index = env
        a = await _new_client(factory)
        await _ingest(factory, index, a, "客户：内容。\n律师：好。\n")
        async with factory() as db:
            await svc.delete_client(db, index, a, "alice")
        with pytest.raises(svc.ClientNotFound):
            await _ingest(factory, index, a, "客户：复活？\n律师：不。\n")
        async with factory() as db:
            with pytest.raises(svc.ClientNotFound):
                await svc.get_owned_client(db, a, "alice")
            with pytest.raises(svc.ClientNotFound):
                await svc.delete_client(db, index, a, "alice")
        assert (await _counts(factory, index, a))["memory_sessions"] == 0

    async def test_interrupted_delete_is_resumable(self, env):
        factory, index = env
        a = await _new_client(factory)
        await _ingest(factory, index, a, "客户：内容。\n律师：好。\n")
        async with factory() as db:
            await svc.mark_deleting(db, a, "alice")        # crash right after step 1
        with pytest.raises(svc.ClientDeleting):
            await _ingest(factory, index, a, "客户：新的。\n律师：好。\n")
        async with factory() as db:
            rem = await svc.delete_client(db, index, a, "alice")
        assert svc.all_zero(rem)

    async def test_delete_waits_for_an_in_flight_write_lock(self, env):
        factory, index = env
        a = await _new_client(factory)
        await _ingest(factory, index, a, "客户：内容。\n律师：好。\n")
        lock = index.lock(a)
        await lock.acquire()                                # a writer is mid-write
        async def _delete():
            async with factory() as db:
                return await svc.delete_client(db, index, a, "alice")
        task = asyncio.create_task(_delete())
        await asyncio.sleep(0.2)
        assert not task.done()
        assert (await _counts(factory, index, a))["client_status"] == "deleting"
        assert (index.root / a).exists()                    # nothing removed under the lock
        lock.release()
        assert svc.all_zero(await asyncio.wait_for(task, 10))


class TestDeleteWriteRace:
    """Deterministic: a barrier holds the writer after embedding, before its write."""

    @pytest.mark.parametrize("delete_completes", [True, False])
    async def test_write_after_tombstone_is_refused_and_resurrects_nothing(self, env, delete_completes):
        factory, index = env
        a = await _new_client(factory)
        await _ingest(factory, index, a, "客户：第一次会谈。\n律师：好。\n")

        at_barrier, release = asyncio.Event(), asyncio.Event()
        async def barrier():
            at_barrier.set()
            await release.wait()

        writer = asyncio.create_task(_ingest(
            factory, index, a, "客户：RESURRECT 迟到的写入。\n律师：好。\n", _before_write=barrier))
        await asyncio.wait_for(at_barrier.wait(), 10)       # writer passed its first check

        async with factory() as db:
            if delete_completes:
                rem = await svc.delete_client(db, index, a, "alice")
                assert svc.all_zero(rem)
            else:
                await svc.mark_deleting(db, a, "alice")     # delete started, not finished
        refused_before = index.refused_writes
        release.set()
        with pytest.raises(svc.ClientNotFound if delete_completes else svc.ClientDeleting):
            await asyncio.wait_for(writer, 10)
        # The writer DID reach its write-time check after the tombstone.
        assert index.refused_writes == refused_before + 1

        n = await _counts(factory, index, a)
        if delete_completes:
            assert n["memory_sessions"] == 0 and n["memory_chunks"] == 0
            assert not n["dir"] and not n["cached"]
        else:
            assert n["memory_sessions"] == 1                # only the first session
        async with factory() as db:
            texts = (await db.execute(select(MemorySessionModel.text).where(
                MemorySessionModel.client_id == a))).scalars().all()
        assert not any("RESURRECT" in t for t in texts)
        if (index.root / a / "index" / "chunks.json").exists():
            assert "RESURRECT" not in (index.root / a / "index" / "chunks.json").read_text(encoding="utf-8")

    async def test_control_without_delete_the_barriered_write_lands(self, env):
        # Control: the same barrier with no delete lets the write through, so the
        # refusals above come from the tombstone, not from the barrier itself.
        factory, index = env
        a = await _new_client(factory)
        release = asyncio.Event()
        async def barrier():
            await release.wait()
        writer = asyncio.create_task(_ingest(
            factory, index, a, "客户：RESURRECT 正常写入。\n律师：好。\n", _before_write=barrier))
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.wait_for(writer, 10)
        assert index.refused_writes == 0
        assert any("RESURRECT" in h["text"] for h in await _recall(factory, index, a, "RESURRECT"))


class TestInProcessLock:
    """The per-client asyncio.Lock is what serialises ingest and delete in P1."""

    async def test_delete_waits_for_a_writer_inside_the_lock_then_removes_its_write(self, env):
        factory, index = env
        a = await _new_client(factory)
        in_lock, release = asyncio.Event(), asyncio.Event()

        async def inside():
            in_lock.set()
            await release.wait()

        writer = asyncio.create_task(_ingest(
            factory, index, a, "客户：INLOCK 已通过检查的写入。\n律师：好。\n", _inside_lock=inside))
        await asyncio.wait_for(in_lock.wait(), 10)          # writer passed its check, holds the lock

        async def _delete():
            async with factory() as db:
                return await svc.delete_client(db, index, a, "alice")
        deleter = asyncio.create_task(_delete())
        await asyncio.sleep(0.2)
        assert not deleter.done(), "delete did not wait for the lock"
        assert (await _counts(factory, index, a))["client_status"] == "deleting"

        release.set()
        await asyncio.wait_for(writer, 10)                  # its write lands...
        rem = await asyncio.wait_for(deleter, 10)           # ...then the delete removes it
        assert svc.all_zero(rem), rem
        n = await _counts(factory, index, a)
        assert n["memory_sessions"] == 0 and n["memory_chunks"] == 0
        assert not n["dir"] and not n["cached"] and n["client_status"] == "deleted"
        assert index.refused_writes == 0
