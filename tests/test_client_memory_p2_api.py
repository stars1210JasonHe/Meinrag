"""/memory P2 over HTTP, with bearer tokens (the isolation boundary), a scripted fake
extractor and hash embeddings. No network.

Scenario (synthetic):
  S_A 2026-01-10  客户 rejects the price of plan B; 律师 advises review; a deadline
  S_B 2026-03-05  客户 now accepts the price of plan B; a new deadline
The client's two price statements share a subject and are exclusive -> B supersedes A.
The lawyer's opinion carries the SAME subject and is exclusive too, so only the
client-vs-lawyer rule keeps it out of that chain.
"""
from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db.models import (
    MemoryEntityModel, MemoryExtractionRunModel, MemoryFactEntityModel, MemoryFactModel,
    MemoryLinkModel, UserModel,
)
from app.memory import tokens as tk
from app.memory.extraction import CandidateFact, FakeFactExtractor, get_client_memory_extractor
from tests._client_memory_fakes import make_app

NOT_FOUND = {"detail": "Client not found"}
P2_TABLES = (MemoryFactModel, MemoryEntityModel, MemoryFactEntityModel, MemoryLinkModel,
             MemoryExtractionRunModel)

S_A = ("客户：关于方案B，我不同意这个价格，太高了。\n"
       "律师：我建议先申请行政复议，期限是2026-02-01之前。\n")
S_B = ("客户：方案B的价格我现在同意了，可以签。\n"
       "律师：好的，我会在2026-03-20之前起草协议。\n")
A_TIME, B_TIME = "2026-01-10T09:00:00+00:00", "2026-03-05T09:00:00+00:00"

SCRIPT = {
    "不同意这个价格": [
        CandidateFact("client_statement", "客户不同意方案B的价格", "我不同意这个价格，太高了",
                      speaker="客户", subject="方案B价格", exclusive=True, entities=("方案B",)),
        CandidateFact("lawyer_opinion", "律师建议先申请行政复议", "我建议先申请行政复议",
                      speaker="律师", subject="方案B价格", exclusive=True),
        CandidateFact("deadline_todo", "复议申请期限", "期限是2026-02-01之前", speaker="律师",
                      due_date=date(2026, 2, 1), subject="复议期限", exclusive=True),
        CandidateFact("client_statement", "编造", "客户说他从来没有去过上海那套房子"),   # not in text
        CandidateFact("client_statement", "太短", "太高了"),                            # too short
    ],
    "现在同意了": [
        CandidateFact("client_statement", "客户同意方案B的价格", "方案B的价格我现在同意了",
                      speaker="客户", subject="方案B价格", exclusive=True, entities=("方案B",)),
        CandidateFact("deadline_todo", "起草协议", "我会在2026-03-20之前起草协议", speaker="律师",
                      due_date=date(2026, 3, 20), subject="起草协议", exclusive=True),
    ],
}


def bearer(raw):
    return {"Authorization": f"Bearer {raw}"}


class Env:
    def __init__(self, c, ctx, fake, toks):
        self.c, self.ctx, self.fake, self.toks = c, ctx, fake, toks

    def h(self, t="A"):
        return bearer(self.toks[t][1])

    def client(self, t="A", name="客户"):
        r = self.c.post("/memory/clients", json={"display_name": name}, headers=self.h(t))
        assert r.status_code == 201, r.text
        return r.json()["client_id"]

    def add(self, cid, text, when=None, t="A", source_type="client_conversation"):
        body = {"text": text, "source_type": source_type}
        if when:
            body["occurred_at"] = when
        r = self.c.post(f"/memory/clients/{cid}/sessions", json=body, headers=self.h(t))
        assert r.status_code == 201, r.text
        return r.json()

    def get(self, cid, path, t="A", **params):
        r = self.c.get(f"/memory/clients/{cid}/{path}", headers=self.h(t), params=params)
        assert r.status_code == 200, r.text
        return r.json()

    def db(self, fn):
        async def go():
            async with self.ctx["session_factory"]() as s:
                return await fn(s)
        return self.c.portal.call(go)

    def counts(self, cid) -> dict:
        """Independent counter: own SQL per P2 table + the filesystem."""
        async def go(s):
            return {m.__tablename__: (await s.execute(select(func.count()).select_from(m)
                                                      .where(m.client_id == cid))).scalar_one()
                    for m in P2_TABLES}
        n = self.db(go)
        n["fact_index_dir"] = (self.ctx["mem_dir"] / cid / "facts").exists()
        return n


