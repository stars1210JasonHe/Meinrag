"""Client memory P2: no client text (session text, quotes, fact text, subjects, entity
names, queries) in any log line or on stdout/stderr -- through every P2 route and the
two text-carrying failures: an extractor error whose message quotes the input, and an
extraction write error whose (SQLAlchemy-style) message carries the bound parameters.

  fixed  as shipped                                   -> marker in NO log
  leaky  CONTROL: failure logging + extractor wrapper -> marker MUST appear
         replaced by naive versions                       (the capture can see a leak)
The marker is ASCII: a GBK console would mangle CJK and turn a leak into "not found".
"""
from __future__ import annotations

import logging

import pytest
import sqlalchemy.exc
from fastapi.testclient import TestClient

from app.db.models import UserModel
from app.db.session import create_engine_and_session
from app.memory import facts as fx
from app.memory import service as svc
from app.memory import tokens as tk
from app.memory.extraction import CandidateFact, FakeFactExtractor, get_client_memory_extractor
from tests._client_memory_fakes import make_app

MARK = "P2LEAKMARK7Q"
TEXT = f"客户：{MARK} 我不同意这个价格，太高了。\n律师：{MARK} 我建议先申请行政复议。\n"
SCRIPT = {MARK: [
    CandidateFact("client_statement", f"{MARK} 不同意价格", f"{MARK} 我不同意这个价格", speaker="客户",
                  subject=f"{MARK} 价格", exclusive=True, entities=(MARK,)),
    CandidateFact("lawyer_opinion", f"{MARK} 建议复议", f"{MARK} 我建议先申请行政复议"),
    CandidateFact("client_statement", f"{MARK} 编造", f"{MARK} 这句话不在原文里"),   # dropped
]}


@pytest.mark.parametrize("config", ["fixed", "leaky"])
def test_p2_never_logs_client_text(tmp_path, monkeypatch, caplog, capfd, config):
    # The PRODUCTION engine factory (hide_parameters, aiosqlite logger raised to INFO), with
    # SQL echo ON; start from the driver logger's default level, as P1's leak test does.
    monkeypatch.setattr(logging.getLogger("aiosqlite"), "level", logging.NOTSET)
    caplog.set_level(logging.DEBUG)
    engine, _ = create_engine_and_session("sqlite+aiosqlite://", echo=True, hide_parameters=True)
    app, ctx = make_app(tmp_path, db_engine=engine, client_memory_require_token=True,
                        client_memory_extraction_enabled=True, client_memory_extraction_provider="fake",
                        client_memory_extraction_model="fake-test")
    fake = FakeFactExtractor(model="fake-test", script=SCRIPT)
    app.dependency_overrides[get_client_memory_extractor] = lambda: fake
    if config == "leaky":
        def leaky_log_failure(what, exc, **ids):
            svc.logger.exception("memory %s failed: %s", what, exc)

        async def raw_run(extractor, s):
            return await extractor.extract(s)
        monkeypatch.setattr(svc, "log_failure", leaky_log_failure)
        monkeypatch.setattr(fx, "_run_extractor", raw_run)

    with TestClient(app, raise_server_exceptions=False) as c:
        async def setup():
            async with ctx["session_factory"]() as db:
                db.add(UserModel(user_id="alice", display_name="a"))
                await db.commit()
                return await tk.issue_token(db, "a", "alice")
        _, raw = c.portal.call(setup)
        hd = {"Authorization": f"Bearer {raw}"}
        cid = c.post("/memory/clients", json={"display_name": "x"}, headers=hd).json()["client_id"]
        base = f"/memory/clients/{cid}"
        add = c.post(f"{base}/sessions", json={"text": TEXT, "source_type": "client_conversation"}, headers=hd)
        status = {
            "add": add.status_code,
            "add_extraction": add.json()["extraction"]["status"],
            "extract": c.post(f"{base}/extract", headers=hd).status_code,
            "facts": c.get(f"{base}/facts", headers=hd).status_code,
            "timeline": c.get(f"{base}/timeline", headers=hd).status_code,
            "open": c.get(f"{base}/open-items", headers=hd).status_code,
            "graph": c.get(f"{base}/graph", headers=hd).status_code,
            "recall_c": c.post(f"{base}/recall-c", json={"query": f"{MARK} 价格"}, headers=hd).status_code,
        }
        facts_body = c.get(f"{base}/facts", headers=hd).text

        # failure 1: the provider raises with the input in its message
        real_extract = fake.extract

        async def boom(session):
            raise RuntimeError(f"provider rejected: {session.text[:40]!r}")
        fake.extract = boom
        status["extract_provider_error"] = c.post(f"{base}/extract", headers=hd).status_code
        fake.extract = real_extract

        # failure 2: the write raises a DB error carrying the bound parameters
        real_write = fx._write

        async def bad_write(*a, **kw):
            raise sqlalchemy.exc.IntegrityError("INSERT INTO memory_facts (text) VALUES (?)",
                                                {"text": f"{MARK} fact"}, Exception("forced"))
        monkeypatch.setattr(fx, "_write", bad_write)
        status["extract_db_error"] = c.post(f"{base}/extract", headers=hd).status_code
        monkeypatch.setattr(fx, "_write", real_write)
        after_fail = c.get(f"{base}/facts", headers=hd).text
    app.dependency_overrides.clear()
    out, err = capfd.readouterr()

    # the run really exercised everything
    assert status["add"] == 201 and status["add_extraction"] == "ok", status
    assert all(status[k] == 200 for k in ("extract", "facts", "timeline", "open", "graph", "recall_c")), status
    assert MARK in facts_body                                  # the marker is in the data
    assert after_fail == facts_body or MARK in after_fail      # failed write left facts readable
    assert status["extract_db_error"] == 500, status

    where = [n for n, t in (("caplog", caplog.text), ("stdout", out), ("stderr", err)) if MARK in t]
    where += [f"record:{r.name}" for r in caplog.records
              if MARK in r.getMessage() or (r.exc_text and MARK in r.exc_text)]
    # SQL echo was live in this run (the P2 INSERTs were logged, parameters hidden)
    assert any(r.name.startswith("sqlalchemy.engine") and "INSERT INTO memory_facts" in r.getMessage()
               for r in caplog.records), "SQL echo not captured -- the check would be blind"
    if config == "fixed":
        assert where == [], f"client text leaked into: {where}"
        assert status["extract_provider_error"] == 502
        msgs = [r.getMessage() for r in caplog.records]
        # the instrument captured the failure lines (class names only)
        assert any("ExtractionFailed" in m for m in msgs), msgs
        assert any("IntegrityError" in m and cid in m for m in msgs), msgs
        assert any(m.startswith("memory extraction client=") for m in msgs), msgs
    else:
        assert any(w.startswith("record:") for w in where), where
    print(f"P2-LEAK-EVIDENCE {config}: {sorted(set(where)) or 'none'}")
