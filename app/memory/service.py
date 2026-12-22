"""Client memory operations: owner check, ingest, recall, delete.

OWNER CHECK IS AUXILIARY, NOT THE ISOLATION BOUNDARY. A client is visible only to
its owner_user_id, and "does not exist" / "belongs to someone else" raise the same
ClientNotFound. But the user id comes from the caller-supplied X-User-Id header,
which falls back to settings.default_user ("admin") when absent
(dependencies.get_current_user) -- and production callers come in as that one user.
The boundary is the token layer in front of the API (design §4), which pins the
client via app.dependencies.resolve_client_scope. This check is enforced regardless
of settings.user_isolation.

Write/delete ordering. ONE per-client in-process lock (MemoryIndexManager.lock, an
asyncio.Lock keyed by client_id) is taken by BOTH ingest and delete. Everything that
changes a client's state happens inside it:
  ingest: owner/status check -> chunk -> embed (slow, remote; outside the lock)
          -> [lock] re-read status == 'active' from the DB (+ in-process tombstone)
          -> write rows -> rebuild FAISS + BM25 and save the index -> commit -> [unlock]
  delete: mark 'deleting' and COMMIT (new writes now fail their first check)
          -> [lock] (waits for an in-flight write to finish) -> drop index dir + cache
          -> delete rows -> mark 'deleted' (row KEPT as a tombstone) -> commit
          -> [unlock] -> count what is left.
There is no task cancellation (FastAPI BackgroundTasks and arq have none); a writer
that embedded before the delete fails its in-lock status check afterwards.

LIMITS -- NOT cross-process safe:
- P2: every writer (ingest, extraction, delete) holds app.memory.locking.client_write_lock:
  the in-process lock PLUS, on PostgreSQL, pg_advisory_xact_lock on a hash of client_id,
  taken as the first statement of the write transaction (released by its commit).
  SQLite has no equivalent (no-op there) and with_for_update() is silently dropped on
  SQLite, so the cross-process half is only provable on a real PostgreSQL
  (scripts/memory_advisory_lock_check.py).
- Still one writer PROCESS: extraction runs inside the API process. A second writer
  process (arq) would also have to reload the client's index from disk inside the lock
  (its LRU cache is not invalidated by the API process).
- The DB status check inside the lock stays: it is what a cross-process lock will
  rely on.
- Nothing here logs query or session text (only ids and counts). An unexpected
  failure (DB error, embedding provider error) is logged as its exception CLASS plus
  ids -- never str(exc) and never a traceback: a DB exception message carries the
  bound parameters (= verbatim text) unless the engine hides them, and a provider
  error may quote its input. See log_failure(); the router maps these to a generic
  500/502 so nothing reaches the global handler's logger.exception either.
- DELETE IS LOGICAL, NOT FORENSIC (not fixed in P1). After a 'deleted' response the
  rows are gone from the live tables and the index files are unlinked, but the
  verbatim text can still exist in PostgreSQL dead tuples until VACUUM reclaims the
  pages, in WAL segments until they are recycled/archived, in DB backups and NAS
  snapshots until their retention expires, and in freed disk blocks. A delete
  guarantee stronger than "not reachable through the application" needs a retention
  policy for all of these.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import numpy as np
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    MEMORY_SOURCE_TYPES, MemoryChunkModel, MemoryClientModel, MemoryEntityModel,
    MemoryExtractionRunModel, MemoryFactEntityModel, MemoryFactModel, MemoryLinkModel,
    MemoryLinkRunModel, MemorySessionModel, MemoryTokenClientModel,
)
from app.memory.chunking import split_session
from app.memory.embeddings import MemoryEmbedder, MemoryEmbeddingUnavailable
from app.memory.index import MemoryIndexManager, normalise_vectors
from app.memory.locking import client_write_lock

logger = logging.getLogger(__name__)

DELETED_NAME = ""   # what a tombstoned client's display_name is scrubbed to
FULL_TEXT_SEPARATOR = "\n\n"


class ClientNotFound(Exception):
    """Unknown or deleted client, or one owned by someone else (indistinguishable)."""


class ClientDeleting(Exception):
    """The client exists, belongs to the caller, and is being deleted."""


class EmptySession(Exception):
    """The session text has no non-whitespace content."""


class InvalidSourceType(ValueError):
    """source_type is not one of MEMORY_SOURCE_TYPES."""


class EmbeddingFailed(Exception):
    """The embedding provider raised. Carries only the original exception's class
    name: its message may quote the client's text."""