def _env(tmp_path, script=SCRIPT, extraction=True, **over):
    kw = dict(client_memory_require_token=True)
    if extraction:
        kw.update(client_memory_extraction_enabled=True, client_memory_extraction_provider="fake",
                  client_memory_extraction_model="fake-test")
    kw.update(over)
    app, ctx = make_app(tmp_path, **kw)
    fake = FakeFactExtractor(model="fake-test", script=script)
    if extraction:
        app.dependency_overrides[get_client_memory_extractor] = lambda: fake
    return app, ctx, fake


@pytest.fixture
def env(tmp_path):
    app, ctx, fake = _env(tmp_path)
    with TestClient(app) as c:
        async def setup():
            async with ctx["session_factory"]() as db:
                for u in ("alice", "bob"):
                    db.add(UserModel(user_id=u, display_name=u))
                await db.commit()
                return {"A": await tk.issue_token(db, "a", "alice"),
                        "B": await tk.issue_token(db, "b", "bob"),
                        "C": await tk.issue_token(db, "c", "alice")}
        yield Env(c, ctx, fake, c.portal.call(setup))
    app.dependency_overrides.clear()


def _by_quote(facts):
    return {f["quote"]: f for f in facts}


# ─── extraction, facts, supersession ─────────────────────────────────────────
def test_extraction_on_add_quote_check_counts_and_supersession(env):
    cid = env.client()
    ra = env.add(cid, S_A, A_TIME)
    assert ra["extraction"]["status"] == "ok"
    rep = ra["extraction"]["report"]
    assert rep["candidates"] == 5 and rep["kept"] == 3
    assert rep["dropped"] == {"quote_not_found": 1, "quote_too_short": 1}
    assert rep["dropped_by_quote_check"] == 2
    env.add(cid, S_B, B_TIME)

    facts = env.get(cid, "facts")["facts"]
    by = _by_quote(facts)
    assert len(facts) == 5
    for f in facts:                       # every fact's quote is its session's slice
        sess = env.get(cid, f"sessions/{f['session_id']}")
        assert sess["text"][f["quote_start"]:f["quote_end"]] == f["quote"]
    old, new = by["我不同意这个价格，太高了"], by["方案B的价格我现在同意了"]
    lawyer = by["我建议先申请行政复议"]
    assert old["status"] == "superseded" and old["superseded_by"] == [new["fact_id"]]
    assert new["status"] == "active" and new["supersedes"] == [old["fact_id"]]
    # client vs lawyer: same subject, both exclusive -- still never linked
    assert lawyer["status"] == "active" and lawyer["supersedes"] == [] and lawyer["superseded_by"] == []
    assert lawyer["speaker_role"] == "lawyer" and old["speaker_role"] == "client"
    assert new["stated_at"].startswith("2026-03-05") and old["stated_at"].startswith("2026-01-10")
    assert old["entities"] == ["方案B"]

    g = env.get(cid, "graph")
    sup = [e for e in g["edges"] if e["kind"] == "supersedes"]
    assert sup == [{"source": f"fact:{new['fact_id']}", "target": f"fact:{old['fact_id']}",
                    "kind": "supersedes", "reason": sup[0]["reason"]}]
    assert "方案b价格" in sup[0]["reason"]


