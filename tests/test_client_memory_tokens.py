"""Client memory bearer tokens (design §6): the isolation boundary.

Three tokens: A and C both owned by alice, B owned by bob. A and C having the SAME
owner is the case that shows the token -- not the owner check -- decides: A's
clients must be 404 for C although the auxiliary owner check would pass.
"""
from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.db.models import (
    Base, MemoryClientModel, MemoryTokenClientModel, MemoryTokenModel, UserModel,
)
from app.db.session import create_engine_and_session
from app.memory import tokens as tk
from tests._client_memory_fakes import make_app

REPO = Path(__file__).resolve().parents[1]
NOT_FOUND = {"detail": "Client not found"}
UNAUTH = {"detail": "Unauthorized"}


def bearer(raw: str | None, user: str | None = None) -> dict:
    hd = {}
    if raw is not None:
        hd["Authorization"] = f"Bearer {raw}"
    if user:
        hd["X-User-Id"] = user
    return hd


def _users(c, ctx, *ids):
    async def add():
        async with ctx["session_factory"]() as db:
            for u in ids:
                if await db.get(UserModel, u) is None:
                    db.add(UserModel(user_id=u, display_name=u))
            await db.commit()
    c.portal.call(add)


def _issue(c, ctx, label, owner):
    async def go():
        async with ctx["session_factory"]() as db:
            return await tk.issue_token(db, label, owner)
    return c.portal.call(go)


def _db(c, ctx, fn):
    async def go():
        async with ctx["session_factory"]() as db:
            return await fn(db)
    return c.portal.call(go)


def _routes(c, cid, hd, sid="0" * 32, writes=True):
    """Every per-client route (requests are SENT here). Writes use text that would be
    visible if it landed; writes=False sends only the reads."""
    res = {
        "get": c.get(f"/memory/clients/{cid}", headers=hd),
        "sessions": c.get(f"/memory/clients/{cid}/sessions", headers=hd),
        "session": c.get(f"/memory/clients/{cid}/sessions/{sid}", headers=hd),
        "full_text": c.get(f"/memory/clients/{cid}/full_text", headers=hd),
        "recall": c.post(f"/memory/clients/{cid}/recall", json={"query": "MARK"}, headers=hd),
    }
    if writes:
        res["add_session"] = c.post(f"/memory/clients/{cid}/sessions", headers=hd, json={
            "text": "intruder: INTRUDED\nx: y", "source_type": "manual_note"})
        res["delete"] = c.delete(f"/memory/clients/{cid}", headers=hd)
    return res


@pytest.fixture
def env(tmp_path):
    app, ctx = make_app(tmp_path, client_memory_require_token=True)
    with TestClient(app) as c:
        _users(c, ctx, "alice", "bob")
        toks = {"A": _issue(c, ctx, "a", "alice"), "B": _issue(c, ctx, "b", "bob"),
                "C": _issue(c, ctx, "c", "alice")}
        clients = {}                                 # name -> (token, client_id, session_id, marker)
        for t in ("A", "B", "C"):
            for i in (1, 2):
                raw = toks[t][1]
                r = c.post("/memory/clients", json={"display_name": f"{t}{i}"}, headers=bearer(raw))
                assert r.status_code == 201, r.text
                cid = r.json()["client_id"]
                marker = f"MARK{t}{i}Q"
                s = c.post(f"/memory/clients/{cid}/sessions", headers=bearer(raw), json={
                    "text": f"client: {marker} statement\nlawyer: ok", "source_type": "client_conversation"})
                assert s.status_code == 201, s.text
                clients[f"{t}{i}"] = (t, cid, s.json()["session_id"], marker)
        yield c, ctx, toks, clients
    app.dependency_overrides.clear()


def test_require_token_defaults_to_true():
    from app.config import Settings
    assert Settings(_env_file=None).client_memory_require_token is True


def test_cross_token_is_404_on_every_route_and_own_token_works(env):
    c, ctx, toks, clients = env
    for name, (owner_tok, cid, sid, marker) in clients.items():
        for t, (_, raw) in toks.items():
            if t == owner_tok:
                continue                                  # own-token calls checked below (delete!)
            for route, r in _routes(c, cid, bearer(raw), sid=sid).items():
                assert r.status_code == 404 and r.json() == NOT_FOUND, (name, t, route, r.text)
    # Nothing a foreign token sent landed, and nothing was deleted.
    for name, (owner_tok, cid, sid, marker) in clients.items():
        raw = toks[owner_tok][1]
        ft = c.get(f"/memory/clients/{cid}/full_text", headers=bearer(raw))
        assert ft.status_code == 200 and marker in ft.json()["text"]
        assert "INTRUDED" not in ft.json()["text"] and ft.json()["session_count"] == 1
        # POSITIVE CONTROL: the very same calls with the owning token are served.
        res = _routes(c, cid, bearer(raw), sid=sid, writes=False)
        assert {k: r.status_code for k, r in res.items()} == dict.fromkeys(res, 200), name
        assert marker in res["session"].json()["text"]
        rc = c.post(f"/memory/clients/{cid}/recall", json={"query": marker}, headers=bearer(raw))
        assert rc.status_code == 200, (name, rc.status_code, rc.text)
        assert any(marker in h["text"] for h in rc.json()["results"])