def log_failure(what: str, exc: BaseException, **ids: str) -> None:
    """The ONLY way this package logs an unexpected exception: class name + ids.

    Never str(exc), never exc_info -- a SQLAlchemy error's message includes the
    statement's bound parameters, and an embedding provider's may include its input.
    """
    id_part = " ".join(f"{k}={v}" for k, v in ids.items())
    logger.error("memory %s failed: %s %s", what, type(exc).__name__, id_part)


async def _embed_documents(embedder: MemoryEmbedder, texts: list[str]):
    try:
        return await embedder.embeddings.aembed_documents(texts)
    except MemoryEmbeddingUnavailable:
        raise                       # our own message, no client text in it
    except Exception as e:
        raise EmbeddingFailed(type(e).__name__) from None


async def _embed_query(embedder: MemoryEmbedder, text: str):
    try:
        return await embedder.embeddings.aembed_query(text)
    except MemoryEmbeddingUnavailable:
        raise
    except Exception as e:
        raise EmbeddingFailed(type(e).__name__) from None


def new_id() -> str:
    return uuid.uuid4().hex


# ─── reads ───────────────────────────────────────────────────────────────────
async def get_owned_client(db: AsyncSession, client_id: str, user_id: str) -> MemoryClientModel:
    stmt = (select(MemoryClientModel)
            .where(MemoryClientModel.client_id == client_id,
                   MemoryClientModel.owner_user_id == user_id,
                   MemoryClientModel.status != "deleted")
            .execution_options(populate_existing=True))
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise ClientNotFound(client_id)
    return row


async def get_active_client(db: AsyncSession, client_id: str, user_id: str) -> MemoryClientModel:
    c = await get_owned_client(db, client_id, user_id)
    if c.status != "active":
        raise ClientDeleting(client_id)
    return c


async def create_client(db: AsyncSession, user_id: str, display_name: str,
                        token_id: str | None = None) -> MemoryClientModel:
    """Create a client; with a token, grant it to that token in the SAME transaction
    (the caller commits once), so a client never exists unreachable by its creator."""
    c = MemoryClientModel(client_id=new_id(), display_name=display_name,
                          owner_user_id=user_id, status="active")
    db.add(c)
    await db.flush()
    if token_id is not None:
        db.add(MemoryTokenClientModel(token_id=token_id, client_id=c.client_id))
        await db.flush()
    return c


async def list_clients(db: AsyncSession, user_id: str,
                       token_id: str | None = None) -> list[MemoryClientModel]:
    """The caller's live clients; with a token, only the clients granted to it."""
    stmt = (select(MemoryClientModel)
            .where(MemoryClientModel.owner_user_id == user_id,
                   MemoryClientModel.status != "deleted")
            .order_by(MemoryClientModel.created_at))
    if token_id is not None:
        stmt = stmt.join(MemoryTokenClientModel,
                         MemoryTokenClientModel.client_id == MemoryClientModel.client_id
                         ).where(MemoryTokenClientModel.token_id == token_id)
    return list((await db.execute(stmt)).scalars())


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


async def full_text(db: AsyncSession, client_id: str) -> dict:
    """Every session of the client, verbatim, in occurred_at order -- the evaluation's
    "whole context" control arm. Each session is preceded by a one-line header; the
    returned offsets locate each session's verbatim text inside the concatenation
    (text[start_char:end_char] == session.text)."""
    sessions = await list_sessions(db, client_id)
    parts: list[str] = []
    bounds: list[dict] = []
    pos = 0
    for n, s in enumerate(sessions, 1):
        if n > 1:
            parts.append(FULL_TEXT_SEPARATOR)
            pos += len(FULL_TEXT_SEPARATOR)
        header = (f"=== session {n}/{len(sessions)} | occurred_at {s.occurred_at.isoformat()}"
                  f" | {s.source_type} | source {s.source or '-'} ===\n")
        parts.append(header)
        pos += len(header)
        bounds.append({"session_id": s.session_id, "occurred_at": s.occurred_at,
                       "source": s.source, "source_type": s.source_type,
                       "start_char": pos, "end_char": pos + len(s.text)})
        parts.append(s.text)
        pos += len(s.text)
    text = "".join(parts)
    return {"client_id": client_id, "session_count": len(sessions), "total_chars": len(text),
            "verbatim_chars": sum(len(s.text) for s in sessions), "sessions": bounds, "text": text}