def test_out_of_order_ingestion_gives_the_same_links(tmp_path):
    def run(order, sub):
        (tmp_path / sub).mkdir()
        app, ctx, fake = _env(tmp_path / sub)
        with TestClient(app) as c:
            async def setup():
                async with ctx["session_factory"]() as db:
                    db.add(UserModel(user_id="alice", display_name="a"))
                    await db.commit()
                    return {"A": await tk.issue_token(db, "a", "alice")}
            e = Env(c, ctx, fake, c.portal.call(setup))
            cid = e.client()
            for text, when in order:
                e.add(cid, text, when)
            facts = e.get(cid, "facts")["facts"]
            q = {f["fact_id"]: f["quote"] for f in facts}
            links = {(q[f["fact_id"]], q[s]) for f in facts for s in f["supersedes"]}
            status = {f["quote"]: f["status"] for f in facts}
        app.dependency_overrides.clear()
        return links, status

    in_order = run([(S_A, A_TIME), (S_B, B_TIME)], "in")
    reversed_ = run([(S_B, B_TIME), (S_A, A_TIME)], "rev")     # older session added LATER
    assert in_order == reversed_
    links, status = reversed_
    assert ("方案B的价格我现在同意了", "我不同意这个价格，太高了") in links
    assert status["方案B的价格我现在同意了"] == "active"
    assert status["我不同意这个价格，太高了"] == "superseded"
    # deadlines on different subjects: both open
    assert status["期限是2026-02-01之前"] == "open" and status["我会在2026-03-20之前起草协议"] == "open"


@pytest.mark.parametrize("exclusive,expect_link", [(False, False), (True, True)])
def test_counterexample_both_valid_not_linked_and_control_is_linked(tmp_path, exclusive, expect_link):
    script = {
        "浦东": [CandidateFact("client_statement", "客户在浦东有房", "我在浦东新区有一套房子",
                              speaker="客户", subject="房产", exclusive=exclusive)],
        "徐汇": [CandidateFact("client_statement", "客户在徐汇有房", "我在徐汇区也有一套房子",
                              speaker="客户", subject="房产", exclusive=exclusive)],
    }
    app, ctx, fake = _env(tmp_path, script=script)
    with TestClient(app) as c:
        async def setup():
            async with ctx["session_factory"]() as db:
                db.add(UserModel(user_id="alice", display_name="a"))
                await db.commit()
                return {"A": await tk.issue_token(db, "a", "alice")}
        e = Env(c, ctx, fake, c.portal.call(setup))
        cid = e.client()
        e.add(cid, "客户：我在浦东新区有一套房子。\n律师：好。\n", A_TIME)
        e.add(cid, "客户：我在徐汇区也有一套房子。\n律师：明白。\n", B_TIME)
        facts = e.get(cid, "facts")["facts"]
        assert len(facts) == 2
        linked = any(f["supersedes"] for f in facts)
        assert linked is expect_link
        assert e.counts(cid)["memory_links"] == (1 if expect_link else 0)
    app.dependency_overrides.clear()


def test_extract_endpoint_is_idempotent(env):
    cid = env.client()
    env.add(cid, S_A, A_TIME)
    env.add(cid, S_B, B_TIME)

    def snapshot():
        facts = env.get(cid, "facts")["facts"]
        q = {f["fact_id"]: f["quote"] for f in facts}
        return (sorted((f["quote"], f["fact_type"], f["status"], f["speaker"], f["text"]) for f in facts),
                sorted((q[f["fact_id"]], q[s]) for f in facts for s in f["supersedes"]))

    before, counts_before = snapshot(), env.counts(cid)
    for _ in range(2):
        r = env.c.post(f"/memory/clients/{cid}/extract", headers=env.h())
        assert r.status_code == 200, r.text
        assert r.json()["sessions"] == 2 and r.json()["facts_total"] == 5 and r.json()["links_total"] == 1
        assert snapshot() == before
        assert env.counts(cid) == counts_before          # no duplicates of any P2 row
    assert counts_before["memory_extraction_runs"] == 2 and counts_before["memory_entities"] == 1


