"""Client memory, CLIENT_MEMORY_LINK_SOURCE=submitted: which statement replaces which is
decided by an outside model that sees ALL of a client's facts.

  GET  /memory/clients/{id}/links-input      -> numbered facts, prompt, digest of the fact list
  POST /memory/clients/{id}/links-submitted  -> the raw reply; replaces the client's links

Every refusal has a control that is accepted. No network.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.memory import extraction as ex
from tests.test_client_memory_p2_submitted import A_TIME, B_TIME, P_A, P_B, S_A, S_B, Env, _open, _tokens


@pytest.fixture
def env(tmp_path, request):
    source = getattr(request, "param", "submitted")
    app, ctx = _open(tmp_path, client_memory_link_source=source)
    with TestClient(app) as c:
        yield Env(c, ctx, _tokens(c, ctx))


def _filled(env):
    cid = env.client()
    sa, sb = env.add(cid, S_A, A_TIME)["session_id"], env.add(cid, S_B, B_TIME)["session_id"]
    r = env.submit(cid, {sa: P_A, sb: P_B})
    assert r.status_code == 200, r.text
    return cid, sa, sb


def _numbers(inp) -> dict[str, int]:
    return {d["text"]: d["no"] for d in map(json.loads, inp["messages"][1]["content"].splitlines())}


def _send(env, cid, inp, pairs, t="A", **over):
    """A pair [old, new] of numbers is short for {"old", "new", "kind": "full"}."""
    if isinstance(pairs, list):
        pairs = [{"old": p[0], "new": p[1], "kind": "full"} if isinstance(p, list) and all(type(x) is int for x in p)
                 else p for p in pairs]
    body = {"model": "claude-test-model", "prompt_version": inp["prompt_version"], "facts_digest": inp["facts_digest"],
            "payload": pairs if isinstance(pairs, str) else json.dumps({"pairs": pairs})}
    return env.c.post(f"/memory/clients/{cid}/links-submitted", headers=env.h(t), json={**body, **over})


def _links(env, cid):
    fs = env.get(cid, "facts")["facts"]
    text = {f["fact_id"]: f["text"] for f in fs}
    return ({(text[o], f["text"]) for f in fs for o in f["supersedes"]},
            {f["text"] for f in fs if f["status"] == "superseded"})


OLD, NEW, OPINION = "客户不同意方案B的价格", "客户同意方案B的价格", "律师建议先申请行政复议"
DEADLINE = "复议申请期限"


def test_extraction_writes_no_links_and_the_reply_does(env):
    cid, *_ = _filled(env)
    assert _links(env, cid) == (set(), set())
    inp = env.get(cid, "links-input")
    n = _numbers(inp)
    assert inp["facts"] == len(n) == 5 and inp["messages"][0]["content"] == ex.LINKS_SYSTEM_PROMPT
    r = _send(env, cid, inp, [[n[OLD], n[NEW]]])
    assert r.status_code == 200 and r.json()["links_total"] == 1 and r.json()["dropped"] == {}
    assert _links(env, cid) == ({(OLD, NEW)}, {OLD})
    r = _send(env, cid, inp, [])                       # the reply replaces everything
    assert r.status_code == 200 and _links(env, cid) == (set(), set())


@pytest.mark.parametrize("env", ["subject"], indirect=True)
def test_default_source_is_unchanged_and_refuses_submitted_links(env):
    cid, *_ = _filled(env)
    assert _links(env, cid) == ({(OLD, NEW)}, {OLD})
    assert env.c.get(f"/memory/clients/{cid}/links-input", headers=env.h()).status_code == 409
    r = _send(env, cid, {"prompt_version": ex.LINKS_PROMPT_VERSION, "facts_digest": "0" * 64}, [])
    assert r.status_code == 409 and _links(env, cid)[1] == {OLD}


def test_rules_hold_whatever_the_model_says(env):
    cid, *_ = _filled(env)
    inp = env.get(cid, "links-input")
    n = _numbers(inp)
    r = _send(env, cid, inp, [[n[NEW], n[OLD]], [n[OPINION], n[NEW]], [n[DEADLINE], n[NEW]], [n[OLD], 99], [0, 1], [n[OLD], n[OLD]],
                              ["1", 2], {"old": True, "new": 2}, [n[OLD], n[NEW]], [n[OLD], n[NEW]]])
    assert r.json()["dropped"] == {"not_newer": 2, "unknown_number": 2, "malformed": 2, "duplicate": 1}
    assert r.json()["by_relation"] == {"disputed": 2, "supersedes": 1}
    assert _links(env, cid) == ({(OLD, NEW)}, {OLD})
    assert DEADLINE in {f["text"] for f in env.get(cid, "open-items")["items"]}      # a client cannot close the lawyer's deadline


def test_an_unlabelled_speaker_cannot_close_the_lawyers_deadline(env):
    cid, *_ = _filled(env)
    text = "我听说复议期限好像不用管了，以后再讲吧，先放一放。"                       # no "Speaker:" line -> role unknown
    sid = env.add(cid, text, "2026-04-01T09:00:00+00:00")["session_id"]
    fact = {"type": "deadline_todo", "text": "期限不用管", "quote": "我听说复议期限好像不用管了"}
    assert env.submit(cid, {sid: json.dumps({"facts": [fact]}, ensure_ascii=False)}).json()["kept"] == 1
    inp = env.get(cid, "links-input")
    n = _numbers(inp)
    r = _send(env, cid, inp, [[n[DEADLINE], n["期限不用管"]]]).json()
    assert r["by_relation"] == {"disputed": 1} and r["dropped"] == {} and _links(env, cid) == (set(), set())
    assert DEADLINE in {f["text"] for f in env.get(cid, "open-items")["items"]}


def test_refusals_leave_the_stored_links_alone(env):
    cid, sa, sb = _filled(env)
    inp = env.get(cid, "links-input")
    n = _numbers(inp)
    assert _send(env, cid, inp, [[n[OLD], n[NEW]]]).status_code == 200
    before = _links(env, cid)
    assert _send(env, cid, inp, "no json").status_code == 422
    assert _send(env, cid, inp, '{"links": []}').status_code == 422
    assert _send(env, cid, inp, "[" * 100_000).status_code == 422
    assert _send(env, cid, inp, [], prompt_version="links-v0").status_code == 409
    assert _send(env, cid, inp, [], facts_digest="0" * 64).status_code == 409
    assert _send(env, cid, inp, [], t="B").status_code == 404
    assert _links(env, cid) == before
    env.add(cid, S_A.replace("方案B", "方案C"), "2026-04-01T09:00:00+00:00")          # a session without facts yet
    assert _send(env, cid, inp, [[n[OLD], n[NEW]]]).status_code == 200                # same facts: still valid


def test_reextraction_drops_only_the_links_it_touches(env):
    cid, sa, sb = _filled(env)
    sc = env.add(cid, S_A, "2026-02-01T09:00:00+00:00")["session_id"]
    assert env.submit(cid, {sc: P_A}).status_code == 200
    inp = env.get(cid, "links-input")
    rows = [json.loads(x) for x in inp["messages"][1]["content"].splitlines()]
    old = [d["no"] for d in rows if d["text"] == OLD]
    assert _send(env, cid, inp, [[old[0], old[1]], [old[1], _numbers(inp)[NEW]]]).json()["links_total"] == 2
    assert env.submit(cid, {sb: P_B}).status_code == 200             # NEW gets a new id: its link goes, the other stays
    links, _ = _links(env, cid)
    assert links == {(OLD, OLD)}
    fs = [f for f in env.get(cid, "facts")["facts"] if f["text"] == OLD]
    assert sorted(f["status"] for f in fs) == ["active", "superseded"]
    assert _send(env, cid, inp, []).status_code == 409               # the facts changed since that input


READS = ("facts", "timeline", "open-items", "graph")


def test_reads_say_when_the_links_are_out_of_date(env):
    cid, sa, sb = _filled(env)
    flags = lambda: {env.get(cid, p)["links_current"] for p in READS}      # noqa: E731
    assert flags() == {False}                                        # facts, but no links submitted yet
    inp = env.get(cid, "links-input")
    n = _numbers(inp)
    assert _send(env, cid, inp, [[n[OLD], n[NEW]]]).status_code == 200 and flags() == {True}
    assert env.submit(cid, {sb: P_B}).status_code == 200             # same reply again: OLD is active again ...
    assert _links(env, cid) == (set(), set()) and flags() == {False}  # ... and the reads say so
    inp = env.get(cid, "links-input")
    n = _numbers(inp)
    assert _send(env, cid, inp, [[n[OLD], n[NEW]]]).status_code == 200
    assert _links(env, cid)[1] == {OLD} and flags() == {True}
    rem = env.c.delete(f"/memory/clients/{cid}", headers=env.h()).json()["remaining"]
    assert rem["memory_link_runs"] == 0


@pytest.mark.parametrize("env", ["subject"], indirect=True)
def test_subject_links_are_always_current(env):
    cid, *_ = _filled(env)
    assert {env.get(cid, p)["links_current"] for p in READS} == {True}


# ─── what the reads show: nothing disappears, every changed statement says so ───
T1 = ("律师：开庭在2026-06-20，请准时到。\n律师：证据目录要在2026-05-10之前交。\n"
      "律师：我的意见是，对方没有收到通知的话，合同还没有解除。\n律师：押金和水费先都不要付。\n"
      "客户：房租每月五千元，每月三号付。\n")
T2 = ("客户：法院打电话来，开庭改到2026-05-28了。\n律师：我的意见是，对方收到了通知的话，合同就解除了。\n"
      "律师：这个月的水费不要付。\n客户：房租现在是每月四千八百元。\n律师：我收回上次的意见，合同已经解除。\n")
HEARING, EVIDENCE = "开庭在6月20日", "证据目录5月10日前交"
MOVED, IF_NOT, IF_YES = "开庭改到5月28日", "没收到通知则合同未解除", "收到通知则合同解除"
RENT, RENT2, WITHDRAWN = "房租五千，每月三号付", "房租四千八", "律师收回意见，合同已解除"
NOTHING_PAID, WATER = "押金和水费都先不付", "水费不要付"


def _fact(type_, text, quote, due=None):
    return {"type": type_, "text": text, "quote": quote, **({"due_date": due} if due else {})}


@pytest.fixture
def case(env):
    """(env, client, numbers, send): two talks; send(pairs) submits links and returns the report."""
    cid = env.client()
    s1, s2 = env.add(cid, T1, A_TIME)["session_id"], env.add(cid, T2, B_TIME)["session_id"]
    p1 = [_fact("deadline_todo", HEARING, "开庭在2026-06-20", "2026-06-20"),
          _fact("deadline_todo", EVIDENCE, "证据目录要在2026-05-10之前交", "2026-05-10"),
          _fact("lawyer_opinion", IF_NOT, "对方没有收到通知的话，合同还没有解除"),
          _fact("lawyer_opinion", NOTHING_PAID, "押金和水费先都不要付"),
          _fact("client_statement", RENT, "房租每月五千元，每月三号付")]
    p2 = [_fact("client_statement", MOVED, "开庭改到2026-05-28了"),
          _fact("lawyer_opinion", IF_YES, "对方收到了通知的话，合同就解除了"),
          _fact("lawyer_opinion", WATER, "这个月的水费不要付"),
          _fact("client_statement", RENT2, "房租现在是每月四千八百元"),
          _fact("lawyer_opinion", WITHDRAWN, "我收回上次的意见，合同已经解除")]
    r = env.submit(cid, {s1: json.dumps({"facts": p1}, ensure_ascii=False), s2: json.dumps({"facts": p2}, ensure_ascii=False)})
    assert r.status_code == 200, r.text
    inp = env.get(cid, "links-input")
    n = _numbers(inp)
    assert set(n) == {HEARING, EVIDENCE, IF_NOT, NOTHING_PAID, RENT, MOVED, IF_YES, WATER, RENT2, WITHDRAWN}

    def send(*pairs):
        r = _send(env, cid, inp, [{"old": n[o], "new": n[w], **kw} for o, w, kw in pairs])
        assert r.status_code == 200, r.text
        return r.json()
    return env, cid, send


def _by_text(env, cid):
    return {f["text"]: f for f in env.get(cid, "facts")["facts"]}


def _decide(env, cid, link_id, decision, t="A", **over):
    return env.c.post(f"/memory/clients/{cid}/links/{link_id}/decision", headers=env.h(t),
                      json={"decision": decision, "decided_by": "林律师", "words": "对，改了", **over})


EARLIER = (HEARING, MOVED, {"kind": "full", "changed": "6月20日 -> 5月28日", "old_date": "2026-06-20", "new_date": "2026-05-28"})


def test_control_without_links_nothing_carries_a_note(case):
    """Two opinions with different assumptions, and a warning about two payments followed by one
    about one of them: no pair is submitted, so all stand and none looks changed."""
    env, cid, send = case
    assert send()["links_total"] == 0
    fs = _by_text(env, cid)
    assert all(not f["changed_by"] and not f["changes"] for f in fs.values())
    assert {fs[t]["status"] for t in (IF_NOT, IF_YES, NOTHING_PAID, WATER)} == {"active"}
    o = env.get(cid, "open-items")
    assert [i["text"] for i in o["items"]] == [EVIDENCE, HEARING] and o["to_confirm"] == [] == o["changed_items"]


def test_an_earlier_date_from_the_client_comes_first(case):
    env, cid, send = case
    assert send(EARLIER)["by_relation"] == {"disputed": 1}
    o = env.get(cid, "open-items")
    first = o["items"][0]                                           # before the evidence list, which is due sooner
    assert (first["text"], first["date_alert"], first["act_by"], first["due_date"]) == (HEARING, "earlier", "2026-05-28", "2026-06-20")
    assert first["changed_by"][0]["text"] == MOVED and first["changed_by"][0]["quote"] == "开庭改到2026-05-28了"
    assert [i["text"] for i in o["items"]] == [HEARING, EVIDENCE]
    assert [(c["old_text"], c["new"]["text"], c["new"]["date_alert"]) for c in o["to_confirm"]] == [(HEARING, MOVED, "earlier")]


def test_a_moved_deadline_is_listed_once_with_its_older_date_beside_it(case):
    env, cid, send = case
    sid = env.add(cid, "律师：证据目录改成2026-05-20之前交。\n客户：好的，我知道了。\n", "2026-04-01T09:00:00+00:00")["session_id"]
    f = _fact("deadline_todo", "证据目录改到5月20日", "证据目录改成2026-05-20之前交", "2026-05-20")
    assert env.submit(cid, {sid: json.dumps({"facts": [f]}, ensure_ascii=False)}).status_code == 200
    inp = env.get(cid, "links-input")
    n = _numbers(inp)
    pair = {"old": n[EVIDENCE], "new": n["证据目录改到5月20日"], "kind": "part", "still": "交证据目录", "changed": "日期"}
    assert _send(env, cid, inp, [pair]).json()["by_relation"] == {"amends": 1}
    o = env.get(cid, "open-items")
    assert [(i["text"], i["act_by"]) for i in o["items"]] == [("证据目录改到5月20日", "2026-05-20"), (HEARING, "2026-06-20")]
    assert o["items"][0]["changes"][0]["text"] == EVIDENCE and [i["text"] for i in o["changed_items"]] == [EVIDENCE]
    old = _by_text(env, cid)[EVIDENCE]
    assert old["status"] == "open" and old["changed_by"][0]["still_holds"] == "交证据目录"


@pytest.mark.parametrize("new_date,alert,order", [("2026-07-15", None, [EVIDENCE, HEARING]), (None, "unknown", [HEARING, EVIDENCE]),
                                                  ("soon", "unknown", [HEARING, EVIDENCE])])
def test_a_later_or_unreadable_date(case, new_date, alert, order):
    env, cid, send = case
    send((HEARING, MOVED, {**EARLIER[2], "new_date": new_date}))
    o = env.get(cid, "open-items")
    item = next(i for i in o["items"] if i["text"] == HEARING)
    assert item["date_alert"] == alert and item["act_by"] == "2026-06-20" and len(item["changed_by"]) == 1
    assert [i["text"] for i in o["items"]] == order


def test_the_lawyer_confirms(case):
    env, cid, send = case
    send(EARLIER)
    link = env.get(cid, "open-items")["to_confirm"][0]["new"]["link_id"]
    r = _decide(env, cid, link, "confirm")
    assert r.status_code == 200 and (r.json()["old_status"], r.json()["new_status"]) == ("superseded", "active")
    o = env.get(cid, "open-items")
    assert o["to_confirm"] == [] and [(i["text"], i["act_by"], i["date_alert"]) for i in o["items"]] == [
        (EVIDENCE, "2026-05-10", None), (HEARING, "2026-05-28", None)]          # the new date is on no other list
    old = o["items"][1]
    assert old["status"] == "superseded" and old["changed_by"][0]["text"] == MOVED
    assert (old["changed_by"][0]["decided_by"], old["changed_by"][0]["decided_words"]) == ("林律师", "对，改了")
    assert send(EARLIER)["kept_decisions"] == 1                     # a new submission does not undo it ...
    assert send()["links_total"] == 1 and _by_text(env, cid)[HEARING]["status"] == "superseded"
    assert _decide(env, cid, link, "reopen").json()["old_status"] == "open"       # ... the lawyer can
    assert [c["old_text"] for c in env.get(cid, "open-items")["to_confirm"]] == [HEARING]
    assert _decide(env, cid, link, "reopen").status_code == 404     # nothing left to undo


def test_the_lawyer_rejects(case):
    env, cid, send = case
    send(EARLIER)
    link = env.get(cid, "open-items")["to_confirm"][0]["new"]["link_id"]
    r = _decide(env, cid, link, "reject", words="没有改")
    assert (r.json()["old_status"], r.json()["new_status"]) == ("open", "rejected")
    o = env.get(cid, "open-items")
    assert o["to_confirm"] == [] and [(i["text"], i["date_alert"], i["act_by"]) for i in o["items"]] == [
        (EVIDENCE, None, "2026-05-10"), (HEARING, None, "2026-06-20")]
    new = _by_text(env, cid)[MOVED]
    assert new["status"] == "rejected" and new["changes"][0]["relation"] == "rejected"


def test_a_rejected_statement_retires_nothing(case):
    env, cid, send = case
    send((RENT, RENT2, {"kind": "full"}), (HEARING, RENT2, {"kind": "full"}))
    assert _by_text(env, cid)[RENT]["status"] == "superseded"
    link = env.get(cid, "open-items")["to_confirm"][0]["new"]["link_id"]
    assert _decide(env, cid, link, "reject").status_code == 200
    assert _by_text(env, cid)[RENT]["status"] == "active"


def test_unrelated_removes_the_note_for_good(case):
    env, cid, send = case
    send(EARLIER)
    link = env.get(cid, "open-items")["to_confirm"][0]["new"]["link_id"]
    assert _decide(env, cid, link, "unrelated").json()["relation"] == "unrelated"
    send(EARLIER)
    fs, o = _by_text(env, cid), env.get(cid, "open-items")
    assert not fs[HEARING]["changed_by"] and not fs[MOVED]["changes"] and o["to_confirm"] == []
    assert not [e for e in env.get(cid, "graph")["edges"] if e["kind"] != "mentions"]


def test_what_part_still_holds_stays_and_doubt_is_called_doubt(case):
    env, cid, send = case
    part = {"kind": "part", "changed": "五千 -> 四千八", "still": "每月三号付"}
    assert send((RENT, RENT2, part))["by_relation"] == {"amends": 1}
    f = _by_text(env, cid)[RENT]
    assert f["status"] == "active" and (f["changed_by"][0]["still_holds"], f["changed_by"][0]["text"]) == ("每月三号付", RENT2)
    assert send((RENT, RENT2, {**part, "kind": "full"}))["by_relation"] == {"amends": 1}      # contradicts itself: the weaker
    for kind in ("unsure", "FULL", None, 1, ["full"]):
        assert send((RENT, RENT2, {"kind": kind}))["by_relation"] == {"unsure": 1}
        assert _by_text(env, cid)[RENT]["status"] == "active"
    assert send((RENT, RENT2, {"kind": "full"}))["by_relation"] == {"supersedes": 1}          # control


def test_a_lawyers_opinion_falls_only_when_the_lawyer_withdraws_it(case):
    env, cid, send = case
    for words in (None, "", "我收回", 5):                             # "我收回" is not in this quote
        for kind in ("full", "part"):
            assert send((IF_NOT, IF_YES, {"kind": kind, "withdrawal": words}))["by_relation"] == {"unsure": 1}
    assert _by_text(env, cid)[IF_NOT]["status"] == "active"
    assert send((IF_NOT, WITHDRAWN, {"kind": "full", "withdrawal": "我收回上次的意见"}))["by_relation"] == {"supersedes": 1}
    assert _by_text(env, cid)[IF_NOT]["status"] == "superseded"


def test_a_found_passage_says_what_became_of_it(case):
    env, cid, send = case

    def notes(q):
        r = env.c.post(f"/memory/clients/{cid}/recall-c", headers=env.h(), json={"query": q})
        assert r.status_code == 200, r.text
        return [(n["text"], c["relation"], c["text"]) for p in r.json()["results"] for n in p["notes"] for c in n["changed_by"]]
    send()
    assert notes("开庭在2026-06-20") == []
    send(EARLIER)
    assert set(notes("开庭在2026-06-20")) == {(HEARING, "disputed", MOVED)}


def test_decisions_are_refused_for_others_and_without_words(case):
    env, cid, send = case
    send(EARLIER)
    link = env.get(cid, "open-items")["to_confirm"][0]["new"]["link_id"]
    assert _decide(env, cid, link, "confirm", t="B").status_code == 404
    assert _decide(env, env.client(), link, "confirm").status_code == 404
    assert _decide(env, cid, "0" * 32, "confirm").status_code == 404
    for bad in ({"words": " "}, {"decided_by": ""}, {"whole": "maybe"}):
        assert _decide(env, cid, link, "confirm", **bad).status_code == 422
    assert _by_text(env, cid)[HEARING]["status"] == "open"
    assert _decide(env, cid, link, "confirm").status_code == 200     # control