def test_same_owner_different_token_is_still_404(env):
    """A and C belong to alice: only the token separates them."""
    c, ctx, toks, clients = env
    _, cid, _, marker = clients["A1"]
    assert c.get(f"/memory/clients/{cid}/full_text", headers=bearer(toks["C"][1])).json() == NOT_FOUND
    r = c.get(f"/memory/clients/{cid}/full_text", headers=bearer(toks["A"][1]))   # control
    assert r.status_code == 200 and marker in r.json()["text"]


def test_list_shows_only_the_tokens_clients(env):
    c, ctx, toks, clients = env
    for t, (_, raw) in toks.items():
        got = {x["client_id"] for x in c.get("/memory/clients", headers=bearer(raw)).json()}
        assert got == {cid for (o, cid, _, _) in clients.values() if o == t}, t


def test_missing_garbage_revoked_token_is_401_with_one_body(env):
    c, ctx, toks, clients = env
    _, cid, _, _ = clients["A1"]
    raw_a = toks["A"][1]
    bad = {
        "missing": {},
        "empty_bearer": {"Authorization": "Bearer "},
        "no_scheme": {"Authorization": raw_a},
        "basic": {"Authorization": f"Basic {raw_a}"},
        "garbage": bearer("not-a-token"),
        "truncated": bearer(raw_a[:-1]),
        "token_hash_as_token": bearer(MemoryTokenModel.hash_raw(raw_a)),
        "token_id_as_token": bearer(toks["A"][0]),
    }
    for name, hd in bad.items():
        for r in (c.get("/memory/clients", headers=hd),
                  c.post("/memory/clients", json={"display_name": "x"}, headers=hd),
                  c.get(f"/memory/clients/{cid}/full_text", headers=hd)):
            assert r.status_code == 401 and r.json() == UNAUTH, (name, r.status_code, r.text)
            assert r.headers.get("www-authenticate") == "Bearer"
    assert c.get(f"/memory/clients/{cid}/full_text", headers=bearer(raw_a)).status_code == 200  # control

    assert _db(c, ctx, lambda db: tk.revoke(db, toks["A"][0])) is True
    r = c.get(f"/memory/clients/{cid}/full_text", headers=bearer(raw_a))
    assert r.status_code == 401 and r.json() == UNAUTH
    assert c.get("/memory/clients", headers=bearer(raw_a)).status_code == 401
    # other tokens unaffected
    _, cid_b, _, _ = clients["B1"]
    assert c.get(f"/memory/clients/{cid_b}", headers=bearer(toks["B"][1])).status_code == 200
    # nothing was created by any refused request
    n = _db(c, ctx, lambda db: _count_clients(db))
    assert n == len(clients)


async def _count_clients(db):
    return len((await db.execute(select(MemoryClientModel.client_id))).all())


def test_gate_answers_before_auth(tmp_path):
    app, _ = make_app(tmp_path, client_memory_enabled=False, client_memory_require_token=True)
    with TestClient(app) as c:
        r = c.get("/memory/clients")
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}
    app.dependency_overrides.clear()


def test_spoofed_x_user_id_changes_nothing(env):
    c, ctx, toks, clients = env
    raw_a = toks["A"][1]
    _, cid_b, sid_b, _ = clients["B1"]
    for route, r in _routes(c, cid_b, bearer(raw_a, user="bob"), sid=sid_b).items():
        assert r.status_code == 404 and r.json() == NOT_FOUND, route
    # A client created under token A with X-User-Id: bob belongs to alice (the token's
    # owner), is listed for A, and is invisible to bob's token.
    r = c.post("/memory/clients", json={"display_name": "spoof"}, headers=bearer(raw_a, user="bob"))
    assert r.status_code == 201
    new = r.json()["client_id"]
    owner = _db(c, ctx, lambda db: db.get(MemoryClientModel, new))
    assert owner.owner_user_id == "alice"
    assert new in {x["client_id"] for x in c.get("/memory/clients", headers=bearer(raw_a, "bob")).json()}
    assert new not in {x["client_id"] for x in c.get("/memory/clients", headers=bearer(toks["B"][1])).json()}
    assert c.get(f"/memory/clients/{new}", headers=bearer(toks["B"][1])).status_code == 404


