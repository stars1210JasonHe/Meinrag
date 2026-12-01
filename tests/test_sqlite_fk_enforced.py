"""The conftest FK listener reaches every kind of SQLite engine the tests build.

If any of these fail, FK-ordering bugs (child flushed before parent) pass the suite
and only fail on PostgreSQL.
"""
from __future__ import annotations

import sqlalchemy.exc
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.models import Base
from app.db.session import create_engine_and_session
from tests._client_memory_fakes import make_app


async def _fk_state(async_engine) -> int:
    async with async_engine.connect() as conn:
        return (await conn.execute(text("PRAGMA foreign_keys"))).scalar_one()


def test_sync_engine_enforces_fks(tmp_path):
    eng = create_engine(f"sqlite:///{(tmp_path / 's.db').as_posix()}")
    with eng.connect() as conn:
        assert conn.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
    Base.metadata.create_all(eng)
    # The violation itself must raise, not only the PRAGMA read back 1.
    try:
        with eng.begin() as conn:
            conn.execute(text(
                "INSERT INTO memory_chunks (chunk_id, client_id, session_id, chunk_index, "
                "start_char, end_char, text) VALUES ('c', 'nope', 'nope', 0, 0, 1, 'x')"))
        raised = False
    except sqlalchemy.exc.IntegrityError:
        raised = True
    eng.dispose()
    assert raised, "FK violation was accepted: the PRAGMA is not reaching this engine"


async def test_plain_async_engine_enforces_fks():
    eng = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool,
                              connect_args={"check_same_thread": False})
    assert await _fk_state(eng) == 1
    await eng.dispose()


async def test_production_engine_factory_enforces_fks_in_tests():
    eng, _ = create_engine_and_session("sqlite+aiosqlite://")
    assert await _fk_state(eng) == 1
    await eng.dispose()


def test_make_app_engine_enforces_fks(tmp_path):
    app, ctx = make_app(tmp_path)
    with TestClient(app) as c:
        assert c.portal.call(_fk_state, ctx["engine"]) == 1
    app.dependency_overrides.clear()


async def test_conftest_db_session_enforces_fks(db_session):
    assert (await db_session.execute(text("PRAGMA foreign_keys"))).scalar_one() == 1
