"""Client memory P2, provider "submitted": the model runs OUTSIDE the backend.

  GET  /memory/clients/{id}/sessions/{sid}/extraction-input  -> the exact OpenAI prompt
  POST /memory/clients/{id}/extract-submitted                -> the raw replies, validated

The submitted reply must be treated EXACTLY like an OpenAI reply. The central test runs
the same raw JSON through the OpenAI extractor (stub client, no network) and through
extract-submitted, in two separate apps, and compares the kept facts and drop counts.
Every refusal (409 / 404 / 413 / 422) has a control that is accepted. No network.
"""
from __future__ import annotations

import json
from datetime import timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db.models import (
    MemoryEntityModel, MemoryExtractionRunModel, MemoryFactEntityModel, MemoryFactModel,
    MemoryLinkModel, MemorySessionModel, UserModel,
)
from app.memory import extraction as ex
from app.memory import tokens as tk
from app.memory.extraction import OpenAIFactExtractor, SessionInput, get_client_memory_extractor
from tests._client_memory_fakes import make_app

P2_TABLES = (MemoryFactModel, MemoryEntityModel, MemoryFactEntityModel, MemoryLinkModel,
             MemoryExtractionRunModel)
S_A = ("客户：关于方案B，我不同意这个价格，太高了。\n"
       "律师：我建议先申请行政复议，期限是2026-02-01之前。\n")
S_B = ("客户：方案B的价格我现在同意了，可以签。\n"
       "律师：好的，我会在2026-03-20之前起草协议。\n")
A_TIME, B_TIME = "2026-01-10T09:00:00+00:00", "2026-03-05T09:00:00+00:00"
PV = ex.OPENAI_PROMPT_VERSION
SUB_MODEL = "claude-test-model"

P_A = json.dumps({"facts": [
    {"type": "client_statement", "text": "客户不同意方案B的价格", "quote": "我不同意这个价格，太高了",
     "speaker": "客户", "subject": "方案B价格", "exclusive": True, "entities": ["方案B", "不存在的公司"]},
    {"type": "lawyer_opinion", "text": "律师建议先申请行政复议", "quote": "我建议先申请行政复议",
     "speaker": "律师", "subject": "方案B价格", "exclusive": True},
    {"type": "deadline_todo", "text": "复议申请期限", "quote": "期限是2026-02-01之前", "speaker": "律师",
     "due_date": "2026-02-01", "subject": "复议期限", "exclusive": True},
    {"type": "client_statement", "text": "编造", "quote": "客户说他从来没有去过上海那套房子"},  # not in text
    {"type": "client_statement", "text": "太短", "quote": "太高了"},                       # too short
    {"type": "lawyer_opinion", "text": "无引文"},                                         # malformed
    {"type": "client_statement", "text": "错的说话人", "quote": "我建议先申请行政复议",
     "speaker": "客户"},                                                                 # speaker_mismatch
    {"type": "lawyer_opinion", "text": "客户的话当律师意见", "quote": "我不同意这个价格"},  # role_not_allowed
]}, ensure_ascii=False)
P_B = json.dumps({"facts": [
    {"type": "client_statement", "text": "客户同意方案B的价格", "quote": "方案B的价格我现在同意了",
     "speaker": "客户", "subject": "方案B价格", "exclusive": True, "entities": ["方案B"]},
    {"type": "deadline_todo", "text": "起草协议", "quote": "我会在2026-03-20之前起草协议", "speaker": "律师",
     "due_date": "2026-03-20", "subject": "起草协议", "exclusive": True},
]}, ensure_ascii=False)
P_B_NO_STATEMENT = json.dumps({"facts": [
    {"type": "deadline_todo", "text": "起草协议", "quote": "我会在2026-03-20之前起草协议", "speaker": "律师",
     "due_date": "2026-03-20", "subject": "起草协议", "exclusive": True},
]}, ensure_ascii=False)
BY_MARKER = {"不同意这个价格": P_A, "现在同意了": P_B}