def test_timeline_open_items_and_filters(env):
    cid = env.client()
    env.add(cid, S_B, B_TIME)
    env.add(cid, S_A, A_TIME)
    tl = env.get(cid, "timeline")["items"]
    assert [i["time"] for i in tl] == sorted(i["time"] for i in tl)
    assert tl[0]["time"] == "2026-01-10" and tl[-1]["time"] == "2026-03-05"
    assert all(i["quote"] and i["time_basis"] == "stated_at" for i in tl)

    oi = env.get(cid, "open-items")["items"]
    assert [i["due_date"] for i in oi] == ["2026-02-01", "2026-03-20"]
    assert all(i["fact_type"] == "deadline_todo" and i["status"] == "open" for i in oi)

    assert {f["fact_type"] for f in env.get(cid, "facts", fact_type="lawyer_opinion")["facts"]} == {"lawyer_opinion"}
    sup = env.get(cid, "facts", status="superseded")["facts"]
    assert [f["quote"] for f in sup] == ["我不同意这个价格，太高了"]
    assert env.c.get(f"/memory/clients/{cid}/facts", params={"fact_type": "bogus"},
                     headers=env.h()).status_code == 422


def test_superseded_deadline_leaves_open_items(tmp_path):
    script = {
        "第一次": [CandidateFact("deadline_todo", "提交材料", "材料在2026-02-01前提交", speaker="律师",
                              due_date=date(2026, 2, 1), subject="提交材料", exclusive=True)],
        "第二次": [CandidateFact("deadline_todo", "提交材料延期", "材料改到2026-02-15前提交", speaker="律师",
                              due_date=date(2026, 2, 15), subject="提交材料", exclusive=True)],
    }
    app, ctx, fake = _env(tmp_path, script=script)
    with TestClient(app) as c:
        async def setup():
            async with ctx["session_factory"]() as db:
                db.add(UserModel(user_id="alice", display_name="a"))
                await db.commit()
                return {"A": await tk.issue_token(db, "a", "alice")}
        e = Env(c, ctx, fake, c.portal.call(setup))
        cid = e.client()
        e.add(cid, "客户：第一次。\n律师：材料在2026-02-01前提交。\n", A_TIME)
        e.add(cid, "客户：第二次。\n律师：材料改到2026-02-15前提交。\n", B_TIME)
        items = e.get(cid, "open-items")["items"]
        assert [i["due_date"] for i in items] == ["2026-02-15"]
        old = e.get(cid, "facts", status="superseded")["facts"]
        assert [f["due_date"] for f in old] == ["2026-02-01"]
    app.dependency_overrides.clear()


def test_graph_nodes_all_carry_quotes_and_drops_are_counted(env):
    cid = env.client()
    env.add(cid, S_A, A_TIME)
    env.add(cid, S_B, B_TIME)
    g = env.get(cid, "graph")
    kinds = {n["kind"] for n in g["nodes"]}
    assert kinds == {"fact", "entity"}
    for n in g["nodes"]:
        assert n["quote"], n
        sess = env.get(cid, f"sessions/{n['session_id']}")["text"]
        assert sess[n["quote_start"]:n["quote_end"]] == n["quote"]
    ent = [n for n in g["nodes"] if n["kind"] == "entity"]
    assert [n["label"] for n in ent] == ["方案B"]
    assert sum(1 for e in g["edges"] if e["kind"] == "mentions") == 2
    assert g["dropped_by_quote_check"] == 2 and g["sessions_extracted"] == 2
    assert g["dropped_by_reason"] == {"quote_not_found": 1, "quote_too_short": 1}
    assert g["dropped_at_read"] == 0


def test_read_time_quote_recheck_drops_and_counts(env):
    cid = env.client()
    env.add(cid, S_A, A_TIME)

    async def corrupt(s):
        f = (await s.execute(select(MemoryFactModel).where(MemoryFactModel.client_id == cid,
                                                           MemoryFactModel.fact_type == "lawyer_opinion"))).scalar_one()
        f.quote_start += 1                  # the stored quote no longer matches its slice
        await s.commit()
    env.db(corrupt)
    for path in ("facts", "timeline", "graph"):
        body = env.get(cid, path)
        assert body["dropped_at_read"] == 1, path
        items = body.get("facts") or body.get("items") or [n for n in body["nodes"] if n["kind"] == "fact"]
        assert len(items) == 2, path
        assert all("建议" not in i["quote"] for i in items)


