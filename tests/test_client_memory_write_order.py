"""Parent-before-child statement order on every multi-table /memory write.

A second instrument next to SQLite FK enforcement (conftest): it records the SQL the
engine actually emits, so it does not depend on SQLite's FK semantics matching
PostgreSQL's. The NAS smoke test (2026-12-01) hit memory_chunks INSERTed before
memory_sessions: there is no relationship() between the models, so the unit of work
had nothing to order them by.
"""
from __future__ import annotations

import re

from fastapi.testclient import TestClient
from sqlalchemy import event

from app.db.models import UserModel
from app.memory import tokens as tk
from tests._client_memory_fakes import make_app

_STMT = re.compile(r"^\s*(INSERT INTO|DELETE FROM|UPDATE)\s+\"?(\w+)", re.I)


def _recorder(engine):
    seen: list[tuple[str, str]] = []

    def before(conn, cursor, statement, params, context, executemany):
        m = _STMT.match(statement)
        if m:
            seen.append((m.group(1).upper(), m.group(2)))
    event.listen(engine.sync_engine, "before_cursor_execute", before)
    return seen


def _first(seen, verb, table):
    return next(i for i, s in enumerate(seen) if s == (verb, table))


def test_write_paths_emit_parent_rows_first(tmp_path):
    app, ctx = make_app(tmp_path, client_memory_require_token=True)
    with TestClient(app) as c:
        async def setup():
            async with ctx["session_factory"]() as db:
                db.add(UserModel(user_id="alice", display_name="alice"))
                await db.commit()
                return await tk.issue_token(db, "a", "alice")
        token_id, raw = c.portal.call(setup)
        hd = {"Authorization": f"Bearer {raw}"}
        seen = _recorder(ctx["engine"])

        # create_client + grant
        del seen[:]
        cid = c.post("/memory/clients", json={"display_name": "k"}, headers=hd).json()["client_id"]
        assert _first(seen, "INSERT INTO", "memory_clients") < _first(seen, "INSERT INTO", "memory_token_clients"), seen

        # ingest: session before its chunks
        del seen[:]
        r = c.post(f"/memory/clients/{cid}/sessions", headers=hd, json={
            "text": "client: one\nlawyer: two\nclient: three", "source_type": "client_conversation"})
        assert r.status_code == 201, r.text
        assert r.json()["chunk_count"] >= 2                       # several child rows, not one
        assert _first(seen, "INSERT INTO", "memory_sessions") < _first(seen, "INSERT INTO", "memory_chunks"), seen

        # delete: children before parents; the client row is updated, never deleted
        del seen[:]
        assert c.delete(f"/memory/clients/{cid}", headers=hd).status_code == 200
        order = [s for s in seen if s[1].startswith("memory_")]
        assert _first(order, "DELETE FROM", "memory_chunks") < _first(order, "DELETE FROM", "memory_sessions")
        last_delete = max(i for i, s in enumerate(order) if s[0] == "DELETE FROM")
        tombstone = max(i for i, s in enumerate(order) if s == ("UPDATE", "memory_clients"))
        assert last_delete < tombstone, order
        assert ("DELETE FROM", "memory_clients") not in order
        assert ("DELETE FROM", "memory_token_clients") in order
    app.dependency_overrides.clear()