class _RoutingCompletions:
    """OpenAI chat.completions stub: answers with the payload whose marker is in the
    record, and records every call's messages."""

    def __init__(self, by_marker):
        self.by_marker, self.calls = by_marker, []

    async def create(self, **kw):
        self.calls.append(kw)
        user = kw["messages"][1]["content"]
        content = next(p for m, p in self.by_marker.items() if m in user)
        msg = type("M", (), {"content": content})
        return type("R", (), {"choices": [type("C", (), {"message": msg})]})


class Env:
    def __init__(self, c, ctx, toks):
        self.c, self.ctx, self.toks = c, ctx, toks

    def h(self, t="A"):
        return {"Authorization": f"Bearer {self.toks[t][1]}"}

    def client(self, t="A"):
        r = self.c.post("/memory/clients", json={"display_name": "客户"}, headers=self.h(t))
        assert r.status_code == 201, r.text
        return r.json()["client_id"]

    def add(self, cid, text, when, t="A"):
        r = self.c.post(f"/memory/clients/{cid}/sessions",
                        json={"text": text, "source_type": "client_conversation", "occurred_at": when},
                        headers=self.h(t))
        assert r.status_code == 201, r.text
        return r.json()

    def get(self, cid, path, t="A"):
        r = self.c.get(f"/memory/clients/{cid}/{path}", headers=self.h(t))
        assert r.status_code == 200, r.text
        return r.json()

    def input(self, cid, sid, t="A"):
        return self.c.get(f"/memory/clients/{cid}/sessions/{sid}/extraction-input", headers=self.h(t))

    def submit(self, cid, payloads, t="A", model=SUB_MODEL, prompt_version=PV):
        return self.c.post(f"/memory/clients/{cid}/extract-submitted", headers=self.h(t),
                           json={"model": model, "prompt_version": prompt_version, "payloads": payloads})

    def db(self, fn):
        async def go():
            async with self.ctx["session_factory"]() as s:
                return await fn(s)
        return self.c.portal.call(go)

    def counts(self, cid) -> dict:
        async def go(s):
            return {m.__tablename__: (await s.execute(select(func.count()).select_from(m)
                                                      .where(m.client_id == cid))).scalar_one()
                    for m in P2_TABLES}
        return self.db(go)


def _settings(provider, enabled=True, **over):
    kw = dict(client_memory_require_token=True)
    if enabled:
        kw.update(client_memory_extraction_enabled=True, client_memory_extraction_provider=provider)
        if provider != "submitted":
            kw["client_memory_extraction_model"] = "model-under-test"
    kw.update(over)
    return kw


def _open(tmp_path, provider="submitted", enabled=True, override=None, **over):
    """(app, ctx) with the given provider; `override` replaces the extractor dependency."""
    app, ctx = make_app(tmp_path, **_settings(provider, enabled, **over))
    if override is not None:
        app.dependency_overrides[get_client_memory_extractor] = lambda: override
    return app, ctx


def _tokens(c, ctx):
    async def setup():
        async with ctx["session_factory"]() as db:
            for u in ("alice", "bob"):
                db.add(UserModel(user_id=u, display_name=u))
            await db.commit()
            return {"A": await tk.issue_token(db, "a", "alice"),
                    "B": await tk.issue_token(db, "b", "bob")}
    return c.portal.call(setup)


@pytest.fixture
def sub(tmp_path):
    """An app under provider "submitted" (the REAL dependency, no override)."""
    app, ctx = _open(tmp_path)
    with TestClient(app) as c:
        yield Env(c, ctx, _tokens(c, ctx))
    app.dependency_overrides.clear()


def _fact_key(f):
    return (f["fact_type"], f["text"], f["quote"], f["quote_start"], f["quote_end"], f["speaker"],
            f["speaker_role"], f["subject"], f["due_date"], f["event_date"], f["exclusive"],
            f["status"], tuple(f["entities"]), f["stated_at"])


def _facts_view(env, cid):
    facts = env.get(cid, "facts")["facts"]
    q = {f["fact_id"]: f["quote"] for f in facts}
    keys = sorted(_fact_key(f) for f in facts)
    links = sorted((q[f["fact_id"]], q[s]) for f in facts for s in f["supersedes"])
    return facts, keys, links


_REPORT_KEYS = ("sessions", "candidates", "kept", "dropped", "dropped_by_quote_check",
                "entities_dropped")


