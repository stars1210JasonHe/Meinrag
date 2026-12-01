"""Client memory: verbatim text must never reach a log line or stdout/stderr.

One run drives ingest + recall with a unique marker through every failure path that
can carry text -- a real DB error (SQLite trigger), a commit-time DB error, and an
embedding provider error on ingest and on recall -- with the engine's SQL echo ON.

  fixed       hide_parameters=True + error mapping as shipped -> marker in NO log
  no_hide     CONTROL: hide_parameters=False                  -> marker MUST appear
  no_mapping  CONTROL: mapping replaced by the pre-fix code   -> marker MUST appear

The two controls show the instrument can see a leak, and that each fix is needed.
The marker is ASCII on purpose: a GBK console would mangle CJK text and turn a
leak into a false "not found".
"""
from __future__ import annotations

import logging

import pytest
import sqlalchemy.exc
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import create_engine_and_session
from tests._client_memory_fakes import h, make_app

MARK = "LEAKMARK7Q3Z"
CONFIGS = ["fixed", "no_hide", "no_mapping"]


def _session(tag: str) -> dict:
    return {"text": f"client: {MARK} {tag} the settlement figure\nlawyer: noted\n",
            "source_type": "client_conversation", "source": tag}


def _disable_mapping(monkeypatch):
    """Put back what the code did before the fix."""
    import app.routers.memory as router_mod
    from app.memory import service as svc

    def leaky_unexpected(exc, route_name, client_id):
        raise exc                       # -> app's global handler: logger.exception

    def leaky_log_failure(what, exc, **ids):
        svc.logger.exception("memory %s failed: %s", what, exc)

    async def raw_docs(embedder, texts):
        return await embedder.embeddings.aembed_documents(texts)

    async def raw_query(embedder, text):
        return await embedder.embeddings.aembed_query(text)

    monkeypatch.setattr(router_mod, "_unexpected", leaky_unexpected)
    monkeypatch.setattr(svc, "log_failure", leaky_log_failure)
    monkeypatch.setattr(svc, "_embed_documents", raw_docs)
    monkeypatch.setattr(svc, "_embed_query", raw_query)


def _arm_failures(monkeypatch, ctx, client):
    """Text-carrying failures, each triggered by a tag in the text."""
    emb = ctx["embeddings"]
    real_docs, real_query = emb.aembed_documents, emb.aembed_query
    armed: dict = {}

    async def docs(texts):
        hit = [t for t in texts if "COMMITFAIL" in t]
        if hit:
            armed["commit"] = hit[0]    # the next commit is this ingest's write commit
        if any("EMBFAIL" in t for t in texts):
            raise RuntimeError(f"provider rejected input: {texts[0][:60]!r}")
        return await real_docs(texts)

    async def query(text):
        if "EMBFAIL" in text:
            raise RuntimeError(f"provider rejected query: {text!r}")
        return await real_query(text)
    monkeypatch.setattr(emb, "aembed_documents", docs)
    monkeypatch.setattr(emb, "aembed_query", query)

    # (a1) a REAL driver error with parameters: the chunk INSERT is aborted.
    async def trigger():
        async with ctx["engine"].begin() as conn:
            await conn.exec_driver_sql(
                "CREATE TRIGGER memleak_boom BEFORE INSERT ON memory_chunks "
                "WHEN NEW.text LIKE '%DBFAIL%' BEGIN SELECT RAISE(ABORT, 'forced'); END")
    client.portal.call(trigger)     # on the app's own loop: the StaticPool connection lives there

    # (a2) the write COMMIT fails (e.g. a deferred constraint on PostgreSQL). The error
    # is built the way SQLAlchemy builds one, parameters included.
    real_commit = AsyncSession.commit

    async def commit(self):
        # (Armed from the embedding call: the session's identity map is weak-referencing,
        # so the flushed chunk objects cannot be found from here.)
        text = armed.pop("commit", None)
        if text is not None:
            armed["fired"] = True
            raise sqlalchemy.exc.IntegrityError(
                "INSERT INTO memory_chunks (text) VALUES (?)", {"text": text},
                Exception("forced commit failure"))
        return await real_commit(self)
    monkeypatch.setattr(AsyncSession, "commit", commit)
    return armed