def test_create_grants_in_the_same_transaction_and_delete_removes_grants(env):
    c, ctx, toks, clients = env
    token_a, raw_a = toks["A"]
    _, cid, _, _ = clients["A1"]

    async def grants(db):
        return sorted((await db.execute(
            select(MemoryTokenClientModel.token_id).where(MemoryTokenClientModel.client_id == cid)
        )).scalars())
    assert _db(c, ctx, grants) == [token_a]                    # control: granted at create
    r = c.delete(f"/memory/clients/{cid}", headers=bearer(raw_a))
    assert r.status_code == 200 and r.json()["remaining"]["memory_token_clients"] == 0
    assert not any(r.json()["remaining"].values())
    assert _db(c, ctx, grants) == []
    assert c.get(f"/memory/clients/{cid}", headers=bearer(raw_a)).json() == NOT_FOUND
    assert cid not in {x["client_id"] for x in c.get("/memory/clients", headers=bearer(raw_a)).json()}

    # A failed create leaves neither a client nor a grant.
    import app.memory.service as svc

    before = _db(c, ctx, _count_clients)
    orig = svc.MemoryTokenClientModel
    try:
        class Broken(orig):           # grant row construction fails after the client flush
            def __init__(self, **kw):
                raise RuntimeError("forced grant failure")
        svc.MemoryTokenClientModel = Broken
        r = c.post("/memory/clients", json={"display_name": "half"}, headers=bearer(raw_a))
    finally:
        svc.MemoryTokenClientModel = orig
    assert r.status_code == 500
    assert _db(c, ctx, _count_clients) == before


def test_token_is_stored_only_as_its_hash(env):
    c, ctx, toks, clients = env

    async def dump(db):
        out = []
        for table in Base.metadata.sorted_tables:
            rows = (await db.execute(text(f'SELECT * FROM "{table.name}"'))).all()
            out.append(f"{table.name}: {rows!r}")
        return "\n".join(out)
    blob = _db(c, ctx, dump)
    for token_id, raw in toks.values():
        assert raw not in blob
        assert MemoryTokenModel.hash_raw(raw) in blob            # control: the dump sees the row
        assert token_id in blob


LOG_CONFIGS = ["fixed", "no_hide", "header_logger"]


@pytest.mark.parametrize("config", LOG_CONFIGS)
def test_token_never_reaches_logs_or_console(tmp_path, monkeypatch, caplog, capfd, config):
    """Valid, invalid and revoked token requests with SQL echo ON.

      fixed          raw token AND its hash in no log record / stdout / stderr
      no_hide        CONTROL hide_parameters=False: the hash (lookup parameter) MUST
                     appear -- the echo would have shown it; the raw token still not
      header_logger  CONTROL a middleware logging request headers: the raw token MUST
                     appear -- the instrument can see a raw-token leak
    """
    monkeypatch.setattr(logging.getLogger("aiosqlite"), "level", logging.NOTSET)
    caplog.set_level(logging.DEBUG)
    engine, _ = create_engine_and_session("sqlite+aiosqlite://", echo=True,
                                          hide_parameters=(config != "no_hide"))
    app, ctx = make_app(tmp_path, db_engine=engine, client_memory_require_token=True)
    if config == "header_logger":
        @app.middleware("http")
        async def log_headers(request, call_next):
            logging.getLogger("control.headers").info("headers %s", dict(request.headers))
            return await call_next(request)
    with TestClient(app, raise_server_exceptions=False) as c:
        _users(c, ctx, "alice")
        token_id, raw = _issue(c, ctx, "a", "alice")
        rid, revoked = _issue(c, ctx, "r", "alice")
        assert _db(c, ctx, lambda db: tk.revoke(db, rid)) is True
        cid = c.post("/memory/clients", json={"display_name": "x"}, headers=bearer(raw)).json()["client_id"]
        assert c.get(f"/memory/clients/{cid}/full_text", headers=bearer(raw)).status_code == 200
        assert c.get("/memory/clients", headers=bearer(raw + "x")).status_code == 401
        assert c.get("/memory/clients", headers=bearer(revoked)).status_code == 401
    app.dependency_overrides.clear()
    out, err = capfd.readouterr()
    assert any(r.name.startswith("sqlalchemy.engine") and "memory_tokens" in r.getMessage()
               for r in caplog.records), "token lookup not echoed -- the check below would be blind"

    def found(needle):
        where = [n for n, t in (("caplog", caplog.text), ("stdout", out), ("stderr", err)) if needle in t]
        return where + [f"record:{r.name}" for r in caplog.records
                        if needle in r.getMessage() or (r.exc_text and needle in r.exc_text)]
    hashes = [MemoryTokenModel.hash_raw(x) for x in (raw, revoked, raw + "x")]
    raw_hits = found(raw) + found(revoked)
    hash_hits = [w for hsh in hashes for w in found(hsh)]
    print(f"TOKEN-LEAK-EVIDENCE {config}: raw={sorted(set(raw_hits))} hash={sorted(set(hash_hits))}")
    if config == "fixed":
        assert raw_hits == [] and hash_hits == [], (raw_hits, hash_hits)
    elif config == "no_hide":
        assert raw_hits == [] and any(w.startswith("record:sqlalchemy.engine") for w in hash_hits)
    else:
        assert "record:control.headers" in raw_hits