# ─── equivalence ─────────────────────────────────────────────────────────────
def test_same_payload_openai_and_submitted_give_identical_facts_and_drops(tmp_path):
    # Arm 1: the OpenAI extractor (stub client), extraction on session add.
    (tmp_path / "oa").mkdir()
    comp = _RoutingCompletions(BY_MARKER)
    stub = type("Cl", (), {"chat": type("Ch", (), {"completions": comp})})
    oa_ex = OpenAIFactExtractor("model-under-test", "k", 10, client=stub)
    app1, ctx1 = _open(tmp_path / "oa", provider="openai", override=oa_ex)
    with TestClient(app1) as c1:
        e1 = Env(c1, ctx1, _tokens(c1, ctx1))
        cid1 = e1.client()
        ra, rb = e1.add(cid1, S_A, A_TIME), e1.add(cid1, S_B, B_TIME)
        assert ra["extraction"]["status"] == "ok" and rb["extraction"]["status"] == "ok"
        oa_reports = [ra["extraction"]["report"], rb["extraction"]["report"]]
        oa_facts, oa_keys, oa_links = _facts_view(e1, cid1)
    app1.dependency_overrides.clear()

    # Arm 2: extract-submitted, the same raw payloads, real "submitted" dependency.
    (tmp_path / "sub").mkdir()
    app2, ctx2 = _open(tmp_path / "sub")
    with TestClient(app2) as c2:
        e2 = Env(c2, ctx2, _tokens(c2, ctx2))
        cid2 = e2.client()
        sa, sb = e2.add(cid2, S_A, A_TIME), e2.add(cid2, S_B, B_TIME)
        assert sa["extraction"] == {"status": "submit_only", "report": None, "error": None}
        assert e2.counts(cid2)["memory_facts"] == 0          # nothing extracted on add
        sub_reports, inputs = [], []
        for s, payload in ((sa, P_A), (sb, P_B)):
            r = e2.input(cid2, s["session_id"])
            assert r.status_code == 200, r.text
            inputs.append(r.json()["messages"])
            r = e2.submit(cid2, {s["session_id"]: payload})
            assert r.status_code == 200, r.text
            sub_reports.append(r.json())
        sub_facts, sub_keys, sub_links = _facts_view(e2, cid2)
        runs = e2.db(lambda s: _all(s, MemoryExtractionRunModel, cid2))
        db_facts = e2.db(lambda s: _all(s, MemoryFactModel, cid2))

    # The prompt the outside model got is the prompt the OpenAI extractor sent.
    assert [c["messages"] for c in comp.calls] == inputs
    # Same drops, reason by reason, per session.
    for o, s in zip(oa_reports, sub_reports):
        assert {k: o[k] for k in _REPORT_KEYS} == {k: s[k] for k in _REPORT_KEYS}
    assert oa_reports[0]["dropped"] == {"quote_not_found": 1, "quote_too_short": 1, "malformed": 1,
                                        "speaker_mismatch": 1, "role_not_allowed": 1}
    assert oa_reports[0]["dropped_by_quote_check"] == 2 and oa_reports[0]["entities_dropped"] == 1
    # Same kept facts (type, text, quote span, speaker, subject, due date, status, ...)
    assert oa_keys == sub_keys and len(sub_keys) == 5
    assert oa_links == sub_links == [("方案B的价格我现在同意了", "我不同意这个价格，太高了")]
    # Provenance: recorded like any extractor, with the submitter's model name.
    assert {json.dumps(f["extractor"], sort_keys=True) for f in oa_facts} == {
        json.dumps({"provider": "openai", "model": "model-under-test", "version": PV}, sort_keys=True)}
    assert {(f["extractor"]["provider"], f["extractor"]["model"], f["extractor"]["version"])
            for f in sub_facts} == {("submitted", SUB_MODEL, PV)}
    assert {(r.extractor_provider, r.extractor_model, r.extractor_version) for r in runs} == {
        ("submitted", SUB_MODEL, PV)} and len(runs) == 2
    assert {(f.extractor_provider, f.extractor_model) for f in db_facts} == {("submitted", SUB_MODEL)}


async def _all(s, model, cid):
    return list((await s.execute(select(model).where(model.client_id == cid))).scalars())