# ─── recall arm C ────────────────────────────────────────────────────────────
def _unique_text(n, start=0x4E00):
    return "".join(chr(start + i) for i in range(n))


def test_recall_c_adds_at_most_cap_passages_via_facts_and_marks_them(tmp_path):
    script: dict = {}
    app, ctx, fake = _env(tmp_path, script=script)
    with TestClient(app) as c:
        async def setup():
            async with ctx["session_factory"]() as db:
                db.add(UserModel(user_id="alice", display_name="a"))
                await db.commit()
                return {"A": await tk.issue_token(db, "a", "alice")}
        e = Env(c, ctx, fake, c.portal.call(setup))
        cid = e.client()
        texts = [_unique_text(60, 0x4E00 + 100 * i) for i in range(8)]   # 8 sessions, 1 chunk each
        for i, t in enumerate(texts):
            e.add(cid, t, f"2026-01-{i + 1:02d}T09:00:00+00:00")
            script[t[:5]] = [CandidateFact("document", f"QZX 文件 {i}", t[10:30])]
        r = e.c.post(f"/memory/clients/{cid}/extract", headers=e.h())
        assert r.json()["facts_total"] == 8

        rc = e.c.post(f"/memory/clients/{cid}/recall-c", json={"query": "QZX " + texts[0][:12], "k": 1},
                      headers=e.h()).json()
        via = [p["via"] for p in rc["results"]]
        assert via[0] == "recall" and via.count("recall") == 1
        assert rc["added_via_facts"] == via.count("fact") == 5 == rc["max_fact_passages"]
        ids = [p["chunk_id"] for p in rc["results"]]
        assert len(ids) == len(set(ids)), "duplicate passage"
        top = rc["results"][0]
        # the top-1 recall chunk is also reached by its fact: marked, not duplicated
        assert top["fact_ids"], top
        for p in rc["results"]:
            if p["via"] == "fact":
                assert p["fact_ids"] and p["score"] is None
        # control: with the facts, the B arm (/recall) at k=1 gives only the one chunk
        b = e.c.post(f"/memory/clients/{cid}/recall", json={"query": "QZX " + texts[0][:12], "k": 1},
                     headers=e.h()).json()
        assert [h["chunk_id"] for h in b["results"]] == [top["chunk_id"]]
    app.dependency_overrides.clear()


def test_recall_c_cap_is_a_setting(tmp_path):
    script: dict = {}
    app, ctx, fake = _env(tmp_path, script=script, client_memory_recall_c_max_fact_passages=2)
    with TestClient(app) as c:
        async def setup():
            async with ctx["session_factory"]() as db:
                db.add(UserModel(user_id="alice", display_name="a"))
                await db.commit()
                return {"A": await tk.issue_token(db, "a", "alice")}
        e = Env(c, ctx, fake, c.portal.call(setup))
        cid = e.client()
        for i in range(5):
            t = _unique_text(60, 0x4E00 + 100 * i)
            script[t[:5]] = [CandidateFact("document", f"QZX {i}", t[10:30])]
            e.add(cid, t, f"2026-01-{i + 1:02d}T09:00:00+00:00")
        rc = e.c.post(f"/memory/clients/{cid}/recall-c", json={"query": "QZX", "k": 1}, headers=e.h()).json()
        assert rc["added_via_facts"] == 2
    app.dependency_overrides.clear()


