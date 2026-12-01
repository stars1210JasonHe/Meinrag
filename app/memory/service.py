"""Client memory operations: owner check, ingest, recall, delete.

OWNER CHECK IS AUXILIARY, NOT THE ISOLATION BOUNDARY. A client is visible only to
its owner_user_id, and "does not exist" / "belongs to someone else" raise the same
ClientNotFound. But the user id comes from the caller-supplied X-User-Id header,
which falls back to settings.default_user ("admin") when absent
(dependencies.get_current_user) -- and production callers come in as that one user.
The boundary is the token layer in front of the API (design §4), which pins the
client via app.dependencies.resolve_client_scope. This check is enforced regardless
of settings.user_isolation.

Write/delete ordering. Every write and the delete re-read the memory_clients row
with SELECT ... FOR UPDATE inside the SAME transaction that writes, and the writes
for one client are serialised in-process by MemoryIndexManager.lock:
  ingest: owner/status check -> chunk -> embed (slow, remote, no lock, no txn)
          -> [lock] FOR UPDATE status check (+ in-process tombstone) -> stage rows
          -> publish index -> commit -> [unlock]
  delete: FOR UPDATE, mark 'deleting', COMMIT (later writes now fail their check)
          -> [lock] (waits for an in-flight write) -> drop index dir + cache
          -> delete rows -> mark 'deleted' (row KEPT as a tombstone) -> commit
          -> count what is left.
There is no task cancellation (FastAPI BackgroundTasks and arq have none); a writer
that embedded before the delete simply fails its write-time check afterwards.

LIMITS:
- On SQLite (tests) FOR UPDATE is a no-op; the in-process lock is the only
  serialisation. On PostgreSQL the row lock also serialises writers in OTHER
  processes against the delete.
- P2 TODO: an arq extraction worker in another process has its own LRU cache of
  per-client indexes, which the API process cannot invalidate; it must take the
  row lock above and reload the index from disk inside it before writing.
- Nothing here logs query or session text (only ids and counts).
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import numpy as np
from langchain_core.embeddings import Embeddings
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import MemoryChunkModel, MemoryClientModel, MemorySessionModel
from app.memory.chunking import split_session
from app.memory.index import MemoryIndexManager, normalise_vectors

logger = logging.getLogger(__name__)

DELETED_NAME = ""   # what a tombstoned client's display_name is scrubbed to


class ClientNotFound(Exception):
    """Unknown or deleted client, or one owned by someone else (indistinguishable)."""


class ClientDeleting(Exception):
    """The client exists, belongs to the caller, and is being deleted."""


class EmptySession(Exception):
    """The session text has no non-whitespace content."""


def new_id() -> str:
    return uuid.uuid4().hex


def embedding_model_name(embeddings: Embeddings, fallback: str) -> str:
    """The model the embeddings object actually uses; the setting only as fallback."""
    m = getattr(embeddings, "model", None)
    return m if isinstance(m, str) and m else fallback


# ─── reads ───────────────────────────────────────────────────────────────────
async def get_owned_client(db: AsyncSession, client_id: str, user_id: str,
                           *, for_update: bool = False) -> MemoryClientModel:
    stmt = (select(MemoryClientModel)
            .where(MemoryClientModel.client_id == client_id,
                   MemoryClientModel.owner_user_id == user_id,
                   MemoryClientModel.status != "deleted")
            .execution_options(populate_existing=True))
    if for_update:
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise ClientNotFound(client_id)
    return row


async def get_active_client(db: AsyncSession, client_id: str, user_id: str) -> MemoryClientModel:
    c = await get_owned_client(db, client_id, user_id)
    if c.status != "active":
        raise ClientDeleting(client_id)
    return c


async def create_client(db: AsyncSession, user_id: str, display_name: str) -> MemoryClientModel:
    c = MemoryClientModel(client_id=new_id(), display_name=display_name,
                          owner_user_id=user_id, status="active")
    db.add(c)
    await db.flush()
    return c


async def list_clients(db: AsyncSession, user_id: str) -> list[MemoryClientModel]:
    return list((await db.execute(
        select(MemoryClientModel)
        .where(MemoryClientModel.owner_user_id == user_id,
               MemoryClientModel.status != "deleted")
        .order_by(MemoryClientModel.created_at)
    )).scalars())


async def session_chunk_counts(db: AsyncSession, client_id: str) -> dict[str, int]:
    rows = await db.execute(
        select(MemoryChunkModel.session_id, func.count())
        .where(MemoryChunkModel.client_id == client_id)
        .group_by(MemoryChunkModel.session_id))
    return {sid: n for sid, n in rows}


async def list_sessions(db: AsyncSession, client_id: str) -> list[MemorySessionModel]:
    return list((await db.execute(
        select(MemorySessionModel)
        .where(MemorySessionModel.client_id == client_id)
        .order_by(MemorySessionModel.occurred_at, MemorySessionModel.created_at)
    )).scalars())


async def get_session(db: AsyncSession, client_id: str, session_id: str) -> MemorySessionModel | None:
    return (await db.execute(
        select(MemorySessionModel).where(
            MemorySessionModel.client_id == client_id,
            MemorySessionModel.session_id == session_id,
        ))).scalar_one_or_none()


# ─── ingest ──────────────────────────────────────────────────────────────────
async def ingest_session(
    db: AsyncSession,
    index: MemoryIndexManager,
    embeddings: Embeddings,
    *,
    embedding_model: str,
    client_id: str,
    user_id: str,
    text: str,
    occurred_at: datetime | None,
    source: str | None,
    chunk_size: int,
    chunk_overlap: int,
    _before_write: Callable[[], Awaitable[None]] | None = None,
) -> tuple[MemorySessionModel, int]:
    """Store one verbatim session, index its chunks. Returns (session, chunk_count).

    `_before_write` is a test barrier: awaited after embedding, immediately before
    the write-time check, so a race test can hold the writer there deterministically.
    """
    await get_active_client(db, client_id, user_id)
    chunks = split_session(text, chunk_size, chunk_overlap)
    if not chunks:
        raise EmptySession()
    # End the read transaction before the slow remote call, so no DB transaction
    # (and no SQLite lock) is held while embedding.
    await db.commit()

    vectors = normalise_vectors(await embeddings.aembed_documents([c.text for c in chunks]))
    if _before_write is not None:
        await _before_write()

    async with index.lock(client_id):
        # WRITE-TIME CHECK, in the write's own transaction, row locked. A delete may
        # have begun ('deleting') or finished ('deleted') since the first check.
        status = (await db.execute(
            select(MemoryClientModel.status)
            .where(MemoryClientModel.client_id == client_id,
                   MemoryClientModel.owner_user_id == user_id)
            .with_for_update()
        )).scalar_one_or_none()
        if status != "active" or index.is_tombstoned(client_id):
            index.refused_writes += 1
            logger.warning("memory write refused for client %s: status=%s tombstoned=%s",
                           client_id, status, index.is_tombstoned(client_id))
            await db.rollback()
            if status in (None, "deleted"):
                raise ClientNotFound(client_id)
            raise ClientDeleting(client_id)

        old = index.load(client_id, embedding_model)
        base = old or index.new_index(embedding_model, int(vectors.shape[1]))

        session = MemorySessionModel(
            session_id=new_id(), client_id=client_id,
            occurred_at=occurred_at or datetime.now(timezone.utc),
            source=source, text=text,
        )
        db.add(session)
        rows = []
        for i, c in enumerate(chunks):
            cid = new_id()
            db.add(MemoryChunkModel(
                chunk_id=cid, client_id=client_id, session_id=session.session_id,
                chunk_index=i, start_char=c.start, end_char=c.end,
                speaker=c.speaker, text=c.text,
            ))
            rows.append({"chunk_id": cid, "session_id": session.session_id, "text": c.text})
        await db.flush()

        new = base.with_added(rows, vectors)
        index.publish(client_id, new)
        try:
            await db.commit()
        except Exception:
            # The index now holds chunks the DB does not: put the previous state back.
            logger.exception("memory ingest commit failed for client %s; rolling back index",
                             client_id)
            await db.rollback()
            index.publish(client_id, old)
            raise
    return session, len(chunks)


# ─── recall ──────────────────────────────────────────────────────────────────
def rerank(query: str, hits: list[dict]) -> list[dict]:
    """Seam for a later reranker. P1: identity -- no hosted rerank (it would send the
    client's verbatim words to a third party; that is a D1-level decision)."""
    return hits


def rrf_fuse(vector_hits, bm25_hits, rrf_k: int) -> list[dict]:
    """Reciprocal rank fusion of two ranked lists of (row, score)."""
    fused: dict[str, dict] = {}
    for arm, hits in (("vector", vector_hits), ("bm25", bm25_hits)):
        for rank, (row, score) in enumerate(hits, start=1):
            h = fused.setdefault(row["chunk_id"], {
                "chunk_id": row["chunk_id"], "session_id": row["session_id"], "score": 0.0,
                "vector_rank": None, "vector_score": None, "bm25_rank": None, "bm25_score": None,
            })
            h["score"] += 1.0 / (rrf_k + rank)
            h[f"{arm}_rank"] = rank
            h[f"{arm}_score"] = float(score)
    return sorted(fused.values(), key=lambda h: h["score"], reverse=True)


async def recall(
    db: AsyncSession,
    index: MemoryIndexManager,
    embeddings: Embeddings,
    *,
    embedding_model: str,
    client_id: str,
    query: str,
    k: int,
    fetch_k: int,
    rrf_k: int,
) -> list[dict]:
    """Vector + BM25 over this client's chunks only, fused by RRF.

    Self-contained on purpose: it does NOT call app.services.retrieval
    (retrieve_and_rank's BM25 cache is keyed only by tokenizer + doc_ids, so a client
    store passed through it would be served to the next unscoped /query), and there is
    no LLM, no query expansion, no web search and no hosted rerank.
    """
    ci = index.load(client_id, embedding_model)
    if ci is None or not ci.rows:
        return []
    qvec = normalise_vectors([await embeddings.aembed_query(query)])[0]
    # A vector hit with no positive similarity carries no signal; dropping it is what
    # lets a query that matches nothing come back empty instead of k arbitrary chunks.
    vec_hits = [(r, s) for r, s in ci.vector_search(np.asarray(qvec), fetch_k) if s > 0.0]
    bm_hits = ci.bm25_search(query, fetch_k)
    hits = rerank(query, rrf_fuse(vec_hits, bm_hits, rrf_k))[:k]
    if not hits:
        return []

    ids = [h["chunk_id"] for h in hits]
    # The DB, not the index file, is the source of the returned text -- and the
    # client_id filter here is a second, independent check on which client's rows.
    rows = (await db.execute(
        select(MemoryChunkModel, MemorySessionModel.occurred_at, MemorySessionModel.source)
        .join(MemorySessionModel, MemorySessionModel.session_id == MemoryChunkModel.session_id)
        .where(MemoryChunkModel.client_id == client_id,
               MemorySessionModel.client_id == client_id,
               MemoryChunkModel.chunk_id.in_(ids))
    )).all()
    by_id = {c.chunk_id: (c, occ, src) for c, occ, src in rows}
    missing = [i for i in ids if i not in by_id]
    if missing:
        logger.warning("memory recall: %d indexed chunk(s) of client %s have no DB row "
                       "(index ahead of DB after an interrupted ingest?)", len(missing), client_id)
    out = []
    for h in hits:
        if h["chunk_id"] not in by_id:
            continue
        c, occ, src = by_id[h["chunk_id"]]
        out.append({
            **h,
            "chunk_index": c.chunk_index, "start_char": c.start_char, "end_char": c.end_char,
            "speaker": c.speaker, "text": c.text, "occurred_at": occ, "source": src,
        })
    return out


# ─── delete ──────────────────────────────────────────────────────────────────
async def mark_deleting(db: AsyncSession, client_id: str, user_id: str) -> None:
    """Step 1 of a delete: the 'deleting' status, committed before anything is removed.
    Accepts a client already 'deleting' (resuming an interrupted delete)."""
    client = await get_owned_client(db, client_id, user_id, for_update=True)
    if client.status != "deleting":
        client.status = "deleting"
    await db.commit()


async def remaining(db: AsyncSession, index: MemoryIndexManager, client_id: str) -> dict:
    """What is left of a client. After a complete delete every value is 0/False.

    memory_clients_live counts the client's row unless it is the scrubbed tombstone
    ('deleted' with an empty display_name), which is kept on purpose.
    """
    async def _count(model, *extra):
        return (await db.execute(
            select(func.count()).select_from(model).where(model.client_id == client_id, *extra)
        )).scalar_one()
    return {
        "memory_clients_live": await _count(
            MemoryClientModel,
            (MemoryClientModel.status != "deleted") | (MemoryClientModel.display_name != DELETED_NAME)),
        "memory_sessions": await _count(MemorySessionModel),
        "memory_chunks": await _count(MemoryChunkModel),
        "index_dir_exists": index.client_dir(client_id).exists(),
        "cache_entries": int(client_id in index.cached_client_ids()),
    }


def all_zero(rem: dict) -> bool:
    return not any(rem.values())


async def delete_client(
    db: AsyncSession, index: MemoryIndexManager, client_id: str, user_id: str,
) -> dict:
    """'deleting' first, then index dir + cache + rows, then the 'deleted' tombstone.
    Resumable: a client left 'deleting' by an interrupted delete is finished.
    Returns what remains (all zero on success)."""
    await mark_deleting(db, client_id, user_id)
    async with index.lock(client_id):
        await get_owned_client(db, client_id, user_id, for_update=True)
        index.drop_client(client_id)
        for model in (MemoryChunkModel, MemorySessionModel):
            await db.execute(delete(model).where(model.client_id == client_id))
        await db.execute(
            update(MemoryClientModel)
            .where(MemoryClientModel.client_id == client_id)
            .values(status="deleted", display_name=DELETED_NAME))
        await db.commit()
    return await remaining(db, index, client_id)