def test_quote_check_still_bites_on_submitted_payloads(sub):
    cid = sub.client()
    sid = sub.add(cid, S_A, A_TIME)["session_id"]
    bad = json.dumps({"facts": [{"type": "client_statement", "text": "编造",
                                 "quote": "我完全同意这个价格，一点也不高"}]}, ensure_ascii=False)
    r = sub.submit(cid, {sid: bad})
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["dropped_by_quote_check"] == 1 and rep["kept"] == 0 and rep["facts_total"] == 0
    assert sub.counts(cid)["memory_facts"] == 0
    # control: only the quote changed (now verbatim) -> kept
    good = bad.replace("我完全同意这个价格，一点也不高", "我不同意这个价格，太高了")
    rep = sub.submit(cid, {sid: good}).json()
    assert rep["dropped_by_quote_check"] == 0 and rep["kept"] == 1
    assert sub.counts(cid)["memory_facts"] == 1


@pytest.mark.parametrize("bad", ["Sure! Here are the facts: 我不同意这个价格，太高了", "[]", P_A[:-5], "[" * 100_000],
                         ids=["prose", "bare list", "cut off", "nested"])
def test_unreadable_payload_is_refused_and_keeps_what_was_stored(sub, bad):
    cid = sub.client()
    sa, sb = sub.add(cid, S_A, A_TIME)["session_id"], sub.add(cid, S_B, B_TIME)["session_id"]
    assert sub.submit(cid, {sa: P_A}).status_code == 200
    before = sub.counts(cid)
    r = sub.submit(cid, {sa: bad, sb: P_B})
    assert r.status_code == 422 and "1 payload" in r.json()["detail"]
    assert sub.counts(cid) == before and before["memory_facts"] == 3
    assert sub.submit(cid, {sa: '{"facts": []}'}).status_code == 200       # control: "no facts" is an answer
    assert sub.counts(cid)["memory_facts"] == 0


LETTER = """致：顾阿姨、钱老师
发件：林律师
日期：2026年6月16日
事由：关于规划公示异议期限的更正

一、公示异议期限：以6月29日为准
这个说法不准确，请以本函为准。公示期到6月29日（星期一）结束。
"""


@pytest.mark.parametrize("source_type,kind,kept,role", [
    ("lawyer_message", "lawyer_opinion", 1, "lawyer"), ("lawyer_message", "client_statement", 0, None),
    ("manual_note", "lawyer_opinion", 1, "unknown"), ("manual_note", "client_statement", 0, None),
    ("assistant_reply", "lawyer_opinion", 0, None)])
def test_headings_of_a_letter_are_not_speakers(source_type, kind, kept, role):
    from datetime import datetime

    from app.memory.extraction import CandidateFact, ExtractionOutput, turn_spans, validate_candidates
    assert len(turn_spans(LETTER)) >= 2                                     # they do look like turns
    s = SessionInput("s", LETTER, source_type, datetime(2026, 6, 16), turn_spans(LETTER))
    out = ExtractionOutput([CandidateFact(kind, "异议期到6月29日", "公示期到6月29日（星期一）结束", speaker="林律师"
                                          if source_type == "lawyer_message" else None)])
    rep = validate_candidates(s, out, min_quote_chars=8, lawyer_labels=["律师"], assistant_labels=["助理"])
    assert len(rep.kept) == kept and [f.speaker_role for f in rep.kept] == [role] * kept


QUOTING = """宋先生：
日期：2026年6月16日
对方来函转述如下：
卢先生：要么四百八十万，要么退还定金，协议作废。
我的意见：不要口头答应任何加价。
"""


def _one(text, source_type, kind, quote, speaker):
    from datetime import datetime

    from app.memory.extraction import CandidateFact, ExtractionOutput, turn_spans, validate_candidates
    rep = validate_candidates(SessionInput("s", text, source_type, datetime(2026, 6, 16), turn_spans(text)),
                              ExtractionOutput([CandidateFact(kind, "x", quote, speaker=speaker)]), min_quote_chars=8,
                              lawyer_labels=["律师"], assistant_labels=["助理"])
    return [f.speaker_role for f in rep.kept]