def test_recall_c_quote_across_two_chunks_takes_both(tmp_path):
    script: dict = {}
    app, ctx, fake = _env(tmp_path, script=script)
    with TestClient(app) as c:
        async def setup():
            async with ctx["session_factory"]() as db:
                db.add(UserModel(user_id="alice", display_name="a"))
                await db.commit()
                return {"A": await tk.issue_token(db, "a", "alice")}
        e = Env(c, ctx, fake, c.portal.call(setup))
        cid = e.client()
        filler = _unique_text(60, 0x5000)
        e.add(cid, filler, "2026-01-01T09:00:00+00:00")                 # the top-1 recall target
        long = _unique_text(450, 0x6000)                                  # chunk_size=200 -> >= 3 chunks
        sid = e.add(cid, long, "2026-01-02T09:00:00+00:00")["session_id"]

        from app.db.models import MemoryChunkModel

        async def chunks(s):
            return [(ch.chunk_id, ch.start_char, ch.end_char) for ch in (await s.execute(
                select(MemoryChunkModel).where(MemoryChunkModel.session_id == sid)
                .order_by(MemoryChunkModel.chunk_index))).scalars()]
        ch = e.db(chunks)
        assert len(ch) >= 3
        # a quote from the end of chunk 0 into the part of chunk 1 not overlapping chunk 0
        qs, qe = ch[0][2] - 5, ch[0][2] + 15
        assert ch[1][1] < qe <= ch[1][2] and qs < ch[0][2]
        script[long[:5]] = [CandidateFact("document", "QZX 跨段", long[qs:qe])]
        assert e.c.post(f"/memory/clients/{cid}/extract", headers=e.h()).json()["kept"] == 1
        # the query matches the filler chunk (top-1) and the fact's text ("QZX"), but none
        # of the long session's chunks (disjoint characters)
        rc = e.c.post(f"/memory/clients/{cid}/recall-c", json={"query": filler[:20] + " QZX", "k": 1},
                      headers=e.h()).json()
        assert [p["via"] for p in rc["results"]][:1] == ["recall"]
        assert rc["results"][0]["session_id"] != sid
        via_fact = [p["chunk_id"] for p in rc["results"] if p["via"] == "fact"]
        expect = [cid_ for cid_, s, en in ch if s < qe and en > qs]
        assert len(expect) >= 2 and via_fact == expect
    app.dependency_overrides.clear()


# ─── isolation: token scope, flag off, extraction off ────────────────────────
NEW_ROUTES = [
    ("POST", "extract", None),
    ("GET", "facts", None),
    ("GET", "timeline", None),
    ("GET", "open-items", None),
    ("GET", "graph", None),
    ("POST", "recall-c", {"query": "价格"}),
]


def _call(c, method, cid, path, body, hd):
    url = f"/memory/clients/{cid}/{path}"
    return c.post(url, json=body, headers=hd) if method == "POST" else c.get(url, headers=hd)


def test_foreign_token_is_404_on_every_new_route_and_own_token_works(env):
    clients = {t: env.client(t) for t in ("A", "B", "C")}     # C has the same OWNER as A
    for t, cid in clients.items():
        env.add(cid, S_A, A_TIME, t=t)
    calls_before = len(env.fake.calls)
    counts_before = {t: env.counts(cid) for t, cid in clients.items()}
    for owner, cid in clients.items():
        for t in ("A", "B", "C"):
            for method, path, body in NEW_ROUTES:
                r = _call(env.c, method, cid, path, body, env.h(t))
                if t == owner:
                    assert r.status_code == 200, (owner, t, path, r.text)       # control
                else:
                    assert r.status_code == 404 and r.json() == NOT_FOUND, (owner, t, path, r.text)
                    assert "我不同意" not in r.text
    # own-token extract ran 3x (one per client), foreign ones never reached the extractor
    assert len(env.fake.calls) - calls_before == 3
    assert {t: env.counts(cid) for t, cid in clients.items()} == counts_before


def test_unknown_token_is_401_on_every_new_route(env):
    cid = env.client()
    for method, path, body in NEW_ROUTES:
        r = _call(env.c, method, cid, path, body, bearer("not-a-token"))
        assert r.status_code == 401, path