@pytest.mark.parametrize("config", CONFIGS)
def test_client_text_never_reaches_logs_or_console(tmp_path, monkeypatch, caplog, capfd, config):
    # Start every config from the driver logger's default level: the engine factory
    # sets it process-wide, and an earlier test must not do this config's work.
    monkeypatch.setattr(logging.getLogger("aiosqlite"), "level", logging.NOTSET)
    caplog.set_level(logging.DEBUG)
    engine, _ = create_engine_and_session(
        "sqlite+aiosqlite://", echo=True, hide_parameters=(config != "no_hide"))
    app, ctx = make_app(tmp_path, db_engine=engine)
    if config == "no_mapping":
        _disable_mapping(monkeypatch)

    with TestClient(app, raise_server_exceptions=False) as c:
        armed = _arm_failures(monkeypatch, ctx, c)
        cid = c.post("/memory/clients", json={"display_name": "x"}, headers=h("alice")).json()["client_id"]
        sessions = f"/memory/clients/{cid}/sessions"
        recall = f"/memory/clients/{cid}/recall"
        status = {
            "ingest_ok": c.post(sessions, json=_session("OK"), headers=h("alice")).status_code,
            "recall_ok": c.post(recall, json={"query": f"{MARK} settlement"}, headers=h("alice")).status_code,
            "db_error": c.post(sessions, json=_session("DBFAIL"), headers=h("alice")).status_code,
            "commit_error": c.post(sessions, json=_session("COMMITFAIL"), headers=h("alice")).status_code,
            "embed_error_ingest": c.post(sessions, json=_session("EMBFAIL"), headers=h("alice")).status_code,
            "embed_error_recall": c.post(recall, json={"query": f"{MARK} EMBFAIL"},
                                         headers=h("alice")).status_code,
        }
        bodies = c.get(sessions, headers=h("alice")).json()
    app.dependency_overrides.clear()
    out, err = capfd.readouterr()

    # The instrument is live in THIS run: echo lines and failure lines were captured.
    assert any(r.name.startswith("sqlalchemy.engine") and "INSERT INTO memory_chunks" in r.getMessage()
               for r in caplog.records), "SQL echo not captured -- the check below would be blind"
    assert status["ingest_ok"] == 201 and status["recall_ok"] == 200
    assert armed.get("fired"), "the commit failure was never injected"
    assert [b["source"] for b in bodies] == ["OK"], "a failed ingest left a session behind"

    where = [name for name, text in (("caplog", caplog.text), ("stdout", out), ("stderr", err))
             if MARK in text]
    where += [f"record:{r.name}" for r in caplog.records
              if MARK in r.getMessage() or (r.exc_text and MARK in r.exc_text)]

    if config == "fixed":
        assert where == [], f"client text leaked into: {where}"
        assert logging.getLogger("aiosqlite").level == logging.INFO
        assert status["db_error"] == 500 and status["commit_error"] == 500
        assert status["embed_error_ingest"] == 502 and status["embed_error_recall"] == 502
        assert "[SQL parameters hidden due to hide_parameters=True]" in caplog.text
        failures = [r.getMessage() for r in caplog.records if r.getMessage().startswith("memory ")
                    and " failed: " in r.getMessage()]
        assert any("IntegrityError" in m and cid in m for m in failures), failures
        assert any("EmbeddingFailed" in m for m in failures), failures
    elif config == "no_hide":
        # CONTROL: parameters shown -> the SQL echo itself carries the text.
        assert any(w.startswith("record:sqlalchemy.engine") for w in where), where
    else:
        # CONTROL: pre-fix error handling -> the app's global handler and the
        # service's commit-failure log carry the text (exception message/traceback).
        assert "record:meinrag" in where and "record:app.memory.service" in where, where
    print(f"LEAK-EVIDENCE {config}: " + ", ".join(
        f"{w}x{where.count(w)}" for w in sorted(set(where))) if where else f"LEAK-EVIDENCE {config}: none")


@pytest.mark.parametrize("payload", [
    ("sessions", {"text": "client: a\x00b\nlawyer: ok", "source_type": "client_conversation"}),
    ("sessions", {"text": "client: ok\nlawyer: ok", "source": "s\x00", "source_type": "manual_note"}),
    ("recall", {"query": "a\x00b"}),
])
def test_nul_is_rejected_at_validation(tmp_path, payload):
    app, ctx = make_app(tmp_path)
    with TestClient(app) as c:
        cid = c.post("/memory/clients", json={"display_name": "x"}, headers=h("alice")).json()["client_id"]
        assert c.post("/memory/clients", json={"display_name": "a\x00"},
                      headers=h("alice")).status_code == 422
        path, body = payload
        r = c.post(f"/memory/clients/{cid}/{path}", json=body, headers=h("alice"))
        assert r.status_code == 422 and "NUL" in r.text
        assert c.get(f"/memory/clients/{cid}/sessions", headers=h("alice")).json() == []
        # control: the same request without the NUL is accepted
        ok = {k: (v.replace("\x00", "") if isinstance(v, str) else v) for k, v in body.items()}
        assert c.post(f"/memory/clients/{cid}/{path}", json=ok, headers=h("alice")).status_code in (200, 201)
    app.dependency_overrides.clear()


def test_owner_fk_restricts_user_delete(tmp_path):
    """A cascade would drop the client rows and orphan the plaintext index dirs."""
    from sqlalchemy import create_engine, text
    from app.db.models import Base, MemoryClientModel

    fk = next(iter(MemoryClientModel.__table__.c.owner_user_id.foreign_keys))
    assert fk.ondelete == "RESTRICT"

    eng = create_engine(f"sqlite:///{(tmp_path / 'fk.db').as_posix()}")
    event.listen(eng, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO users (user_id, display_name, created_at) VALUES "
                          "('u1','U1',CURRENT_TIMESTAMP), ('u2','U2',CURRENT_TIMESTAMP)"))
        conn.execute(text("INSERT INTO memory_clients (client_id, display_name, owner_user_id, status, "
                          "created_at) VALUES ('c1', 'n', 'u1', 'active', CURRENT_TIMESTAMP)"))
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        with eng.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE user_id = 'u1'"))
    with eng.begin() as conn:                      # control: a user with no clients deletes
        conn.execute(text("DELETE FROM users WHERE user_id = 'u2'"))
        assert conn.execute(text("SELECT count(*) FROM memory_clients")).scalar() == 1
    eng.dispose()