def test_someone_elses_words_in_a_letter_are_not_the_lawyers():
    demand, own = "要么四百八十万，要么退还定金", "不要口头答应任何加价"
    for source in ("lawyer_message", "manual_note"):
        assert _one(QUOTING, source, "lawyer_opinion", demand, "卢先生") == []
        assert _one(QUOTING, source, "deadline_todo", demand, "卢先生") == ["unknown"]
    assert _one(QUOTING, "assistant_reply", "deadline_todo", demand, "卢先生") == ["unknown"]
    assert _one(QUOTING, "lawyer_message", "lawyer_opinion", own, None) == ["lawyer"]            # controls
    assert _one(QUOTING, "lawyer_message", "lawyer_opinion", own, "林律师") == ["lawyer"]


def test_a_note_in_brackets_does_not_hide_the_speaker():
    text = ("林律师：修复报价是多少？\n黄女士（插话）：装修公司估的是一万八千五，单子在我手机里。\n"
            "林律师：好，请尽快发给我一份。\nLi (phone): I will send it tomorrow morning.\n")
    q = "装修公司估的是一万八千五"
    for speaker in ("黄女士（插话）", "黄女士", None):
        assert _one(text, "client_conversation", "client_statement", q, speaker) == ["client"]
    assert _one(text, "client_conversation", "client_statement", q, "林律师") == []               # control: wrong name
    assert _one(text, "client_conversation", "lawyer_opinion", q, None) == []                    # was the lawyer's turn
    assert _one(text, "client_conversation", "client_statement", "I will send it tomorrow", "Li (phone)") == ["client"]


def test_a_role_in_the_brackets_counts():
    text = "黄女士：我想问问押金的事情。\n林志远（律师）：我建议先不要签这份协议。\n黄女士（打断律师）：可是我已经签过字了呀。\n"
    own, cut_in = "我建议先不要签这份协议", "可是我已经签过字了呀"
    assert _one(text, "client_conversation", "client_statement", own, "林志远（律师）") == []
    assert _one(text, "client_conversation", "lawyer_opinion", own, "林志远（律师）") == ["lawyer"]
    assert _one(text, "client_conversation", "client_statement", cut_in, "黄女士（打断律师）") == []
    assert _one(text, "client_conversation", "deadline_todo", cut_in, None) == ["unknown"]


@pytest.mark.parametrize("who,role", [("对方律师", "unknown"), ("贾律师", "lawyer"), ("卢先生", "unknown")])
def test_quoted_words_in_a_letter_keep_the_name(who, role):
    from datetime import datetime

    from app.memory.extraction import CandidateFact, ExtractionOutput, turn_spans, validate_candidates
    text = f"日期：2026年6月16日\n{who}：请在六月二十号之前退还全部定金。\n"

    def kept(kind, speaker):
        rep = validate_candidates(
            SessionInput("s", text, "lawyer_message", datetime(2026, 6, 16), turn_spans(text)),
            ExtractionOutput([CandidateFact(kind, "x", "请在六月二十号之前退还全部定金", speaker=speaker)]),
            min_quote_chars=8, lawyer_labels=["律师"], assistant_labels=["助理"])
        return [(f.speaker_role, f.speaker) for f in rep.kept]
    assert kept("deadline_todo", who) == [(role, who)]
    assert kept("lawyer_opinion", who) == ([(role, who)] if role == "lawyer" else [])
    assert kept("deadline_todo", "不在信里的人") == [("unknown", None)]                    # an invented name is not stored
    long = f"日期：2026年6月16日 {who}：请在六月二十号之前退还全部定金。"                          # in the text, but no name
    assert [s for _, s in kept("deadline_todo", long)] == [None]


def test_unknown_speaker_gives_an_opinion_only_in_a_note():
    text, quote = "我觉得五十万就可以了，官司肯定赢，材料不用准备。", "官司肯定赢，材料不用准备"
    assert _one(text, "client_conversation", "lawyer_opinion", quote, None) == []
    assert _one("开场白：无\n" + text, "client_conversation", "lawyer_opinion", quote, None) == []
    assert _one(text, "manual_note", "lawyer_opinion", quote, None) == ["unknown"]