def test_flag_off_is_404_on_every_new_route(tmp_path):
    app, ctx = make_app(tmp_path, client_memory_enabled=False)
    with TestClient(app) as c:
        for method, path, body in NEW_ROUTES:
            r = _call(c, method, "a" * 32, path, body, {})
            assert r.status_code == 404 and r.json() == {"detail": "Not Found"}, path
    app.dependency_overrides.clear()


def test_extraction_disabled(tmp_path):
    app, ctx, fake = _env(tmp_path, extraction=False)
    with TestClient(app) as c:
        async def setup():
            async with ctx["session_factory"]() as db:
                db.add(UserModel(user_id="alice", display_name="a"))
                await db.commit()
                return {"A": await tk.issue_token(db, "a", "alice")}
        e = Env(c, ctx, fake, c.portal.call(setup))
        cid = e.client()
        assert e.add(cid, S_A, A_TIME)["extraction"] == {"status": "disabled", "report": None, "error": None}
        r = c.post(f"/memory/clients/{cid}/extract", headers=e.h())
        assert r.status_code == 409 and "CLIENT_MEMORY_EXTRACTION_ENABLED" in r.text
        assert e.get(cid, "facts")["facts"] == [] and fake.calls == []
        assert e.counts(cid) == {**{m.__tablename__: 0 for m in P2_TABLES}, "fact_index_dir": False}
    app.dependency_overrides.clear()


def test_enabled_without_model_is_refused_per_request(tmp_path):
    """Startup refuses it (Settings validator); a settings object built around the
    validator must still be refused by the request dependency."""
    from app.config import Settings
    app, ctx, fake = _env(tmp_path, extraction=False)
    with TestClient(app) as c:
        s = ctx["settings"]
        object.__setattr__(s, "client_memory_extraction_enabled", True)     # bypass the validator
        assert s.client_memory_extraction_model == ""
        async def setup():
            async with ctx["session_factory"]() as db:
                db.add(UserModel(user_id="alice", display_name="a"))
                await db.commit()
                return {"A": await tk.issue_token(db, "a", "alice")}
        e = Env(c, ctx, fake, c.portal.call(setup))
        cid = e.client()
        r = c.post(f"/memory/clients/{cid}/extract", headers=e.h())
        assert r.status_code == 503 and "CLIENT_MEMORY_EXTRACTION_MODEL" in r.text
    assert isinstance(s, Settings)
    app.dependency_overrides.clear()


def test_extractor_failure_on_add_keeps_the_session(env):
    async def boom(session):
        raise RuntimeError("provider down")
    env.fake.extract = boom
    cid = env.client()
    r = env.add(cid, S_A, A_TIME)
    assert r["extraction"] == {"status": "failed", "report": None, "error": "ExtractionFailed"}
    assert len(env.get(cid, "sessions")) == 1
    r2 = env.c.post(f"/memory/clients/{cid}/extract", headers=env.h())
    assert r2.status_code == 502 and r2.json() == {"detail": "Extraction provider error"}


# ─── delete ──────────────────────────────────────────────────────────────────
def test_delete_leaves_zero_p2_rows_and_no_fact_index(env):
    a, b = env.client(name="甲"), env.client(name="乙")
    for cid in (a, b):
        env.add(cid, S_A, A_TIME)
        env.add(cid, S_B, B_TIME)
    before = env.counts(a)
    # CONTROL: the same counter sees every kind of P2 data before the delete
    assert all(v for v in before.values()), before
    assert any(k.startswith(a + "/facts") for k in env.ctx["memory_index"].cached_keys())

    r = env.c.delete(f"/memory/clients/{a}", headers=env.h())
    assert r.status_code == 200, r.text
    rem = r.json()["remaining"]
    for k in ("memory_facts", "memory_entities", "memory_fact_entities", "memory_links",
              "memory_extraction_runs", "fact_index_dir_exists", "cache_entries"):
        assert k in rem and not rem[k], (k, rem)
    assert env.counts(a) == {**{m.__tablename__: 0 for m in P2_TABLES}, "fact_index_dir": False}
    assert not (env.ctx["memory_index"].root / a).exists()
    assert not any(k.startswith(a) for k in env.ctx["memory_index"].cached_keys())
    # the other client is untouched
    assert env.counts(b) == before
    # the tombstone refuses re-extraction
    assert env.c.post(f"/memory/clients/{a}/extract", headers=env.h()).status_code == 404


