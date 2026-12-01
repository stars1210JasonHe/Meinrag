"""Check the client-memory advisory lock on a REAL PostgreSQL (the part SQLite tests
cannot show). Run where the app's database is reachable, e.g. inside the API container:

    DATABASE_URL=postgresql+asyncpg://... python scripts/memory_advisory_lock_check.py

Uses app.memory.locking.acquire_db_client_lock -- the function every writer calls --
on one connection, and pg_try_advisory_xact_lock on a second connection as the probe.
Prints only booleans and PASS/FAIL; never the URL, never any data. Exit 0 = all pass.

Checks (each with its control):
  1. writer holds client X  -> probe CANNOT take X          (the lock excludes)
  2. writer holds client X  -> probe CAN take client Y      (control: per client, not global)
  3. writer COMMITs         -> probe CAN take X             (commit releases it)
  4. writer ROLLs BACK      -> probe CAN take X             (rollback releases it)
  5. no writer              -> probe CAN take X             (control: the probe can succeed)
Nothing is written to any table.
"""
from __future__ import annotations

import asyncio
import os
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.memory.locking import acquire_db_client_lock, advisory_key  # noqa: E402

X = "a" * 32
Y = "b" * 32


async def _probe(factory, client_id: str) -> bool:
    async with factory() as s:
        got = (await s.execute(text("SELECT pg_try_advisory_xact_lock(:k)"),
                               {"k": advisory_key(client_id)})).scalar_one()
        await s.rollback()
        return bool(got)


async def main() -> int:
    url = os.environ.get("DATABASE_URL", "")
    if not url.startswith("postgresql"):
        print("FAIL: DATABASE_URL must be a postgresql URL (value not printed)")
        return 2
    engine = create_async_engine(url, pool_size=2, hide_parameters=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    results = {}
    try:
        results["5_control_probe_free"] = await _probe(factory, X) is True
        async with factory() as w:
            took = await acquire_db_client_lock(w, X)
            results["0_writer_took_db_lock"] = took is True
            results["1_same_client_excluded"] = await _probe(factory, X) is False
            results["2_other_client_free"] = await _probe(factory, Y) is True
            await w.commit()
        results["3_released_by_commit"] = await _probe(factory, X) is True
        async with factory() as w:
            await acquire_db_client_lock(w, X)
            await w.rollback()
        results["4_released_by_rollback"] = await _probe(factory, X) is True
    finally:
        await engine.dispose()
    for k in sorted(results):
        print(f"{'PASS' if results[k] else 'FAIL'} {k}")
    ok = all(results.values()) and len(results) == 6
    print("ALL PASS" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