# ─── 409: provider gate, disabled, stale prompt ──────────────────────────────
def test_extract_is_409_under_submitted(sub):
    cid = sub.client()
    sub.add(cid, S_A, A_TIME)
    r = sub.c.post(f"/memory/clients/{cid}/extract", headers=sub.h())
    assert r.status_code == 409 and "submit-only" in r.json()["detail"]
    assert sub.counts(cid)["memory_facts"] == 0


@pytest.mark.parametrize("provider", ["openai", "fake"])
def test_extract_submitted_is_409_unless_provider_is_submitted(tmp_path, provider):
    app, ctx = _open(tmp_path, provider=provider)
    with TestClient(app) as c:
        e = Env(c, ctx, _tokens(c, ctx))
        cid = e.client()
        if provider == "fake":
            sid = e.add(cid, S_A, A_TIME)["session_id"]       # fake extracts on add
        else:
            # openai would call out on add: insert the session without extraction
            sid = _insert_session(e, cid, S_A)
        before = e.counts(cid)
        r = e.submit(cid, {sid: P_A})
        assert r.status_code == 409 and "submitted" in r.json()["detail"], r.text
        assert e.counts(cid) == before
        # extraction-input works under any provider
        assert e.input(cid, sid).status_code == 200
    app.dependency_overrides.clear()


def _insert_session(e, cid, text):
    """A session row without going through POST .../sessions (no extraction call)."""
    from datetime import datetime, timezone

    from app.memory import service as svc

    async def go(s):
        sid = svc.new_id()
        s.add(MemorySessionModel(session_id=sid, client_id=cid, text=text,
                                 source_type="client_conversation",
                                 occurred_at=datetime(2026, 1, 10, 9, tzinfo=timezone.utc)))
        await s.commit()
        return sid
    return e.db(go)


def test_extraction_disabled_is_409_on_both_new_routes(tmp_path):
    app, ctx = _open(tmp_path, enabled=False)
    with TestClient(app) as c:
        e = Env(c, ctx, _tokens(c, ctx))
        cid = e.client()
        sid = e.add(cid, S_A, A_TIME)["session_id"]
        for r in (e.input(cid, sid), e.submit(cid, {sid: P_A})):
            assert r.status_code == 409 and "CLIENT_MEMORY_EXTRACTION_ENABLED" in r.text
        assert e.counts(cid)["memory_facts"] == 0
    app.dependency_overrides.clear()


def test_stale_prompt_version_is_409(sub):
    cid = sub.client()
    sid = sub.add(cid, S_A, A_TIME)["session_id"]
    for stale in ("openai-v0", "openai-v1 ", "x"):
        r = sub.submit(cid, {sid: P_A}, prompt_version=stale)
        assert r.status_code == 409 and "Stale prompt" in r.json()["detail"], (stale, r.text)
    assert sub.counts(cid)["memory_facts"] == 0
    assert sub.submit(cid, {sid: P_A}).status_code == 200          # control: current version
    assert sub.input(cid, sid).json()["prompt_version"] == PV


# ─── 404: session ownership, foreign token ───────────────────────────────────
def test_session_of_another_client_is_404_and_writes_nothing(sub):
    c1, c2 = sub.client(), sub.client()                    # same owner, same token
    s1 = sub.add(c1, S_A, A_TIME)["session_id"]
    s2 = sub.add(c2, S_B, B_TIME)["session_id"]
    for payloads in ({s2: P_B}, {s1: P_A, s2: P_B}, {"f" * 32: P_A}):
        r = sub.submit(c1, payloads)
        assert r.status_code == 404 and r.json() == {"detail": "Session not found"}, r.text
        assert s2 not in r.text
    r = sub.input(c1, s2)
    assert r.status_code == 404 and "方案B的价格" not in r.text
    assert sub.counts(c1)["memory_facts"] == 0 and sub.counts(c2)["memory_facts"] == 0
    # control: own session of each client is accepted
    assert sub.submit(c1, {s1: P_A}).status_code == 200
    assert sub.submit(c2, {s2: P_B}).status_code == 200