# ─── ingest ──────────────────────────────────────────────────────────────────
async def ingest_session(
    db: AsyncSession,
    index: MemoryIndexManager,
    embedder: MemoryEmbedder,
    *,
    client_id: str,
    user_id: str,
    text: str,
    source_type: str,
    occurred_at: datetime | None,
    source: str | None,
    chunk_size: int,
    chunk_overlap: int,
    _before_write: Callable[[], Awaitable[None]] | None = None,
    _inside_lock: Callable[[], Awaitable[None]] | None = None,
) -> tuple[MemorySessionModel, int]:
    """Store one verbatim session, index its chunks. Returns (session, chunk_count).

    Test barriers (never passed by the router):
      _before_write -- awaited after embedding, before taking the lock;
      _inside_lock  -- awaited inside the lock, after the status check, before writing.
    """
    if source_type not in MEMORY_SOURCE_TYPES:
        raise InvalidSourceType(source_type)
    await get_active_client(db, client_id, user_id)
    chunks = split_session(text, chunk_size, chunk_overlap)
    if not chunks:
        raise EmptySession()
    # Fail on an embedding provider/model mismatch BEFORE paying for the embedding call
    # (re-checked inside the lock below).
    index.load(client_id, embedder.provider, embedder.model)
    # End the read transaction before the slow remote call, so no DB transaction
    # (and no SQLite lock) is held while embedding.
    await db.commit()

    vectors = normalise_vectors(await _embed_documents(embedder, [c.text for c in chunks]))
    if _before_write is not None:
        await _before_write()

    async with client_write_lock(db, index, client_id):
        # WRITE-TIME CHECK, inside the lock. A delete may have begun ('deleting') or
        # finished ('deleted') since the first check.
        status = (await db.execute(
            select(MemoryClientModel.status)
            .where(MemoryClientModel.client_id == client_id,
                   MemoryClientModel.owner_user_id == user_id)
        )).scalar_one_or_none()
        if status != "active" or index.is_tombstoned(client_id):
            index.refused_writes += 1
            logger.warning("memory write refused for client %s: status=%s tombstoned=%s",
                           client_id, status, index.is_tombstoned(client_id))
            await db.rollback()
            if status in (None, "deleted"):
                raise ClientNotFound(client_id)
            raise ClientDeleting(client_id)
        if _inside_lock is not None:
            await _inside_lock()

        old = index.load(client_id, embedder.provider, embedder.model)
        base = old or index.new_index(embedder.provider, embedder.model, int(vectors.shape[1]))

        session = MemorySessionModel(
            session_id=new_id(), client_id=client_id,
            occurred_at=occurred_at or datetime.now(timezone.utc),
            source=source, source_type=source_type, text=text,
        )
        db.add(session)
        # Flush the parent BEFORE adding its chunks. There is no relationship() between
        # the two models, so the unit of work has no dependency to order the INSERTs by
        # and may emit memory_chunks first -> FK violation on PostgreSQL
        # (memory_chunks_session_id_fkey; found by the NAS smoke test 2026-12-01).
        await db.flush()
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
        except Exception as e:
            # The index now holds chunks the DB does not: put the previous state back.
            log_failure("ingest commit (index rolled back)", e,
                        client_id=client_id, session_id=session.session_id)
            await db.rollback()
            index.publish(client_id, old)
            raise
    return session, len(chunks)


# ─── recall ──────────────────────────────────────────────────────────────────
def rerank(query: str, hits: list[dict], provider: str = "none") -> list[dict]:
    """Seam for a later reranker, selected by CLIENT_MEMORY_RERANK_PROVIDER.

    P1 implements only "none" (identity). Deliberately NOT app.rag.chain's
    _get_reranker/_rerank_results: their provider comes from the app-wide
    RERANK_PROVIDER(_OVERRIDE) (config.py _apply_rerank_provider_override), which in
    production is a hosted service -- client words would go to it. Settings refuses any
    other value at startup; the raise below is the backstop.
    """
    if provider != "none":
        raise NotImplementedError(f"client memory rerank provider {provider!r}")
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
    embedder: MemoryEmbedder,
    *,
    client_id: str,
    query: str,
    k: int,
    fetch_k: int,
    rrf_k: int,
    rerank_provider: str = "none",
    query_vector: np.ndarray | None = None,
) -> list[dict]:
    """Vector + BM25 over this client's chunks only, fused by RRF.

    query_vector: an already-normalised embedding of `query` (arm C embeds once and
    reuses it for the fact index); None = embed here.

    Self-contained on purpose: it does NOT call app.services.retrieval
    (retrieve_and_rank's BM25 cache is keyed only by tokenizer + doc_ids, so a client
    store passed through it would be served to the next unscoped /query), and there is
    no LLM, no query expansion, no web search and no hosted rerank.
    """
    ci = index.load(client_id, embedder.provider, embedder.model)
    if ci is None or not ci.rows:
        return []
    qvec = (query_vector if query_vector is not None
            else normalise_vectors([await _embed_query(embedder, query)])[0])
    # A vector hit with no positive similarity carries no signal; dropping it is what
    # lets a query that matches nothing come back empty instead of k arbitrary chunks.
    vec_hits = [(r, s) for r, s in ci.vector_search(np.asarray(qvec), fetch_k) if s > 0.0]
    bm_hits = ci.bm25_search(query, fetch_k)
    hits = rerank(query, rrf_fuse(vec_hits, bm_hits, rrf_k), rerank_provider)[:k]
    if not hits:
        return []

    ids = [h["chunk_id"] for h in hits]
    # The DB, not the index file, is the source of the returned text -- and the
    # client_id filter here is a second, independent check on which client's rows.
    rows = (await db.execute(
        select(MemoryChunkModel, MemorySessionModel.occurred_at, MemorySessionModel.source,
               MemorySessionModel.source_type)
        .join(MemorySessionModel, MemorySessionModel.session_id == MemoryChunkModel.session_id)
        .where(MemoryChunkModel.client_id == client_id,
               MemorySessionModel.client_id == client_id,
               MemoryChunkModel.chunk_id.in_(ids))
    )).all()
    by_id = {c.chunk_id: (c, occ, src, st) for c, occ, src, st in rows}
    missing = [i for i in ids if i not in by_id]
    if missing:
        logger.warning("memory recall: %d indexed chunk(s) of client %s have no DB row "
                       "(index ahead of DB after an interrupted ingest?)", len(missing), client_id)
    out = []
    for h in hits:
        if h["chunk_id"] not in by_id:
            continue
        c, occ, src, st = by_id[h["chunk_id"]]
        out.append({
            **h,
            "chunk_index": c.chunk_index, "start_char": c.start_char, "end_char": c.end_char,
            "speaker": c.speaker, "text": c.text, "occurred_at": occ, "source": src,
            "source_type": st,
        })
    return out