# --- CLI ---------------------------------------------------------------------
def _cli(capsys, url, *args):
    code = tk.main(["--database-url", url, *args])
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_issue_grant_revoke_round_trip(tmp_path, capsys):
    """The CLI against the same DB file the API serves from."""
    db_file = (tmp_path / "cli.db").as_posix()
    url = f"sqlite+aiosqlite:///{db_file}"
    engine, _ = create_engine_and_session(url)
    app, ctx = make_app(tmp_path, db_engine=engine, client_memory_require_token=True)
    with TestClient(app) as c:                      # lifespan creates the schema + 'admin'
        _users(c, ctx, "bob")

        code, out, err = _cli(capsys, url, "issue", "--label", "cicero", "--owner", "admin")
        assert code == 0, err
        lines = dict(l.split(":", 1) for l in out.splitlines() if l.startswith(("token_id:", "token:")))
        t1, raw1 = lines["token_id"].strip(), lines["token"].strip()
        assert len(raw1) >= 43                                 # 32 random bytes, urlsafe-b64
        assert _cli(capsys, url, "issue", "--label", "x", "--owner", "nobody")[0] == 1

        r = c.post("/memory/clients", json={"display_name": "k"}, headers=bearer(raw1))
        assert r.status_code == 201
        cid = r.json()["client_id"]
        bob_cid = c.post("/memory/clients", json={"display_name": "b"}, headers=bearer(
            _issue(c, ctx, "bob", "bob")[1])).json()["client_id"]

        code, out, _ = _cli(capsys, url, "issue", "--label", "second", "--owner", "admin")
        t2 = next(l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("token_id:"))
        raw2 = next(l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("token:"))
        assert c.get(f"/memory/clients/{cid}", headers=bearer(raw2)).status_code == 404   # before grant
        code, out, _ = _cli(capsys, url, "grant", "--token-id", t2, "--client", cid)
        assert code == 0 and "granted" in out
        assert c.get(f"/memory/clients/{cid}", headers=bearer(raw2)).status_code == 200   # after grant
        assert "already" in _cli(capsys, url, "grant", "--token-id", t2, "--client", cid)[1]
        code, _, err = _cli(capsys, url, "grant", "--token-id", t2, "--client", bob_cid)
        assert code == 1 and "another user" in err                                       # cross-owner
        assert _cli(capsys, url, "grant", "--token-id", t2, "--client", "f" * 32)[0] == 1

        code, out, _ = _cli(capsys, url, "list")
        assert code == 0 and t1 in out and t2 in out and "clients=1" in out
        for raw in (raw1, raw2):
            assert raw not in out and MemoryTokenModel.hash_raw(raw) not in out

        assert "revoked" in _cli(capsys, url, "revoke", "--token-id", t2)[1]
        assert c.get(f"/memory/clients/{cid}", headers=bearer(raw2)).status_code == 401
        assert c.get(f"/memory/clients/{cid}", headers=bearer(raw1)).status_code == 200  # other token
        assert "already" in _cli(capsys, url, "revoke", "--token-id", t2)[1]
        assert _cli(capsys, url, "grant", "--token-id", t2, "--client", cid)[0] == 1     # revoked
        out = _cli(capsys, url, "list")[1]
        line2 = next(l for l in out.splitlines() if l.startswith(t2))
        assert "revoked=-" not in line2

        # The real entry point: python -m app.memory.tokens
        proc = subprocess.run([sys.executable, "-m", "app.memory.tokens", "--database-url", url, "list"],
                              cwd=REPO, capture_output=True, encoding="utf-8", errors="replace",
                              timeout=120)
        assert proc.returncode == 0, proc.stderr
        assert t1 in proc.stdout and raw1 not in proc.stdout and raw1 not in proc.stderr
    app.dependency_overrides.clear()
    engine.sync_engine.dispose()


def test_no_http_route_manages_tokens():
    from app.main import create_app
    paths = {getattr(r, "path", "") for r in create_app().routes}
    assert any(p.startswith("/memory") for p in paths)                     # control
    assert not any("token" in p.lower() for p in paths), sorted(p for p in paths if "token" in p.lower())
