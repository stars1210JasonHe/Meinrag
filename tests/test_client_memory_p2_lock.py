"""Client memory P2 write lock, delete-vs-extraction race, and statement order.

WHAT THIS FILE CAN AND CANNOT SHOW. It runs on SQLite, where the PostgreSQL advisory
lock is a no-op. It shows: (1) the exact advisory statement + key emitted on a
'postgresql' dialect, as the first statement inside the in-process lock; (2) every
writer (ingest, extraction, delete) takes the lock and does all its writes after it
and before the next COMMIT (same transaction); (3) a deterministic delete-vs-
extraction race refuses the late write. It does NOT show cross-process exclusion on a
real PostgreSQL: that is scripts/memory_advisory_lock_check.py, run on the NAS.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import date, datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import (
    Base, MemoryEntityModel, MemoryExtractionRunModel, MemoryFactEntityModel, MemoryFactModel,
    MemoryLinkModel, UserModel,
)
from app.memory import facts as fx
from app.memory import locking
from app.memory import service as svc
from app.memory.embeddings import MemoryEmbedder
from app.memory.extraction import CandidateFact, FakeFactExtractor
from app.memory.index import MemoryIndexManager
from tests._client_memory_fakes import FAKE_MODEL, HashEmbeddings

P2_TABLES = (MemoryFactModel, MemoryEntityModel, MemoryFactEntityModel, MemoryLinkModel,
             MemoryExtractionRunModel)
TEXT_A = ("客户：关于方案B，我不同意这个价格，太高了。\n"
          "律师：我建议先申请行政复议，期限是2026-02-01之前。\n")
TEXT_B = "客户：方案B的价格我现在同意了，可以签。\n律师：好的。\n"
SCRIPT = {
    "不同意这个价格": [
        CandidateFact("client_statement", "不同意价格", "我不同意这个价格，太高了", subject="价格",
                      exclusive=True, entities=("方案B",)),
        CandidateFact("deadline_todo", "复议期限", "期限是2026-02-01之前", due_date=date(2026, 2, 1)),
    ],
    "现在同意了": [
        CandidateFact("client_statement", "同意价格", "方案B的价格我现在同意了", subject="价格",
                      exclusive=True, entities=("方案B",)),
    ],
}
EXTRACT_KW = dict(min_quote_chars=8, max_chars=60_000, lawyer_labels=["律师"], assistant_labels=["助手"])


# ─── the lock primitive ──────────────────────────────────────────────────────
def test_advisory_key_is_stable_signed_64bit_and_per_client():
    cid = "0123456789abcdef0123456789abcdef"
    expect = int.from_bytes(hashlib.sha256(cid.encode()).digest()[:8], "big", signed=True)
    assert locking.advisory_key(cid) == expect
    assert -2 ** 63 <= expect < 2 ** 63
    assert locking.advisory_key(cid) != locking.advisory_key("f" * 32)


class _PgBind:
    class dialect:
        name = "postgresql"


class _RecordingPgSession:
    """Stands in for an AsyncSession on PostgreSQL: records what would be executed."""
    def __init__(self, index=None, cid=None):
        self.executed, self.index, self.cid = [], index, cid

    def get_bind(self):
        return _PgBind()

    async def execute(self, stmt, params=None):
        held = self.index.lock(self.cid).locked() if self.index is not None else None
        self.executed.append((str(stmt), dict(params or {}), held))


async def test_postgres_path_emits_the_advisory_statement_with_the_client_key():
    db = _RecordingPgSession()
    assert await locking.acquire_db_client_lock(db, "a" * 32) is True
    assert db.executed == [("SELECT pg_advisory_xact_lock(:key)", {"key": locking.advisory_key("a" * 32)}, None)]


async def test_client_write_lock_takes_the_db_lock_first_inside_the_process_lock(tmp_path):
    index = MemoryIndexManager(tmp_path / "m", 4)
    cid = "c" * 32
    db = _RecordingPgSession(index, cid)
    async with locking.client_write_lock(db, index, cid):
        assert index.lock(cid).locked()
        await db.execute("SELECT 1")
    assert [e[0] for e in db.executed] == [locking.ADVISORY_SQL, "SELECT 1"]
    assert db.executed[0][2] is True, "advisory lock taken outside the in-process lock"
    assert not index.lock(cid).locked()


async def test_sqlite_path_is_a_noop(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///" + (tmp_path / "x.db").as_posix())
    seen = []
    event.listen(engine.sync_engine, "before_cursor_execute",
                 lambda c, cur, st, p, ctx, em: seen.append(st))
    async with AsyncSession(engine) as db:
        assert await locking.acquire_db_client_lock(db, "a" * 32) is False
    assert seen == []
    await engine.dispose()


# ─── service-level env (file-backed sqlite, like production: separate connections)
@pytest_asyncio.fixture
async def env(tmp_path):
    url = "sqlite+aiosqlite:///" + (tmp_path / "m.db").as_posix()
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        s.add(UserModel(user_id="alice", display_name="Alice"))
        await s.commit()
    index = MemoryIndexManager(tmp_path / "mem", cache_size=8)
    yield engine, factory, index
    await engine.dispose()


EMB = MemoryEmbedder(HashEmbeddings(), "openai", FAKE_MODEL)


async def _client(factory):
    async with factory() as db:
        c = await svc.create_client(db, "alice", "客户")
        await db.commit()
        return c.client_id


async def _ingest(factory, index, cid, text, when):
    async with factory() as db:
        s, _ = await svc.ingest_session(db, index, EMB, client_id=cid, user_id="alice", text=text,
                                        source_type="client_conversation", occurred_at=when,
                                        source=None, chunk_size=200, chunk_overlap=40)
        return s.session_id


async def _extract(factory, index, cid, extractor, session_ids=None):
    async with factory() as db:
        return await fx.extract_sessions(db, index, EMB, extractor, client_id=cid, user_id="alice",
                                         session_ids=session_ids, **EXTRACT_KW)


async def _p2_counts(factory, index, cid):
    async with factory() as db:
        n = {m.__tablename__: (await db.execute(select(func.count()).select_from(m)
                                                .where(m.client_id == cid))).scalar_one()
             for m in P2_TABLES}
    n["fact_dir"] = (index.root / cid / "facts").exists()
    return n


# ─── every writer takes the lock, writes in the same transaction ─────────────
_WRITE = re.compile(r"^\s*(INSERT INTO|DELETE FROM|UPDATE)\s+\"?(memory_\w+)", re.I)


async def test_every_writer_locks_then_writes_before_its_commit(env, monkeypatch):
    engine, factory, index = env
    seen: list[tuple] = []

    async def recording_lock(db, client_id):
        seen.append(("LOCK", client_id))
        return False
    monkeypatch.setattr(locking, "acquire_db_client_lock", recording_lock)

    def before(conn, cursor, statement, params, context, executemany):
        m = _WRITE.match(statement)
        if m:
            seen.append(("WRITE", m.group(2)))
    event.listen(engine.sync_engine, "before_cursor_execute", before)
    event.listen(engine.sync_engine, "commit", lambda conn: seen.append(("COMMIT",)))

    cid = await _client(factory)
    ops = {}
    for name, coro in (
        ("ingest", lambda: _ingest(factory, index, cid, TEXT_A, datetime(2026, 1, 10, tzinfo=timezone.utc))),
        ("extract", lambda: _extract(factory, index, cid, FakeFactExtractor(script=SCRIPT))),
        ("delete", lambda: _delete(factory, index, cid)),
    ):
        del seen[:]
        await coro()
        ops[name] = list(seen)

    for name, ev in ops.items():
        locks = [i for i, e in enumerate(ev) if e[0] == "LOCK"]
        assert len(locks) == 1 and ev[locks[0]] == ("LOCK", cid), (name, ev)
        writes = [i for i, e in enumerate(ev) if e[0] == "WRITE"]
        assert writes, f"{name}: no write seen -- the check below would be vacuous"
        commit_after = next(i for i, e in enumerate(ev) if e[0] == "COMMIT" and i > locks[0])
        # delete marks 'deleting' (one UPDATE + COMMIT) BEFORE the lock, on purpose (P1 step 1)
        pre = [i for i in writes if i < locks[0]]
        if name == "delete":
            assert [ev[i] for i in pre] == [("WRITE", "memory_clients")], ev
        else:
            assert pre == [], (name, ev)
        assert all(locks[0] < i < commit_after for i in writes if i > locks[0]), (name, ev)
        assert not any(e[0] == "COMMIT" for e in ev[locks[0]:min(w for w in writes if w > locks[0])]), (name, ev)
    tables = {e[1] for e in ops["extract"] if e[0] == "WRITE"}
    assert {"memory_facts", "memory_entities", "memory_fact_entities", "memory_extraction_runs"} <= tables


async def _delete(factory, index, cid):
    async with factory() as db:
        return await svc.delete_client(db, index, cid, "alice")


async def test_extraction_write_order_parents_first(env):
    engine, factory, index = env
    seen = []
    event.listen(engine.sync_engine, "before_cursor_execute",
                 lambda c, cur, st, p, ctx, em: seen.append(m.groups()) if (m := _WRITE.match(st)) else None)
    cid = await _client(factory)
    await _ingest(factory, index, cid, TEXT_A, datetime(2026, 1, 10, tzinfo=timezone.utc))
    await _ingest(factory, index, cid, TEXT_B, datetime(2026, 3, 5, tzinfo=timezone.utc))
    del seen[:]
    rep = await _extract(factory, index, cid, FakeFactExtractor(script=SCRIPT))
    assert rep["links_total"] == 1
    first = {}
    for i, (verb, table) in enumerate(seen):
        first.setdefault((verb.upper(), table), i)
    ins = lambda t: first[("INSERT INTO", t)]
    assert ins("memory_facts") < ins("memory_fact_entities")
    assert ins("memory_entities") < ins("memory_fact_entities")
    assert ins("memory_facts") < ins("memory_links")
    # old links/fact-entities are deleted before old facts
    assert first[("DELETE FROM", "memory_links")] < ins("memory_facts")


# ─── delete vs extraction race (deterministic) ───────────────────────────────
class _GatedExtractor(FakeFactExtractor):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def extract(self, session):
        out = await super().extract(session)
        self.entered.set()
        await self.gate.wait()          # the delete runs while extraction is "remote"
        return out


@pytest.mark.parametrize("delete_completes", [True, False, None])
async def test_extraction_after_tombstone_is_refused(env, delete_completes):
    """None = CONTROL: no delete -> the same extraction writes its facts."""
    engine, factory, index = env
    cid = await _client(factory)
    await _ingest(factory, index, cid, TEXT_A, datetime(2026, 1, 10, tzinfo=timezone.utc))
    ex_ = _GatedExtractor(script=SCRIPT)
    task = asyncio.create_task(_extract(factory, index, cid, ex_))
    await asyncio.wait_for(ex_.entered.wait(), 10)
    refused_before = index.refused_writes
    if delete_completes is True:
        assert svc.all_zero(await _delete(factory, index, cid))
    elif delete_completes is False:
        async with factory() as db:
            await svc.mark_deleting(db, cid, "alice")
    ex_.gate.set()
    if delete_completes is None:
        rep = await asyncio.wait_for(task, 10)
        assert rep["kept"] == 2 and index.refused_writes == refused_before
        n = await _p2_counts(factory, index, cid)
        assert n["memory_facts"] == 2 and n["fact_dir"]          # the instrument sees a write
        return
    expected = svc.ClientNotFound if delete_completes else svc.ClientDeleting
    with pytest.raises(expected):
        await asyncio.wait_for(task, 10)
    # the writer really reached its in-lock check AFTER the tombstone
    assert index.refused_writes == refused_before + 1
    assert await _p2_counts(factory, index, cid) == {**{m.__tablename__: 0 for m in P2_TABLES},
                                                     "fact_dir": False}