# ─── delete ──────────────────────────────────────────────────────────────────
async def mark_deleting(db: AsyncSession, client_id: str, user_id: str) -> None:
    """Step 1 of a delete: the 'deleting' status, committed before anything is removed.
    Accepts a client already 'deleting' (resuming an interrupted delete)."""
    client = await get_owned_client(db, client_id, user_id)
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
        "memory_token_clients": await _count(MemoryTokenClientModel),
        # P2 (design §4: facts, entities, links and the fact index go too)
        "memory_facts": await _count(MemoryFactModel),
        "memory_entities": await _count(MemoryEntityModel),
        "memory_fact_entities": await _count(MemoryFactEntityModel),
        "memory_links": await _count(MemoryLinkModel),
        "memory_link_runs": await _count(MemoryLinkRunModel),
        "memory_extraction_runs": await _count(MemoryExtractionRunModel),
        "index_dir_exists": index.client_dir(client_id).exists(),
        "fact_index_dir_exists": index.base_dir(client_id, "facts").exists(),
        "cache_entries": sum(1 for k in index.cached_keys()
                             if k == client_id or k.startswith(client_id + "/")),
    }


def all_zero(rem: dict) -> bool:
    return not any(rem.values())


# Every table holding a client's data, children first. remaining() counts each of them.
DELETE_ORDER = (
    MemoryLinkRunModel, MemoryLinkModel, MemoryFactEntityModel, MemoryFactModel, MemoryEntityModel,
    MemoryExtractionRunModel, MemoryChunkModel, MemorySessionModel, MemoryTokenClientModel,
)


async def delete_client(
    db: AsyncSession, index: MemoryIndexManager, client_id: str, user_id: str,
) -> dict:
    """'deleting' first, then index dir + cache + rows, then the 'deleted' tombstone.
    Resumable: a client left 'deleting' by an interrupted delete is finished.
    Returns what remains (all zero on success).

    NOTE (P1 limit, see module docstring): "all zero" is measured on the live tables
    and the index dir. PostgreSQL dead tuples, WAL, DB backups and NAS snapshots may
    still hold the verbatim text until VACUUM / WAL recycling / backup retention.
    """
    await mark_deleting(db, client_id, user_id)
    async with client_write_lock(db, index, client_id):
        await get_owned_client(db, client_id, user_id)
        index.drop_client(client_id)        # chunk AND fact index (whole client dir)
        # Children before parents (FK order). Grants go in the same transaction: a
        # 'deleted' client is reachable by no token. The P2 tables are deleted
        # explicitly: the client row is KEPT (tombstone), so its ON DELETE CASCADE
        # never fires for entities / links / runs.
        for model in DELETE_ORDER:
            await db.execute(delete(model).where(model.client_id == client_id))
        await db.execute(
            update(MemoryClientModel)
            .where(MemoryClientModel.client_id == client_id)
            .values(status="deleted", display_name=DELETED_NAME))
        await db.commit()
    return await remaining(db, index, client_id)