# ─── entities, event dates ───────────────────────────────────────────────────
def _single_user_env(tmp_path, script):
    app, ctx, fake = _env(tmp_path, script=script)
    c = TestClient(app)
    c.__enter__()

    async def setup():
        async with ctx["session_factory"]() as db:
            db.add(UserModel(user_id="alice", display_name="a"))
            await db.commit()
            return {"A": await tk.issue_token(db, "a", "alice")}
    return app, c, Env(c, ctx, fake, c.portal.call(setup))


def test_entity_aliases_merge_and_every_mention_survives_the_graph(tmp_path):
    script = {
        "Plan": [CandidateFact("document", "提到Plan B", "我们先看看Plan B的条款", entities=("Plan B",))],
        "plan": [CandidateFact("document", "提到plan b", "我觉得plan b的条款可以", entities=("plan  b",))],
    }
    app, c, e = _single_user_env(tmp_path, script)
    try:
        cid = e.client()
        e.add(cid, "律师：我们先看看Plan B的条款。\n客户：好。\n", A_TIME)
        e.add(cid, "客户：我觉得plan b的条款可以。\n律师：好。\n", B_TIME)
        g = e.get(cid, "graph")
        ents = [n for n in g["nodes"] if n["kind"] == "entity"]
        assert len(ents) == 1 and sorted(ents[0]["aliases"]) == ["Plan B", "plan b"]
        # both facts keep their edge to the one entity: no mention was dropped
        assert sum(1 for x in g["edges"] if x["kind"] == "mentions") == 2
        assert g["dropped_at_read"] == 0
    finally:
        c.__exit__(None, None, None)
        app.dependency_overrides.clear()


def test_orphan_entities_are_removed_on_re_extraction(tmp_path):
    script = {"方案B": [CandidateFact("client_statement", "x", "我不同意这个价格，太高了", entities=("方案B",))]}
    app, c, e = _single_user_env(tmp_path, script)
    try:
        cid = e.client()
        e.add(cid, S_A, A_TIME)
        assert e.counts(cid)["memory_entities"] == 1          # control
        script["方案B"] = [CandidateFact("client_statement", "x", "我不同意这个价格，太高了")]
        assert e.c.post(f"/memory/clients/{cid}/extract", headers=e.h()).status_code == 200
        n = e.counts(cid)
        assert n["memory_entities"] == 0 and n["memory_fact_entities"] == 0 and n["memory_facts"] == 1
    finally:
        c.__exit__(None, None, None)
        app.dependency_overrides.clear()


def test_timeline_uses_event_date_when_given(tmp_path):
    script = {
        "买的": [CandidateFact("client_statement", "2019年买房", "这套房子是2019年买的", event_date=date(2019, 5, 1))],
        "过户": [CandidateFact("client_statement", "要过户", "我想下个月办过户手续")],
    }
    app, c, e = _single_user_env(tmp_path, script)
    try:
        cid = e.client()
        e.add(cid, "客户：我想下个月办过户手续。\n律师：好。\n", A_TIME)
        e.add(cid, "客户：这套房子是2019年买的。\n律师：明白。\n", B_TIME)   # said later, about earlier
        items = e.get(cid, "timeline")["items"]
        assert [(i["time"], i["time_basis"]) for i in items] == [("2019-05-01", "event_date"),
                                                                 ("2026-01-10", "stated_at")]
        assert items[0]["stated_at"].startswith("2026-03-05")
    finally:
        c.__exit__(None, None, None)
        app.dependency_overrides.clear()
