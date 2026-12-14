"""The per-client write lock (design v0.5 §3 "加锁", §4 删除 step 1-2).

client_write_lock(db, index, client_id) is what every client-memory writer holds
(ingest, extraction, delete). It is two locks:

  1. the in-process asyncio.Lock of MemoryIndexManager (P1; one API process);
  2. on PostgreSQL, `SELECT pg_advisory_xact_lock(<key>)` with key = the first 8 bytes
     of sha256(client_id) as a signed 64-bit integer -- the same key in every process.
     It is a TRANSACTION lock: it is released by the COMMIT/ROLLBACK of the
     transaction it was taken in. So it is taken as the FIRST statement inside the
     in-process lock, and the writer must not commit until all of its writes (rows
     AND the index publish) are done.

Never `with_for_update()`: SQLAlchemy silently drops it on SQLite.

WHAT IS TESTED WHERE
  - SQLite (pytest): the advisory statement is a no-op; tests prove the in-process
    lock + the in-lock status check, and (test_client_memory_p2_lock.py) that on a
    'postgresql' dialect the exact statement and key are emitted, first, inside the
    in-process lock. They do NOT prove cross-process exclusion.
  - PostgreSQL (a real server): that two connections taking the lock for one client
    serialise, that different clients do not, and that commit releases it --
    run scripts/memory_advisory_lock_check.py against the real database.
  - Still NOT solved (also for P1): a second WRITER PROCESS (arq worker) would also have
    to reload the client's FAISS index from disk inside this lock, because its LRU
    cache is not invalidated by the API process. P2 extraction runs inside the API
    process, so there is still exactly one writer process.
"""
from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ADVISORY_SQL = "SELECT pg_advisory_xact_lock(:key)"


def advisory_key(client_id: str) -> int:
    """Stable across processes and restarts (unlike hash()): signed 64-bit."""
    return int.from_bytes(hashlib.sha256(client_id.encode("utf-8")).digest()[:8], "big", signed=True)


def dialect_name(db: AsyncSession) -> str:
    return db.get_bind().dialect.name


async def acquire_db_client_lock(db: AsyncSession, client_id: str) -> bool:
    """Take the PostgreSQL advisory transaction lock for this client. Returns True if a
    DB lock was taken, False on a dialect without one (SQLite: no-op)."""
    if dialect_name(db) != "postgresql":
        return False
    await db.execute(text(ADVISORY_SQL), {"key": advisory_key(client_id)})
    return True


@asynccontextmanager
async def client_write_lock(db: AsyncSession, index, client_id: str):
    """In-process lock, then (PostgreSQL) the advisory transaction lock.

    The caller must COMMIT or ROLL BACK before leaving the block: on PostgreSQL that is
    what releases the advisory lock, and leaving with an open transaction would hold it
    until the session closes.
    """
    async with index.lock(client_id):
        await acquire_db_client_lock(db, client_id)
        yield