def test_foreign_token_is_404_on_both_new_routes(sub):
    ca, cb = sub.client("A"), sub.client("B")
    sa = sub.add(ca, S_A, A_TIME, t="A")["session_id"]
    for r in (sub.input(ca, sa, t="B"), sub.submit(ca, {sa: P_A}, t="B")):
        assert r.status_code == 404 and r.json() == {"detail": "Client not found"}, r.text
    assert sub.counts(ca)["memory_facts"] == 0
    # B's own client, A's session id: still 404 (session ownership)
    r = sub.submit(cb, {sa: P_A}, t="B")
    assert r.status_code == 404
    # control: the owner's token works
    assert sub.input(ca, sa).status_code == 200
    assert sub.submit(ca, {sa: P_A}).status_code == 200


# ─── 413 / 422: limits ───────────────────────────────────────────────────────
def test_payload_and_session_limits(sub):
    cid = sub.client()
    sid = sub.add(cid, S_A, A_TIME)["session_id"]
    limit = sub.ctx["settings"].client_memory_submit_max_payload_chars
    assert limit == 200_000
    big = P_A + " " * (limit - len(P_A) + 1)
    r = sub.submit(cid, {sid: big})
    assert r.status_code == 413, r.text
    assert sub.counts(cid)["memory_facts"] == 0
    # control: exactly at the limit is accepted (and still valid JSON)
    assert sub.submit(cid, {sid: big[:-1]}).status_code == 200
    # > 50 sessions -> 422 (before any ownership lookup), empty -> 422
    many = {f"{i:032x}": "{}" for i in range(51)}
    r = sub.submit(cid, many)
    assert r.status_code == 422 and "CLIENT_MEMORY_SUBMIT_MAX_SESSIONS" in r.text
    assert sub.submit(cid, {}).status_code == 422
    # control: 50 sessions passes the count check (then 404: not this client's)
    assert sub.submit(cid, dict(list(many.items())[:50])).status_code == 404
    # model: 1..100 chars, not blank
    for m in ("", "  ", "m" * 101):
        assert sub.submit(cid, {sid: P_A}, model=m).status_code == 422, m
    assert sub.submit(cid, {sid: P_A}, model="m" * 100).status_code == 200


def test_limits_are_settings(tmp_path):
    app, ctx = _open(tmp_path, client_memory_submit_max_sessions=1,
                     client_memory_submit_max_payload_chars=len(P_A))
    with TestClient(app) as c:
        e = Env(c, ctx, _tokens(c, ctx))
        cid = e.client()
        sa, sb = e.add(cid, S_A, A_TIME)["session_id"], e.add(cid, S_B, B_TIME)["session_id"]
        assert e.submit(cid, {sa: P_A, sb: P_B}).status_code == 422
        assert e.submit(cid, {sa: P_A + " "}).status_code == 413
        assert e.submit(cid, {sa: P_A}).status_code == 200
    app.dependency_overrides.clear()


# ─── extraction-input ────────────────────────────────────────────────────────
def _as_utc(dt):
    # SQLite returns naive datetimes; the stored instant is UTC (test inputs are +00:00).
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _expected_messages(env, cid, sid):
    """Independent rebuild: the stored session row + the subjects of the facts in the DB."""
    async def go(s):
        row = (await s.execute(select(MemorySessionModel).where(
            MemorySessionModel.session_id == sid))).scalar_one()
        subs = sorted({f.subject for f in await _all(s, MemoryFactModel, cid) if f.subject})
        return OpenAIFactExtractor.build_messages(SessionInput(
            row.session_id, row.text, row.source_type, _as_utc(row.occurred_at),
            ex.turn_spans(row.text), tuple(subs))), subs
    return env.db(go)


def test_extraction_input_is_build_messages_with_known_subjects(sub):
    cid = sub.client()
    sa, sb = sub.add(cid, S_A, A_TIME)["session_id"], sub.add(cid, S_B, B_TIME)["session_id"]
    r = sub.input(cid, sb).json()
    want, subs = _expected_messages(sub, cid, sb)
    assert subs == [] and r == {"session_id": sb, "prompt_version": PV, "messages": want,
                                "too_long": False}
    assert "KNOWN SUBJECTS: []" in r["messages"][1]["content"] and S_B in r["messages"][1]["content"]
    assert r["messages"][0]["content"] == ex._SYSTEM_PROMPT

    assert sub.submit(cid, {sa: P_A}).status_code == 200
    r = sub.input(cid, sb).json()
    want, subs = _expected_messages(sub, cid, sb)
    assert subs == ["复议期限", "方案B价格"] and r["messages"] == want
    assert 'KNOWN SUBJECTS: ["复议期限", "方案B价格"]' in r["messages"][1]["content"]
    # unknown session -> 404
    assert sub.input(cid, "0" * 32).status_code == 404


def test_extraction_input_too_long(tmp_path):
    app, ctx = _open(tmp_path, client_memory_extraction_max_chars=len(S_A))
    with TestClient(app) as c:
        e = Env(c, ctx, _tokens(c, ctx))
        cid = e.client()
        long_ = e.add(cid, S_A + "客户：再补充一句。\n", A_TIME)["session_id"]
        ok = e.add(cid, S_A, B_TIME)["session_id"]             # exactly at the limit: control
        r = e.input(cid, long_).json()
        assert r["too_long"] is True and r["messages"] == []
        r = e.input(cid, ok).json()
        assert r["too_long"] is False and len(r["messages"]) == 2
        # a too-long session submitted anyway is not sent through: session_too_long
        rep = e.submit(cid, {long_: P_A}).json()
        assert rep["dropped"] == {"session_too_long": 1} and rep["kept"] == 0
    app.dependency_overrides.clear()


# ─── partial submit ──────────────────────────────────────────────────────────
def test_partial_submit_keeps_other_sessions_and_recomputes_supersession(sub):
    cid = sub.client()
    sa, sb = sub.add(cid, S_A, A_TIME)["session_id"], sub.add(cid, S_B, B_TIME)["session_id"]
    assert sub.submit(cid, {sa: P_A, sb: P_B}).status_code == 200
    facts = sub.get(cid, "facts")["facts"]
    a_ids = sorted(f["fact_id"] for f in facts if f["session_id"] == sa)
    by = {f["quote"]: f for f in facts}
    assert by["我不同意这个价格，太高了"]["status"] == "superseded"

    # Re-submit session B only, now without the client's new statement.
    rep = sub.submit(cid, {sb: P_B_NO_STATEMENT}).json()
    assert rep["sessions"] == 1 and rep["kept"] == 1 and rep["facts_total"] == 4
    facts = sub.get(cid, "facts")["facts"]
    assert sorted(f["fact_id"] for f in facts if f["session_id"] == sa) == a_ids   # untouched
    by = {f["quote"]: f for f in facts}
    old = by["我不同意这个价格，太高了"]
    assert old["status"] == "active" and old["superseded_by"] == []        # recomputed
    assert "方案B的价格我现在同意了" not in by and rep["links_total"] == 0

    # And back: B's statement again supersedes A's, whose facts are still the same rows.
    rep = sub.submit(cid, {sb: P_B}).json()
    assert rep["links_total"] == 1
    by = {f["quote"]: f for f in sub.get(cid, "facts")["facts"]}
    assert by["我不同意这个价格，太高了"]["fact_id"] in a_ids
    assert by["我不同意这个价格，太高了"]["superseded_by"] == [by["方案B的价格我现在同意了"]["fact_id"]]


# ─── settings ────────────────────────────────────────────────────────────────
def test_submitted_needs_no_model_and_builds_no_extractor():
    from app.config import Settings
    s = Settings(_env_file=None, client_memory_extraction_enabled=True,
                 client_memory_extraction_provider="submitted")
    assert s.client_memory_extraction_model == ""
    built = ex.build_extractor(s)
    assert isinstance(built, ex.SubmitOnly) and built.provider == "submitted"
    # control: the other providers still refuse an empty model
    for p in ("openai", "fake"):
        with pytest.raises(ValueError, match="CLIENT_MEMORY_EXTRACTION_MODEL"):
            Settings(_env_file=None, client_memory_extraction_enabled=True,
                     client_memory_extraction_provider=p)


async def test_submit_only_marker_never_extracts():
    with pytest.raises(ex.ExtractionUnavailable):
        await ex.SubmitOnly().extract(SessionInput("s", S_A, "client_conversation", None))
